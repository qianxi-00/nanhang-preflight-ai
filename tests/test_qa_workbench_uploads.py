from contextlib import contextmanager
from datetime import datetime
from time import monotonic, sleep

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from preflight_ai.platform.qa_index_store import IndexStore, chunks, versions
from preflight_ai.platform.qa_turn_store import TurnStore


BASE = '/workbench/manage/documents'
BROWSER = {'X-QA-Workbench': '1', 'Origin': 'http://127.0.0.1'}
RAW = {'Content-Type': 'application/octet-stream'}
META = {'file_name': '试验手册.md', 'category': '合成测试'}


@pytest.fixture
def db(tmp_path):
    url = 'sqlite:///' + (tmp_path / 'qa.db').as_posix()
    turns = TurnStore(url, initialize=True)
    turns.close()
    index = IndexStore(url, initialize=True)
    try:
        yield url, tmp_path / 'originals', index
    finally:
        index.close()


@contextmanager
def client_for(db, **options):
    from tools.qa_workbench import uploads
    url, root, _ = db
    app = FastAPI()
    app.include_router(uploads.router)
    with uploads.runtime(url, root, **options) as manager:
        app.state.upload_manager = manager
        with TestClient(app, base_url='http://127.0.0.1', headers=BROWSER) as client:
            yield client


def settled(client, doc, status='completed'):
    deadline = monotonic() + 8
    while True:
        result = client.get(BASE)
        assert result.status_code == 200, result.text
        row = next(d for d in result.json()['documents'] if d['document_id'] == doc)
        if row['status'] == status and row['callback'] == 'delivered':
            return row
        assert monotonic() < deadline, row
        sleep(.03)


def test_upload_reaches_shared_index_and_survives_restart(db):
    with client_for(db) as client:
        data = '# 第一节\n合成资料原文。'.encode()
        r = client.post(BASE, params=META, headers=RAW, content=data)
        assert r.status_code == 202, r.text
        doc = r.json()['document_id']
        assert r.json() == {'document_id': doc, 'operation_version': 'v2', 'result': 'ok'}
        row = settled(client, doc)
        assert row['file_name'] == META['file_name'] and row['category'] == META['category']
        assert row['enabled'] and row['managed'] and row['error'] is None
        assert row['active_version'] == row['version'] == 'v1' and row['chunk_count'] == 1
        assert datetime.fromisoformat(row['uploaded_at']).tzinfo is not None
        with db[2].engine.connect() as conn:
            quote, loc = conn.execute(select(chunks.c.quote, chunks.c.locator)).one()
            assert quote == data.decode() and loc['section'] == '第一节'
            assert conn.scalar(select(versions.c.body))['file_name'] == META['file_name']
    with client_for(db) as client:
        assert settled(client, doc) == row
        assert any(p.is_file() and p.read_bytes() == data for p in db[1].iterdir())


