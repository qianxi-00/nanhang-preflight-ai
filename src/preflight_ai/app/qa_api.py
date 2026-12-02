import asyncio
from functools import partial
import json
from secrets import compare_digest
from time import monotonic
from types import SimpleNamespace

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from preflight_ai.modules.qa.knowledge import KnowledgeError
from preflight_ai.modules.qa.sync import receive_item
from preflight_ai.modules.qa.turns import TurnError
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import ProviderError


PREFIX = '/api/v1/qa'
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
        self.share_sop_token = settings.qa_share_sop_ingress_token
        ingress_token = settings.service_token if self.share_sop_token else settings.qa_service_token
        self.token = ingress_token.get_secret_value().encode()
        self.provider_token = settings.qa_provider_token.get_secret_value().encode()
        self.sop_token = settings.service_token.get_secret_value().encode()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        auth = [value for name, value in scope['headers'] if name == b'authorization']
        if (not self.token or self.token == self.provider_token or
                (not self.share_sop_token and self.token == self.sop_token)):
            response = _problem(503, 'SERVICE_UNAVAILABLE')
        elif len(auth) == 1 and compare_digest(auth[0], b'Bearer ' + self.token):
            await self.app(scope, receive, send)
            return
        elif len(auth) == 1 and self.provider_token and compare_digest(auth[0], b'Bearer ' + self.provider_token):
            response = _problem(403, 'FORBIDDEN')
        else:
            response = _problem(401, 'UNAUTHENTICATED')
        await response(scope, receive, send)


def _sse(name, data):
    return 'event: ' + name + '\ndata: ' + json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n\n'


def create_qa_app(settings, turns, knowledge):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.add_middleware(_Ingress, settings=settings)
    schema_check = getattr(turns, 'check_new_work', None)

    @app.exception_handler(TurnError)
    @app.exception_handler(KnowledgeError)
    async def known(request, exc):
        return _problem(exc.status, exc.code, exc.message)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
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
    def ask(body=Depends(json_body)):
        if set(body) != {'session_id', 'request_id', 'question'} or any(type(value) is not str for value in body.values()):
            raise _error(422, 'INVALID_REQUEST')
        turns.submit(body)

        async def stream():
            last = 0
            heartbeat = monotonic()
            while True:
                try:
                    events = await run_in_threadpool(turns.events, body['session_id'], body['request_id'])
                except (SQLAlchemyError, TurnError):
                    # A lost stream resumes from the persisted beginning on the same request ID.
                    return
                for name, data in events[last:]:
                    last += 1
                    heartbeat = monotonic()
                    yield _sse(name, data)
                    if name == 'done':
                        return
                if monotonic() - heartbeat >= 10:
                    yield ': heartbeat\n\n'
                    heartbeat = monotonic()
                await asyncio.sleep(settings.qa_poll_seconds)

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
        # Each enabled change would otherwise store a full copy of the inventory. Publish once per batch.
        deferred = SimpleNamespace(sync_item=partial(turns.sync_item, publish=False))
        receipts = [receive_item('faq', item, deferred, None) for item in items]
        turns.publish_faq()
        return {'items': receipts}

    @app.post('/sync/documents')
    def sync_documents(body=Depends(json_body)):
        try:
            return {'items': [receive_item('document', item, knowledge, settings.qa_file_origin) for item in batch(body)]}
        except ProviderError:
            raise _error(503, 'SERVICE_UNAVAILABLE') from None

    return app
