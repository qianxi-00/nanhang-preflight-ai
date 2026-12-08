import asyncio
from functools import partial
import json
import logging
from secrets import compare_digest
from threading import Lock
from time import monotonic
from types import SimpleNamespace
import weakref

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from preflight_ai.modules.qa.knowledge import KnowledgeError
from preflight_ai.modules.qa.sync import receive_item
from preflight_ai.modules.qa.turns import TurnError
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import ProviderError
from preflight_ai.platform.qa_sync_ledger import PgListenHub, TURN_EVENTS_CHANNEL, postgres_dsn
from preflight_ai.platform.qa_turn_store import sync_faq_item


PREFIX = '/api/v1/qa'
log = logging.getLogger('preflight.qa.api')
_SSE_HEARTBEAT_SECONDS = 10.0
_SSE_FALLBACK_POLL_SECONDS = 30.0
_MESSAGES = {
    'UNAUTHENTICATED': '服务凭证缺失或无效。',
    'FORBIDDEN': '服务凭证无权访问此接口。',
    'INVALID_REQUEST': '请求参数或内容无效。',
    'SERVICE_UNAVAILABLE': '知识问答暂不可用，请稍后重试。',
}


def _problem(status, code, message=None):
    return JSONResponse({'code': code, 'message': message or _MESSAGES[code]}, status_code=status,
                        headers={'WWW-Authenticate': 'Bearer'} if status == 401 else None)


def _error(status, code):
    return TurnError(status, code, _MESSAGES[code])


