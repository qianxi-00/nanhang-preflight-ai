"""Opt-in business-side document management for one local QA 0.8 library."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import ip_address
import logging
import os
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool
from starlette.concurrency import run_in_threadpool

from preflight_ai.app.qa_api import create_qa_app
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.platform import qa_sync_ledger as ledger
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader, ReadRequest, ReadResponse
import grpc
from preflight_ai.platform.qa_index_store import WORKBENCH_FILE_ORIGIN, IndexStore, documents, outbox, versions
from preflight_ai.platform.qa_migration import check_runtime_schema
from . import library


MAX_FILE_BYTES = 20_000_000
ORIGIN = WORKBENCH_FILE_ORIGIN
OBJECT_KEY = re.compile(r'[0-9a-f]{32}-[0-9a-f]{64}')
WINDOWS_DEVICE = re.compile(r'(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])', re.IGNORECASE)
BASE = '/workbench/manage/documents'
router = APIRouter(prefix=BASE)
log = logging.getLogger(__name__)


def _write_engine(value):
    # Reuse the browser's local-only URL allowlist, including the exact search_path grammar.
    library.read_engine(value).dispose()
    url = make_url(value)
    if url.get_backend_name() == 'sqlite':
        uri = Path(url.database).resolve().as_uri() + '?mode=rw'
        return create_engine('sqlite://', poolclass=NullPool, hide_parameters=True,
                             creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False))
    schema = url.query.get('options')
    if not schema or schema.split('=', 1)[1].lower() in ('public', 'information_schema') or schema.lower().startswith('-csearch_path=pg_'):
        raise ValueError('可写 PostgreSQL 须明确指定专用的 QA schema。')
    address = '127.0.0.1' if url.host == 'localhost' else url.host
    return create_engine(url.set(drivername='postgresql+psycopg', port=url.port or 5432),
                         poolclass=NullPool, hide_parameters=True,
                         connect_args={'hostaddr': address, 'options': schema, 'connect_timeout': 3})


def _reader_address(address):
    match = re.fullmatch(r'(localhost|[0-9.]+|\[[0-9a-fA-F:]+\]):([0-9]{1,5})', address or '')
    if match and 0 < int(match[2]) < 65536:
        host = '127.0.0.1' if match[1] == 'localhost' else match[1].strip('[]')
        if ip_address(host).is_loopback:
            return f'{"[" + host + "]" if ":" in host else host}:{match[2]}'
    raise ValueError('WeKnora 解析器须为本机回环 host:port。')


class Originals:
    def __init__(self, directory):
        if not directory or str(directory).replace('\\', '/').startswith('//'):
            raise ValueError('须指定本机上传目录。')
        self.root = Path(directory).resolve()
        if self.root.as_posix().startswith('//'):
            raise ValueError('须指定本机上传目录。')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Different adapter roots can coexist in a schema without claiming each other's jobs.
        scope = sha256(os.fsencode(os.path.normcase(str(self.root)))).hexdigest()
        self.prefix = f'{ORIGIN}/{scope}/'

    def file(self, url):
        key = url.removeprefix(self.prefix)
        if not url.startswith(self.prefix) or not OBJECT_KEY.fullmatch(key):
            raise ValueError('未知工作台原件。')
        path = self.root / key
        if path.resolve(strict=True) != path or not S_ISREG(path.lstat().st_mode):
            raise ValueError('无效的本机原件。')
        with path.open('rb') as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES or sha256(data).hexdigest() != key[33:]:
            raise ValueError('原件校验失败。')
        return data

    def document_status(self, payload):
        # This local business receiver acknowledges the callback. finish_notice records delivery durably.
        return None

    @contextmanager
    def staging(self):
        with NamedTemporaryFile(dir=self.root, prefix='.upload-', delete=False) as stream:
            try:
                yield stream
            finally:
                stream.close()
                Path(stream.name).unlink(missing_ok=True)


class ManagedStore(IndexStore):
    """Use the production lease/finish machinery, scoped to this adapter's immutable URLs."""
    include_workbench = True

    def __init__(self, engine, prefix):
        self.engine = engine
        self.postgres = engine.dialect.name == 'postgresql'
        self._connection_lock = nullcontext()  # file-backed SQLite / Postgres, separate connections
        self.owned = versions.c.body['file_url'].as_string().startswith(prefix, autoescape=True)

    def claim(self, lease_seconds):
        return self._claim(versions, lambda _: self.owned & versions.c.status.in_(('pending', 'processing')),
                           versions.c.queued_at, lease_seconds)

    def claim_notice(self, lease_seconds):
        owned = select(versions.c.version).where(self.owned, versions.c.document_id == outbox.c.document_id,
                                                  versions.c.version == outbox.c.version).exists()
        return self._claim(outbox, lambda now: owned & (outbox.c.ready_at <= now), outbox.c.ready_at, lease_seconds)


