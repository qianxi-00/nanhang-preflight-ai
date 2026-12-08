from contextlib import asynccontextmanager
import logging
from secrets import compare_digest
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers

from preflight_ai.contracts.sop_v07 import (
    GenerateMinutes, Identifier, MainEnd, MeetingStart, PhaseBatch, PhaseMeetingStart, SkipSupplement, TranscriptBatch,
)
from preflight_ai.modules.sop_review.v07_service import MAIN_FINAL, MESSAGES, MINUTES, Problem, SopService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.logging_setup import configure_api_logging
from preflight_ai.platform.sop_v07_store import Store


PREFIX = '/api/v1/sop'
log = logging.getLogger('sop.v07.api')
lifecycle_log = logging.getLogger('preflight.api.lifecycle')


def problem_response(request_id, problem):
    headers = {'WWW-Authenticate': 'Bearer'} if problem.status == 401 else None
    return JSONResponse({
        'code': problem.code, 'message': MESSAGES.get(problem.code, MESSAGES['SERVICE_UNAVAILABLE']),
        'meeting_id': problem.meeting_id,
        'request_id': request_id, 'next_expected_seq': problem.next_seq,
    }, status_code=problem.status, headers=headers)


class Ingress:
    def __init__(self, app, settings, legacy=None):
        self.app = app
        self.legacy = legacy
        self.token = settings.service_token.get_secret_value().encode()
        self.auth_disabled = bool(getattr(settings, 'auth_disabled', False))
        self.max_bytes = settings.v07_request_max_bytes

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not scope['path'].startswith(PREFIX + '/'):
            await self.app(scope, receive, send)
            return
        if scope.get('state', {}).get('request_id'):
            await self.handle(scope, receive, send)
            return
        request_id = 'req-' + uuid4().hex
        scope.setdefault('state', {})['request_id'] = request_id
        started = monotonic()
        status = 500

        async def record_status(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.handle(scope, receive, record_status)
        finally:
            if scope['state'].get('disconnected') and status == 500:
                status = 499
            route = getattr(scope.get('route'), 'path', None)
            if route is None:
                route = scope['path'] if scope['path'] in (PREFIX + '/meetings/start', PREFIX + '/transcripts') else PREFIX + '/{unmatched}'
            meeting = scope['state'].get('meeting_id') or scope.get('path_params', {}).get('meeting_id')
            meeting = meeting if isinstance(meeting, str) and 0 < len(meeting) <= 256 else None
            log.info('api_access method=%s path=%s status=%s request_id=%s meeting_id=%r duration_ms=%.1f',
                     scope['method'], route, status, request_id, meeting, (monotonic() - started) * 1000)

    async def handle(self, scope, receive, send):
        request_id = scope['state']['request_id']
        headers = Headers(scope=scope)
        if self.auth_disabled:
            problem = None
        elif not self.token:
            log.warning('sop_auth_rejected request_id=%s path=%s status=503 reason=token_unconfigured', request_id, scope['path'])
            problem = Problem(503, 'SERVICE_UNAVAILABLE')
        elif not compare_digest(headers.get('authorization', '').encode(), b'Bearer ' + self.token):
            log.warning('sop_auth_rejected request_id=%s path=%s status=401 reason=invalid_token', request_id, scope['path'])
            problem = Problem(401, 'UNAUTHORIZED')
        else:
            problem = None
        if problem:
            await problem_response(request_id, problem)(scope, receive, send)
            return
        if scope['method'] == 'POST':
            body = bytearray()
            while True:
                event = await receive()
                if event['type'] == 'http.disconnect':
                    scope['state']['disconnected'] = True
                    return
                chunk = event.get('body', b'')
                if len(body) + len(chunk) > self.max_bytes:
                    await problem_response(request_id, Problem(413, 'PAYLOAD_TOO_LARGE'))(scope, receive, send)
                    return
                body.extend(chunk)
                if not event.get('more_body'):
                    break
            original_receive = receive
            delivered = False

            async def receive():
                nonlocal delivered
                if delivered:
                    return await original_receive()
                delivered = True
                return {'type': 'http.request', 'body': bytes(body), 'more_body': False}

            if self.legacy and self.legacy.matches(scope['path'], body):
                await self.legacy.app(scope, receive, send)
                return

        await self.app(scope, receive, send)


def create_app(settings=None, *, store=None, qa=None, protocol=None, legacy=None, risk_model=None):
    configure_api_logging('api')
    settings = settings or Settings()
    if getattr(settings, 'auth_disabled', False):
        lifecycle_log.warning('api_auth_disabled=true protocol=%s qa_enabled=%s risk_enabled=%s',
                              protocol or settings.sop_protocol, settings.qa_enabled, settings.risk_interpretation_enabled)
    else:
        lifecycle_log.info('api_app_init protocol=%s backend=%s qa_enabled=%s risk_enabled=%s qa_share_token=%s',
                           protocol or settings.sop_protocol, settings.model_backend, settings.qa_enabled,
                           settings.risk_interpretation_enabled, settings.qa_share_sop_ingress_token)
    owns_store = store is None
    store = store or Store(settings.database_url)
    if not store.postgres:
        store.setup()
    service = SopService(store, settings, protocol=protocol)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        try:
            yield
        finally:
            close_qa = getattr(application.state, 'close_qa_listener', None)
            if callable(close_qa):
                try:
                    close_qa()
                except Exception as exc:
                    log.warning('qa_listener_close_failed error_type=%s', type(exc).__name__)
            risk_service = getattr(application.state, 'risk_service', None)
            if risk_service is not None:
                try:
                    from preflight_ai.app.risk_api import shutdown_risk_service
                except ImportError:
                    risk_service.close()
                else:
                    await shutdown_risk_service(risk_service)
            if getattr(application.state, 'owns_store', False):
                store.close()

    app = FastAPI(title=f'航前协作算法 {protocol or settings.sop_protocol}', openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service
    app.state.owns_store = owns_store
    app.add_middleware(Ingress, settings=settings, legacy=legacy)
    router = APIRouter(prefix=PREFIX)

    def _request_id(request: Request) -> str:
        rid = getattr(request.state, 'request_id', None)
        return rid if isinstance(rid, str) and rid else 'req-' + uuid4().hex

    @app.get('/healthz', include_in_schema=False)
    def health():
        store.health_check()
        return {'status': 'ok'}

    @app.exception_handler(Problem)
    async def problem_handler(request: Request, exc: Problem):
        return problem_response(_request_id(request), exc)

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request: Request, exc: SQLAlchemyError):
        request_id = _request_id(request)
        log.warning('api_storage_error request_id=%s path=%s error=%s',
                    request_id, request.url.path, type(exc).__name__)
        return problem_response(request_id, Problem(503, 'SERVICE_UNAVAILABLE'))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        candidate = request.path_params.get('meeting_id')
        if candidate is None and isinstance(exc.body, dict):
            candidate = exc.body.get('meeting_id')
        meeting_id = candidate if isinstance(candidate, str) and 0 < len(candidate) <= 256 else None
        request.state.meeting_id = meeting_id
        locs = ['.'.join(str(p) for p in err.get('loc', ())) for err in exc.errors()[:5]]
        if request.url.path == PREFIX + '/transcripts' and any(
            error['type'] == 'too_long' and error['loc'] == ('body', 'segments') for error in exc.errors()
        ):
            problem = Problem(413, 'PAYLOAD_TOO_LARGE', meeting_id)
        else:
            code = 'INVALID_RULE' if request.url.path == PREFIX + '/meetings/start' else 'INVALID_REQUEST'
            problem = Problem(422, code, meeting_id)
        log.warning('api_validation_error request_id=%s path=%s meeting_id=%r code=%s fields=%s',
                    _request_id(request), request.url.path, meeting_id, problem.code, locs)
        return problem_response(_request_id(request), problem)

    Start = PhaseMeetingStart if service.phase_seal else MeetingStart
    Batch = PhaseBatch if service.phase_seal else TranscriptBatch

    @router.post('/meetings/start', status_code=201)
    def start(payload: Start, response: Response, request: Request):
        request.state.meeting_id = payload.meeting_id
        response.status_code, result = service.start(payload)
        return result

    @router.post('/transcripts')
    def transcripts(payload: Batch, request: Request):
        request.state.meeting_id = payload.meeting_id
        return service.ingest(payload)

    if service.phase_seal:
        @router.post('/meetings/{meeting_id}/minutes/generate', status_code=202)
        def skip_supplement(meeting_id: Identifier, payload: SkipSupplement, response: Response, retry: bool = False):
            response.status_code, result = service.skip_supplement(meeting_id, retry=retry)
            return result

        @router.post('/meetings/{meeting_id}/minutes/retry', status_code=202)
        def retry_minutes(meeting_id: Identifier, response: Response):
            response.status_code, result = service.retry_minutes(meeting_id)
            return result
    else:
        @router.post('/meetings/{meeting_id}/main/end', status_code=202)
        def main_end(meeting_id: Identifier, payload: MainEnd, response: Response):
            response.status_code, result = service.trigger(meeting_id, MAIN_FINAL, payload.model_dump())
            return result

        @router.post('/meetings/{meeting_id}/minutes/generate', status_code=202)
        def minutes(meeting_id: Identifier, payload: GenerateMinutes, response: Response):
            response.status_code, result = service.trigger(
                meeting_id, MINUTES, payload.meeting_info.model_dump(mode='json', exclude_unset=True),
            )
            return result

    @router.get('/tasks/{task_id}')
    def task(task_id: Identifier):
        return service.status(task_id)

    app.include_router(router)
    if settings.qa_enabled:
        from preflight_ai.app.qa_api import PREFIX as QA_PREFIX, create_qa_app

        if qa is None:
            from preflight_ai.app.qa_worker import api_services

            qa = api_services(settings)
        qa_app = create_qa_app(settings, *qa)
        app.state.close_qa_listener = getattr(qa_app.state, 'close_qa_listener', None)
        app.mount(QA_PREFIX, qa_app)
    if settings.risk_interpretation_enabled:
        from preflight_ai.app.risk_api import PREFIX as RISK_PREFIX, create_risk_app

        risk_run_store = None
        if getattr(settings, 'risk_interpretation_record_history', True):
            from preflight_ai.platform.risk_store import RiskRunStore

            risk_run_store = RiskRunStore(store.engine)
            try:
                risk_run_store.setup()
            except SQLAlchemyError as exc:
                log.warning('risk_history_setup_failed error_type=%s', type(exc).__name__)
                close_risk_store = getattr(risk_run_store, 'close', None)
                if callable(close_risk_store):
                    close_risk_store()
                risk_run_store = None
        risk_app = create_risk_app(settings, model=risk_model, run_store=risk_run_store)
        app.state.risk_service = risk_app.state.risk_service
        app.mount(RISK_PREFIX, risk_app)
    return app