def test_existing_adapter_is_never_claimed_even_while_other_uploads_run(db):
    from preflight_ai.modules.qa.knowledge import Knowledge
    from preflight_ai.modules.qa.sync import receive_item
    from preflight_ai.platform.qa_docreader import DocReader
    from preflight_ai.platform.qa_index_store import outbox

    class OldProvider:
        def file(self, url):
            return b'old text'

    store = db[2]
    knowledge = Knowledge(store, parser=DocReader(''), provider=OldProvider())
    url = 'https://old-adapter.invalid/private-origin/signed?secret=test-only'
    for doc in ('old', 'unclaimed'):
        item = {'document_id': doc, 'operation': 'create', 'version': 'v1', 'file_url': url,
                'file_name': doc + '.txt', 'category': 'existing'}
        assert receive_item('document', item, knowledge, 'https://old-adapter.invalid')['result'] == 'ok'
        if doc == 'old':
            assert knowledge.once()
            assert knowledge.sync_item({'document_id': doc, 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
    with client_for(db) as client:
        old = BASE + '/old/'
        for action in ('metadata', 'enable', 'disable', 'delete'):
            params = {'file_name': 'renamed.txt', 'category': 'changed'} if action == 'metadata' else {}
            assert client.post(old + action, params=params).status_code == 403
        replaced = client.post(old + 'replace', params=META, headers=RAW, content=b'new bytes')
        assert replaced.status_code == 403
        indexed = client.post(BASE, params=META, headers=RAW, content=b'isolated text')
        settled(client, indexed.json()['document_id'])
        rows = {d['document_id']: d for d in client.get(BASE).json()['documents']}
        assert not rows['old']['managed'] and rows['old']['enabled']
        assert rows['old']['file_name'] == 'old.txt' and rows['old']['category'] == 'existing'
        assert rows['old']['version'] == 'v1' and rows['old']['operation_version'] == 'v2'
        assert rows['unclaimed']['status'] == 'pending'
        assert url not in client.get(BASE).text
        with store.engine.connect() as conn:
            assert conn.scalar(select(versions.c.body).filter_by(document_id='old'))['file_url'] == url
            assert conn.execute(select(outbox.c.attempts).filter_by(document_id='old')).scalars().all() == [0, 0]
        assert ['old', 1, 'old.txt'] in store.snapshot()
        with store.engine.connect() as conn:
            assert conn.scalars(select(chunks.c.quote).filter_by(document_id='old').order_by(chunks.c.version)).all() == [
                'old text']


def test_failed_replacement_keeps_active_content_and_can_be_corrected(db):
    with client_for(db) as client:
        doc = client.post(BASE, params=META, headers=RAW, content=b'working').json()['document_id']
        settled(client, doc)
        base = f'{BASE}/{doc}/'
        assert client.post(base + 'replace', params=META, headers=RAW, content=b'\x00').status_code == 202
        row = settled(client, doc, 'failed')
        assert row['version'] == 'v3' and row['active_version'] == 'v1'
        assert row['error']['code'] == 'PARSE_FAILED' and row['chunk_count'] == 0
        assert client.post(base + 'replace', params=META, headers=RAW, content=b'working again').status_code == 202
        row = settled(client, doc)
        assert row['active_version'] == row['version'] == 'v4'


def test_concurrent_writes_allocate_versions_and_reject_casefolded_duplicates(db):
    from concurrent.futures import ThreadPoolExecutor

    with client_for(db) as first, client_for(db) as second, ThreadPoolExecutor(max_workers=2) as pool:
        def post(client, name):
            return client.post(BASE, params=dict(META, file_name=name), content=b'file', headers=RAW)

        creates = [pool.submit(post, first, 'Check.txt'), pool.submit(post, second, 'CHECK.TXT')]
        responses = [future.result() for future in creates]
        assert sorted(r.status_code for r in responses) == [202, 409]
        doc = next(r.json()['document_id'] for r in responses if r.status_code == 202)
        base = f'{BASE}/{doc}/'
        disables = [pool.submit(client.post, base + 'disable') for client in (first, second)]
        assert sorted(f.result().json()['operation_version'] for f in disables) == ['v3', 'v4']
        assert len(list(db[1].iterdir())) == 1
        assert first.post(base + 'metadata', params=META | {'file_name': 'different.pdf'}).status_code == 409
        assert first.get(BASE).json()['documents'][0]['operation_version'] == 'v4'


def test_reject_invalid_upload_without_creating_db_rows_or_disk_originals(db):
    with client_for(db) as client:
        for fields, status in [({'file_name': '../a.txt'}, 422), ({'file_name': 'C:\\a.txt'}, 422),
                               ({'file_name': 'nul.txt'}, 422), ({'file_name': 'a.exe'}, 415),
                               ({'category': '   '}, 422), ({'version': 'v6'}, 422),
                               ({'file_url': 'https://elsewhere.invalid'}, 422)]:
            assert client.post(BASE, params=META | fields, headers=RAW, content=b'a').status_code == status
        assert client.post(BASE, params=META, headers=RAW).status_code == 422
        assert client.post(BASE, params=META, json={'text': 'bad'}).status_code == 415
        assert client.post(BASE, params=META, headers=RAW | {'Content-Length': '20000001'}, content=b'x').status_code == 413
        assert client.post(BASE, params=META, headers=RAW, content=iter([b'x' * 10_000_001] * 2)).status_code == 413
        assert client.get(BASE).json()['documents'] == []
        assert not list(db[1].iterdir())


def test_binary_upload_uses_local_weknora_wire_and_never_uses_proxy(db, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile
    from preflight_ai.platform import qa_docreader

    requests = []

    class Channel:
        def unary_unary(self, method, *, request_serializer, response_deserializer):
            assert method == '/docreader.DocReader/Read'

            def read(request, *, timeout):
                req = qa_docreader.ReadRequest.FromString(request_serializer(request))
                requests.append((req.file_type, req.file_content, req.config.parser_engine))
                answer = qa_docreader.ReadResponse(markdown_content='sample page')
                if req.file_type == 'pdf':
                    answer.source_blocks.add(start=0, end=11, locator_json='{"type":"pdf","page":5}')
                return response_deserializer(answer.SerializeToString())
            return read

        def close(self):
            pass

    def channel(address, *, options):
        assert address == '127.0.0.1:50051'
        assert dict(options)['grpc.enable_http_proxy'] == 0
        return Channel()

    monkeypatch.setattr(qa_docreader.grpc, 'insecure_channel', channel)
    package = BytesIO()
    with ZipFile(package, 'w') as z:
        z.writestr('word/document.xml', '<document/>')
        z.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                   'wordprocessingml.document.main+xml"/></Types>')
    with client_for(db) as client:
        for ext, data in [('pdf', b'%PDF-1.4\n%%EOF'), ('docx', package.getvalue())]:
            r = client.post(BASE, params=META | {'file_name': f'sample.{ext}'}, headers=RAW, content=data)
            assert r.status_code == 202
            doc = r.json()['document_id']
            settled(client, doc)
            assert requests[-1] == (ext, data, 'opendataloader')
            with db[2].engine.connect() as conn:
                locator = conn.scalar(select(chunks.c.locator).filter_by(document_id=doc))
                assert locator == ({'format': 'pdf', 'page': 5} if ext == 'pdf' else {'format': 'docx'})


def test_publish_failure_rolls_back_create_and_enable(db, monkeypatch):
    from tools.qa_workbench import uploads
    from preflight_ai.platform import qa_sync_ledger as ledger

    def failed_publish(*args):
        raise OSError('disk unavailable')

    with client_for(db) as client:
        monkeypatch.setattr(uploads.os, 'replace', failed_publish)
        assert client.post(BASE, params=META, headers=RAW, content=b'content').status_code == 503
        assert client.get(BASE).json()['documents'] == []
        with db[2].engine.connect() as conn:
            assert not conn.execute(select(ledger.receipts)).first() and not conn.execute(select(ledger.heads)).first()
        assert not list(db[1].iterdir())


def test_missing_or_nonlocal_targets_do_not_initialize_any_store(tmp_path):
    from sqlalchemy.exc import OperationalError
    from tools.qa_workbench.uploads import runtime

    path = tmp_path / 'does-not-exist.db'
    for url, reader in [('postgresql://external.invalid/db', '127.0.0.1:1'),
                        ('postgresql://127.0.0.1/db?hostaddr=192.0.2.1', '127.0.0.1:1'),
                        ('sqlite:///' + path.as_posix(), 'remote.invalid:80'),
                        ('sqlite:///' + path.as_posix(), '127.0.0.1:1')]:
        with pytest.raises((ValueError, OperationalError)), runtime(url, tmp_path / 'objects', docreader_address=reader):
            pytest.fail('invalid runtime entered')
    assert not path.exists() and not (tmp_path / 'objects').exists()


def test_server_opt_in_uses_guard_and_same_library(db):
    from tools.qa_workbench.server import create_app

    url, directory, _ = db
    with TestClient(create_app(library_url=url, upload_dir=directory), base_url='http://127.0.0.1') as client:
        for headers, status in [({}, 403), (BROWSER | {'Origin': 'https://foreign.invalid'}, 403),
                                (BROWSER | {'Host': 'foreign.invalid'}, 400)]:
            assert client.post(BASE, headers=RAW | headers, params=META, content=b'guard').status_code == status
        assert client.get(BASE, headers=BROWSER).json()['documents'] == []
        upload = client.post(BASE, headers=RAW | BROWSER, params=META, content=b'same schema')
        doc = upload.json()['document_id']
        client.headers.update(BROWSER)
        settled(client, doc)
        assert client.get('/workbench/library').json()['documents'][0]['document_id'] == doc
    with TestClient(create_app(library_url=url), base_url='http://127.0.0.1') as client:
        assert client.get(BASE, headers=BROWSER).status_code == 404
    with pytest.raises(ValueError):
        create_app('https://upstream.invalid', 'test', library_url=url, upload_dir=directory)


def test_formal_worker_cannot_claim_workbench_jobs_or_callbacks(db):
    from tools.qa_workbench.uploads import ManagedStore, Originals
    from preflight_ai.platform.qa_index_store import documents, outbox

    url, root, formal = db
    originals = Originals(root)
    with formal.engine.begin() as conn:
        conn.execute(documents.insert().values(document_id='upload-isolated', latest_version=1,
                                               disabled_through=0, enabled=False))
        conn.execute(versions.insert().values(document_id='upload-isolated', version=1, status='pending', queued_at=0,
                                              body={'file_name': 'synthetic.txt', 'file_url': originals.prefix + 'key'}))
        conn.execute(outbox.insert().values(document_id='upload-isolated', version=1, status='completed', ready_at=0,
                                            attempts=0, payload={'document_id': 'upload-isolated', 'version': 'v1',
                                                                 'status': 'completed'}))

    assert formal.claim(10) is None
    assert formal.claim_notice(10) is None
    managed = ManagedStore(formal.engine, originals.prefix)
    assert managed.claim(10)['document_id'] == 'upload-isolated'
    assert managed.claim_notice(10)['document_id'] == 'upload-isolated'