class _Ingress:
    def __init__(self, app, settings):
        self.app = app
        self.auth_disabled = bool(getattr(settings, 'auth_disabled', False))
        self.share_sop_token = settings.qa_share_sop_ingress_token
        ingress_token = settings.service_token if self.share_sop_token else settings.qa_service_token
        self.token = ingress_token.get_secret_value().encode()
        self.provider_token = settings.qa_provider_token.get_secret_value().encode()
        self.sop_token = settings.service_token.get_secret_value().encode()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        started = monotonic()
        status = 500
        method = scope.get('method', '-')
        path = scope.get('path', '-')

        async def record_status(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            if self.auth_disabled:
                await self.app(scope, receive, record_status)
                return
            auth = [value for name, value in scope['headers'] if name == b'authorization']
            if (not self.token or self.token == self.provider_token or
                    (not self.share_sop_token and self.token == self.sop_token)):
                log.warning('qa_auth_rejected path=%s status=503 reason=token_misconfigured', path)
                response = _problem(503, 'SERVICE_UNAVAILABLE')
            elif len(auth) == 1 and compare_digest(auth[0], b'Bearer ' + self.token):
                await self.app(scope, receive, record_status)
                return
            elif len(auth) == 1 and self.provider_token and compare_digest(auth[0], b'Bearer ' + self.provider_token):
                log.warning('qa_auth_rejected path=%s status=403 reason=provider_token_on_ingress', path)
                response = _problem(403, 'FORBIDDEN')
            else:
                log.warning('qa_auth_rejected path=%s status=401 reason=invalid_token', path)
                response = _problem(401, 'UNAUTHENTICATED')
            await response(scope, receive, record_status)
        finally:
            log.info('qa_api_access method=%s path=%s status=%s duration_ms=%.1f',
                     method, path, status, (monotonic() - started) * 1000)


def _sse(name, data):
    return 'event: ' + name + '\ndata: ' + json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n\n'


def create_qa_app(settings, turns, knowledge):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.add_middleware(_Ingress, settings=settings)
    schema_check = getattr(turns, 'check_new_work', None)
    turn_store = getattr(turns, 'store', None)
    pg_dsn = postgres_dsn(getattr(turn_store, 'engine', None))
    hub_lock = Lock()
    hub_holder: list[PgListenHub | None] = [None]

    def get_listen_hub() -> PgListenHub | None:
        if pg_dsn is None:
            return None
        if hub_holder[0] is not None:
            return hub_holder[0]
        with hub_lock:
            if hub_holder[0] is None:
                hub = PgListenHub(pg_dsn, (TURN_EVENTS_CHANNEL,))
                hub_holder[0] = hub
                weakref.finalize(app, hub.close)
            return hub_holder[0]

    def close_listen_hub() -> None:
        with hub_lock:
            hub = hub_holder[0]
            hub_holder[0] = None
        if hub is not None:
            hub.close()

    app.state.close_qa_listener = close_listen_hub

    @app.exception_handler(TurnError)
    @app.exception_handler(KnowledgeError)
    async def known(request, exc):
        log.warning('qa_known_error path=%s status=%s code=%s', request.url.path, exc.status, exc.code)
        return _problem(exc.status, exc.code, exc.message)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        log.warning('qa_storage_error path=%s error=%s', request.url.path, type(exc).__name__)
        return _problem(503, 'SERVICE_UNAVAILABLE')

    async def json_body(request: Request):
        limit = settings.qa_sync_max_bytes if request.url.path.endswith(('/sync/faqs', '/sync/documents')) else settings.qa_request_max_bytes
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise TurnError(422, 'INVALID_REQUEST', f'请求正文超过 {limit} 字节。')
            data.extend(chunk)
        try:
            decoded = json.loads(data)
        except (ValueError, RecursionError):
            raise _error(422, 'INVALID_REQUEST') from None
        if not isinstance(decoded, dict):
            raise _error(422, 'INVALID_REQUEST')
        return decoded

    @app.post('/ask')
    def ask(request: Request, body=Depends(json_body)):
        if set(body) != {'session_id', 'request_id', 'question'} or any(type(value) is not str for value in body.values()):
            raise _error(422, 'INVALID_REQUEST')
        turns.submit(body)
        session_id, request_id = body['session_id'], body['request_id']
        notify_key = f'{session_id}:{request_id}'

        async def stream():
            stream_started = monotonic()
            hub = get_listen_hub()
            loop = asyncio.get_running_loop()
            waiter = asyncio.Event() if hub is not None else None
            if hub is not None and waiter is not None:
                hub.register_async(TURN_EVENTS_CHANNEL, notify_key, loop, waiter)
            log.info('qa_sse_open session_id=%s request_id=%s pg_listen=%s',
                     session_id, request_id, hub is not None)
            try:
                last = 0
                heartbeat = monotonic()
                last_db_check = 0.0
                while True:
                    if await request.is_disconnected():
                        log.info('qa_sse_disconnect session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                 session_id, request_id, last, (monotonic() - stream_started) * 1000)
                        return
                    if waiter is not None:
                        waiter.clear()
                    try:
                        events = await run_in_threadpool(turns.events, session_id, request_id)
                        last_db_check = monotonic()
                    except (SQLAlchemyError, TurnError) as exc:
                        code = exc.code if isinstance(exc, TurnError) else 'SERVICE_UNAVAILABLE'
                        message = exc.message if isinstance(exc, TurnError) else _MESSAGES['SERVICE_UNAVAILABLE']
                        log.warning('qa_sse_error session_id=%s request_id=%s code=%s error=%s duration_ms=%.1f',
                                    session_id, request_id, code, type(exc).__name__, (monotonic() - stream_started) * 1000)
                        yield _sse('error', {'code': code, 'message': message})
                        return
                    for name, data in events[last:]:
                        last += 1
                        heartbeat = monotonic()
                        yield _sse(name, data)
                        if name == 'done':
                            done_status = data.get('status') if isinstance(data, dict) else '-'
                            log.info('qa_sse_done session_id=%s request_id=%s status=%s events=%d duration_ms=%.1f',
                                     session_id, request_id, done_status, last, (monotonic() - stream_started) * 1000)
                            return
                    if await request.is_disconnected():
                        return
                    if hub is not None and hub.connected and waiter is not None:
                        while True:
                            now = monotonic()
                            next_hb = max(0.05, _SSE_HEARTBEAT_SECONDS - (now - heartbeat))
                            next_poll = max(0.05, _SSE_FALLBACK_POLL_SECONDS - (now - last_db_check))
                            try:
                                await asyncio.wait_for(waiter.wait(), timeout=min(next_hb, next_poll))
                                break
                            except asyncio.TimeoutError:
                                if await request.is_disconnected():
                                    return
                                now = monotonic()
                                if now - heartbeat >= _SSE_HEARTBEAT_SECONDS:
                                    yield ': heartbeat\n\n'
                                    heartbeat = now
                                if now - last_db_check >= _SSE_FALLBACK_POLL_SECONDS or not hub.connected:
                                    break
                    else:
                        if monotonic() - heartbeat >= _SSE_HEARTBEAT_SECONDS:
                            yield ': heartbeat\n\n'
                            heartbeat = monotonic()
                        await asyncio.sleep(settings.qa_poll_seconds)
            finally:
                if hub is not None and waiter is not None:
                    hub.unregister_async(TURN_EVENTS_CHANNEL, notify_key, loop, waiter)

        return StreamingResponse(stream(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/suggestions')
    def suggest(body=Depends(json_body)):
        if set(body) != {'query'} or type(body['query']) is not str:
            raise _error(422, 'INVALID_REQUEST')
        return turns.suggest(body['query'])

    def batch(body):
        if set(body) != {'items'} or not isinstance(body['items'], list) or not body['items']:
            raise _error(422, 'INVALID_REQUEST')
        try:
            if schema_check is None:
                check_runtime_schema(turns.store.engine, require_initialized=True)
            else:
                schema_check()
        except ValueError:
            raise _error(503, 'SERVICE_UNAVAILABLE') from None
        return body['items']

    @app.post('/sync/faqs')
    def sync_faqs(body=Depends(json_body)):
        items = batch(body)
        # Apply every FAQ change and publish the updated snapshot inside a single atomic transaction.
        if hasattr(turns, 'sync_batch'):
            receipts = turns.sync_batch(
                items,
                lambda conn, item: receive_item(
                    'faq', item, SimpleNamespace(sync_item=partial(sync_faq_item, conn, publish=False)), None,
                ),
            )
            log.info('qa_sync_faqs count=%d', len(receipts))
            return {'items': receipts}
        deferred = SimpleNamespace(sync_item=partial(turns.sync_item, publish=False))
        receipts = [receive_item('faq', item, deferred, None) for item in items]
        turns.publish_faq()
        log.info('qa_sync_faqs count=%d', len(receipts))
        return {'items': receipts}

    @app.post('/sync/documents')
    def sync_documents(body=Depends(json_body)):
        items = batch(body)
        try:
            if hasattr(knowledge, 'sync_batch') and hasattr(getattr(knowledge, 'store', None), 'sync_item_in_tx'):
                receipts = knowledge.sync_batch(
                    items,
                    lambda conn, item: receive_item(
                        'document', item,
                        SimpleNamespace(sync_item=partial(knowledge.store.sync_item_in_tx, conn)),
                        settings.qa_file_origin,
                    ),
                )
                log.info('qa_sync_documents count=%d', len(receipts))
                return {'items': receipts}
            receipts = [receive_item('document', item, knowledge, settings.qa_file_origin) for item in items]
            log.info('qa_sync_documents count=%d', len(receipts))
            return {'items': receipts}
        except ProviderError as exc:
            log.warning('qa_sync_documents_provider_error error=%s', type(exc).__name__)
            raise _error(503, 'SERVICE_UNAVAILABLE') from None

    return app