def _version(n):
    return f'v{n}' if n is not None else None


class UploadManager:
    def __init__(self, store, originals):
        self.store = store
        self.originals = originals

    def listing(self):
        head = (ledger.heads.c.kind == 'document') & (ledger.heads.c.resource_id == documents.c.document_id)
        notice = ((outbox.c.document_id == versions.c.document_id) & (outbox.c.version == versions.c.version)
                  & (outbox.c.status == versions.c.status))
        stmt = library.current_versions(documents.c.document_id, documents.c.enabled, documents.c.active_version,
                                        versions.c.version, versions.c.category, versions.c.body, versions.c.display_name,
                                        versions.c.status, versions.c.error, versions.c.queued_at, outbox.c.attempts,
                                        outbox.c.ready_at, ledger.heads.c.version.label('operation_version'),
                                        library.chunk_count().label('chunk_count')).outerjoin(ledger.heads, head).outerjoin(outbox, notice)
        items = []
        with self.store.engine.connect() as conn:
            for r in conn.execute(stmt.order_by(documents.c.document_id)).mappings():
                url = r['body']['file_url']
                items.append({k: r[k] for k in ('document_id', 'category', 'enabled', 'status', 'chunk_count', 'error')} | {
                    'file_name': r['display_name'] or r['body']['file_name'], 'version': _version(r['version']),
                    'operation_version': _version(r['operation_version']), 'active_version': _version(r['active_version']),
                    'uploaded_at': datetime.fromtimestamp(r['queued_at'], timezone.utc).isoformat(),
                    'managed': url.startswith(self.originals.prefix) and bool(OBJECT_KEY.fullmatch(url[len(self.originals.prefix):])),
                    'callback': ('delivered' if r['ready_at'] is None else 'pending') if r['attempts'] is not None else None,
                })
        return {'documents': items, 'max_file_bytes': MAX_FILE_BYTES}

    async def _post(self, conn, items, origin):
        # The real QA POST validates the batch and its origin; bind ordered business operations
        # to the open transaction so create + enable (or a failed second receipt) is atomic.
        def sync_item(item, *, validate_new=None):
            return ledger.apply_item(conn, item, 'document', self.store._apply_item, validate_new=validate_new)

        token = uuid4().hex
        settings = Settings.model_construct(qa_service_token=SecretStr(token), qa_file_origin=origin)
        app = create_qa_app(settings, SimpleNamespace(store=self.store), SimpleNamespace(sync_item=sync_item))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://workbench.invalid',
                                     trust_env=False) as client:
            result = await client.post('/sync/documents', json={'items': items}, headers={'Authorization': 'Bearer ' + token})
        if result.status_code != 200:
            raise HTTPException(503, '本机 QA 同步服务暂不可用。')
        for receipt in result.json()['items']:
            if receipt['result'] != 'ok':
                raise HTTPException(409, receipt.get('message') or '文档操作版本冲突，请刷新后重试。')

    def mutate(self, doc, action, fields, staged=None):
        with self.store._transaction() as conn:
            if self.store.postgres:
                # Serialize name checks and server version allocation across workbench processes.
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext('qa_workbench_uploads'))"))
            origin = ORIGIN
            if action == 'create':
                doc, number = 'upload-' + uuid4().hex, 1
            else:
                head = conn.execute(select(ledger.heads.c.version, ledger.heads.c.operation).where(
                    ledger.heads.c.kind == 'document', ledger.heads.c.resource_id == doc).with_for_update()).first()
                if head is None or head.operation == 'delete':
                    raise HTTPException(404, '文档不存在或尚未完成 0.8 迁移。')
                body = conn.scalar(library.current_versions(versions.c.body).where(documents.c.document_id == doc))
                url = body['file_url'] if body else ''
                if (not url.startswith(self.originals.prefix)
                        or not OBJECT_KEY.fullmatch(url[len(self.originals.prefix):])):
                    raise HTTPException(403, '此文档只读，请在来源系统管理。')
                number = head.version + 1
            if number > 999_999_999:
                raise HTTPException(409, '文档操作版本已用尽。')
            if fields:
                name = func.coalesce(versions.c.display_name, versions.c.body['file_name'].as_string())
                names = library.current_versions(name).where(documents.c.document_id != doc)
                if any(existing.casefold() == fields['file_name'].casefold() for existing in conn.scalars(names)):
                    raise HTTPException(409, '已有同名文件，请更换名称。')
                if staged:
                    temporary, key = staged
                    fields['file_url'] = self.originals.prefix + key
                else:
                    body = conn.scalar(library.current_versions(versions.c.body).where(documents.c.document_id == doc))
                    if not body:
                        raise HTTPException(404, '文档不存在。')
                    fields['file_url'] = body['file_url']
                    # Only the DB can supply this URL for a same-original edit; no download or client URL input.
                    source = httpx.URL(body['file_url'])
                    origin = str(source.copy_with(path='/', query=None, fragment=None))
            op = 'update' if action in ('replace', 'metadata') else action
            items = [dict(document_id=doc, version=_version(number), operation=op, **fields)]
            if action == 'create':
                number += 1
                items.append(dict(document_id=doc, version=_version(number), operation='enable'))
            asyncio.run(self._post(conn, items, origin))
            if staged:
                # Publish immutable bytes before the SQL commit. An ambiguous commit may leave a safe orphan,
                # but never delete a blob that a committed receipt or historical turn still references.
                os.replace(temporary, self.originals.root / key)
        return {'document_id': doc, 'operation_version': _version(number), 'result': 'ok'}


@contextmanager
def runtime(library_url, upload_dir, *, docreader_address=None, docreader_engine='opendataloader'):
    address = _reader_address('127.0.0.1:50051' if docreader_address is None else docreader_address)
    with ExitStack() as stack:
        engine = _write_engine(library_url)
        stack.callback(engine.dispose)
        if engine.dialect.name == 'postgresql':
            with engine.connect() as conn:
                schema = conn.scalar(text('SELECT current_schema()'))
                if engine.url.query['options'] != '-csearch_path=' + (schema or ''):
                    raise ValueError('可写 QA schema 不可用。')
        check_runtime_schema(engine, require_initialized=True)
        originals = Originals(upload_dir)
        store = ManagedStore(engine, originals.prefix)
        # The shared DocReader's default channel permits an environment HTTP proxy. Bind its
        # existing protobuf reader to a direct loopback channel before supplying any user bytes.
        if docreader_engine not in ('opendataloader', 'builtin'):
            raise ValueError('仅允许本机 WeKnora 解析引擎。')
        reader = DocReader('', engine=docreader_engine)
        reader.channel = grpc.insecure_channel(address, options=[('grpc.enable_http_proxy', 0),
            ('grpc.max_send_message_length', MAX_FILE_BYTES + 4096), ('grpc.max_receive_message_length', 32_000_000)])
        stack.callback(reader.close)
        reader.read = reader.channel.unary_unary('/docreader.DocReader/Read', request_serializer=ReadRequest.SerializeToString,
                                                response_deserializer=ReadResponse.FromString)
        knowledge = Knowledge(store, provider=originals, parser=reader)
        stop = Event()

        def worker():
            while not stop.is_set():
                try:
                    indexed = knowledge.once()
                    notified = knowledge.notify_once()
                    if indexed or notified:
                        continue
                except SQLAlchemyError:
                    log.warning('Local QA upload worker temporarily unavailable')
                stop.wait(.25)

        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix='workbench-uploads'))
        task = pool.submit(worker)
        try:
            yield UploadManager(store, originals)
        finally:
            stop.set()
            task.result()


def _metadata(request):
    params = request.query_params.multi_items()
    if len(params) != 2 or set(request.query_params) != {'file_name', 'category'}:
        raise HTTPException(422, '须提供文件名和分类。')
    name, category = (request.query_params[k].strip() for k in ('file_name', 'category'))
    if (not name or len(name) > 255 or not category or len(category) > 128
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name + category)
            or any(ch in name for ch in '<>:"/\\|?*') or name.startswith('.') or name.endswith('.')
            or WINDOWS_DEVICE.fullmatch(name.split('.', 1)[0].rstrip())):
        raise HTTPException(422, '文件名或分类无效。')
    if Path(name).suffix.lower() not in ('.pdf', '.doc', '.docx', '.txt', '.md'):
        raise HTTPException(415, '支持 PDF、Word、TXT 或 Markdown 文件。')
    return {'file_name': name, 'category': category}


async def _upload(request, doc=None):
    manager = request.app.state.upload_manager
    fields = _metadata(request)
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/octet-stream':
        raise HTTPException(415, '请以原始文件字节上传。')
    size_header = request.headers.get('content-length')
    if size_header is not None and (not re.fullmatch('[0-9]{1,12}', size_header) or int(size_header) > MAX_FILE_BYTES):
        raise HTTPException(413, '文件超过上传大小限制。')
    try:
        with manager.originals.staging() as stream:
            size, digest = 0, sha256()
            async for part in request.stream():
                size += len(part)
                if size > MAX_FILE_BYTES:
                    raise HTTPException(413, '文件超过上传大小限制。')
                if part:
                    await run_in_threadpool(stream.write, part)
                    digest.update(part)
            if not size:
                raise HTTPException(422, '文件不能为空。')
            stream.flush()
            await run_in_threadpool(os.fsync, stream.fileno())
            stream.close()
            key = f'{uuid4().hex}-{digest.hexdigest()}'
            return await run_in_threadpool(manager.mutate, doc, 'replace' if doc else 'create', fields, (stream.name, key))
    except (OSError, SQLAlchemyError):
        raise HTTPException(503, '本机原件目录或 QA 数据库暂不可用。') from None


@router.get('')
def listing(request: Request):
    try:
        return request.app.state.upload_manager.listing()
    except SQLAlchemyError:
        raise HTTPException(503, '无法读取本机 QA 文档。') from None


@router.post('', status_code=202)
async def create(request: Request):
    return await _upload(request)


@router.post('/{document_id}/replace', status_code=202)
async def replace(request: Request, document_id: str):
    return await _upload(request, document_id)


@router.post('/{document_id}/{action}')
async def change(request: Request, document_id: str, action: str):
    if action not in ('metadata', 'enable', 'disable', 'delete'):
        raise HTTPException(404, '未知文档操作。')
    fields = _metadata(request) if action == 'metadata' else {}
    if not fields and request.query_params:
        raise HTTPException(422, '此操作无需附加参数。')
    async for part in request.stream():
        if part:
            raise HTTPException(422, '此操作无需请求体。')
    try:
        return await run_in_threadpool(request.app.state.upload_manager.mutate, document_id, action, fields)
    except SQLAlchemyError:
        raise HTTPException(503, '本机 QA 数据库暂不可用。') from None
