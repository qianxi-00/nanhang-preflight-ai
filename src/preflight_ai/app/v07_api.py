from contextlib import asynccontextmanager
import logging
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from preflight_ai.contracts.sop_v07 import Identifier, PhaseBatch, PhaseMeetingStart, SkipSupplement
from preflight_ai.modules.sop_review.v07_service import MESSAGES, Problem, SopService
from preflight_ai.platform.asgi_auth import (
    BearerAuthMiddleware,
    SecurityHeadersMiddleware,
    apply_security_headers,
)
from preflight_ai.platform.config import Settings
from preflight_ai.platform.logging_setup import configure_api_logging, sanitize_log_value
from preflight_ai.platform.sop_v07_store import Store


PREFIX = '/api/v1/sop'
log = logging.getLogger('sop.v07.api')
lifecycle_log = logging.getLogger('preflight.api.lifecycle')

_HTTP_STATUS_ENVELOPE: dict[int, tuple[str, str]] = {
    400: ('INVALID_REQUEST', MESSAGES['INVALID_REQUEST']),
    401: ('UNAUTHORIZED', MESSAGES['UNAUTHORIZED']),
    403: ('FORBIDDEN', '服务凭证无权访问此接口。'),
    404: ('NOT_FOUND', '请求的接口不存在。'),
    405: ('METHOD_NOT_ALLOWED', '不支持的请求方法。'),
    413: ('PAYLOAD_TOO_LARGE', MESSAGES['PAYLOAD_TOO_LARGE']),
    422: ('INVALID_REQUEST', MESSAGES['INVALID_REQUEST']),
    429: ('RATE_LIMITED', '请求过于频繁，请稍后重试。'),
}


def problem_response(request_id, problem):
    headers = {'WWW-Authenticate': 'Bearer'} if problem.status == 401 else None
    return JSONResponse({
        'code': problem.code, 'message': MESSAGES.get(problem.code, MESSAGES['SERVICE_UNAVAILABLE']),
        'meeting_id': problem.meeting_id,
        'request_id': request_id, 'next_expected_seq': problem.next_seq,
    }, status_code=problem.status, headers=headers)


def _sop_auth_error(status_code: int, _reason: str, request_id: str) -> JSONResponse:
    if status_code == 503:
        return problem_response(request_id, Problem(503, 'SERVICE_UNAVAILABLE'))
    if status_code == 413:
        return problem_response(request_id, Problem(413, 'PAYLOAD_TOO_LARGE'))
    return problem_response(request_id, Problem(401, 'UNAUTHORIZED'))


def _sop_access_log(scope: dict, status: int, elapsed_ms: float, request_id: str) -> None:
    route = getattr(scope.get('route'), 'path', None)
    if route is None:
        path = scope.get('path', '-')
        route = path if path in (PREFIX + '/meetings/start', PREFIX + '/transcripts') else PREFIX + '/{unmatched}'
    meeting = scope.get('state', {}).get('meeting_id') or scope.get('path_params', {}).get('meeting_id')
    meeting = meeting if isinstance(meeting, str) and 0 < len(meeting) <= 256 else None
    log.info(
        'api_access method=%s path=%s status=%s request_id=%s meeting_id=%r duration_ms=%.1f',
        sanitize_log_value(scope.get('method', '-')),
        sanitize_log_value(route),
        status,
        sanitize_log_value(request_id),
        meeting,
        elapsed_ms,
    )


def create_app(settings=None, *, store=None, qa=None, protocol=None, risk_model=None):
    configure_api_logging('api')
    settings = settings or Settings()
    if getattr(settings, 'auth_disabled', False):
        lifecycle_log.warning('api_auth_disabled=true protocol=0.8.0 qa_enabled=%s risk_enabled=%s',
                              settings.qa_enabled, settings.risk_interpretation_enabled)
    else:
        lifecycle_log.info('api_app_init protocol=0.8.0 backend=%s qa_enabled=%s risk_enabled=%s qa_share_token=%s',
                           settings.model_backend, settings.qa_enabled,
                           settings.risk_interpretation_enabled, settings.qa_share_sop_ingress_token)
    owns_store = store is None
    store = store or Store(settings.database_url, role='api')
    if store.sqlite:
        store.setup()
    service = SopService(store, settings, protocol='0.8.0')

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
            close_qa_services = getattr(application.state, 'close_qa_services', None)
            if callable(close_qa_services):
                try:
                    close_qa_services()
                except Exception as exc:
                    log.warning('qa_services_close_failed error_type=%s', type(exc).__name__)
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

    app = FastAPI(title='航前协作算法 0.8.0', openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service
    app.state.owns_store = owns_store
    inbound_token = settings.service_token.get_secret_value().encode()
    outbound_tokens = tuple(
        tok for tok in (
            settings.sop_result_token.get_secret_value().encode(),
            settings.qa_provider_token.get_secret_value().encode(),
            settings.qa_file_token.get_secret_value().encode(),
        )
        if tok
    )
    misconfigured = bool(inbound_token and inbound_token in outbound_tokens)
    app.add_middleware(
        BearerAuthMiddleware,
        expected_token=inbound_token,
        auth_disabled=bool(getattr(settings, 'auth_disabled', False)),
        misconfigured=misconfigured,
        path_prefix=PREFIX + '/',
        exempt_paths=frozenset(),
        error_response=_sop_auth_error,
        logger=log,
        log_prefix='sop',
        access_log_fn=_sop_access_log,
        max_post_bytes=settings.v07_request_max_bytes,
    )
    app.add_middleware(SecurityHeadersMiddleware)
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
                    sanitize_log_value(request_id), sanitize_log_value(request.url.path), type(exc).__name__)
        return problem_response(request_id, Problem(503, 'SERVICE_UNAVAILABLE'))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        candidate = request.path_params.get('meeting_id')
        if candidate is None and isinstance(exc.body, dict):
            candidate = exc.body.get('meeting_id')
        meeting_id = candidate if isinstance(candidate, str) and 0 < len(candidate) <= 256 else None
        request.state.meeting_id = meeting_id
        locs = [sanitize_log_value('.'.join(str(p) for p in err.get('loc', ()))) for err in exc.errors()[:5]]
        if request.url.path == PREFIX + '/transcripts' and any(
            error['type'] == 'too_long' and error['loc'] == ('body', 'segments') for error in exc.errors()
        ):
            problem = Problem(413, 'PAYLOAD_TOO_LARGE', meeting_id)
        else:
            code = 'INVALID_RULE' if request.url.path == PREFIX + '/meetings/start' else 'INVALID_REQUEST'
            problem = Problem(422, code, meeting_id)
        log.warning('api_validation_error request_id=%s path=%s meeting_id=%r code=%s fields=%s',
                    sanitize_log_value(_request_id(request)), sanitize_log_value(request.url.path),
                    meeting_id, problem.code, locs)
        return problem_response(_request_id(request), problem)

    @app.exception_handler(RecursionError)
    async def recursion_error(request: Request, _exc: RecursionError):
        request_id = _request_id(request)
        log.warning('api_recursion_error request_id=%s path=%s',
                    sanitize_log_value(request_id), sanitize_log_value(request.url.path))
        return problem_response(request_id, Problem(422, 'INVALID_REQUEST'))

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        request_id = _request_id(request)
        status = exc.status_code if isinstance(exc.status_code, int) and 400 <= exc.status_code < 600 else 500
        code, message = _HTTP_STATUS_ENVELOPE.get(
            status,
            ('SERVICE_UNAVAILABLE', MESSAGES['SERVICE_UNAVAILABLE']) if status >= 500
            else ('INVALID_REQUEST', MESSAGES['INVALID_REQUEST']),
        )
        headers = {'WWW-Authenticate': 'Bearer'} if status == 401 else None
        return JSONResponse(
            {
                'code': code,
                'message': message,
                'meeting_id': None,
                'request_id': request_id,
                'next_expected_seq': None,
            },
            status_code=status,
            headers=headers,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        request_id = _request_id(request)
        log.error(
            'api_unexpected_error request_id=%s path=%s error=%s',
            sanitize_log_value(request_id),
            sanitize_log_value(request.url.path),
            type(exc).__name__,
            exc_info=True,
        )
        return apply_security_headers(problem_response(request_id, Problem(500, 'SERVICE_UNAVAILABLE')))

    @router.post('/meetings/start', status_code=201)
    def start(payload: PhaseMeetingStart, response: Response, request: Request):
        request.state.meeting_id = payload.meeting_id
        response.status_code, result = service.start(payload)
        return result

    @router.post('/transcripts')
    def transcripts(payload: PhaseBatch, request: Request):
        request.state.meeting_id = payload.meeting_id
        return service.ingest(payload)

    @router.post('/meetings/{meeting_id}/minutes/generate', status_code=202)
    def skip_supplement(meeting_id: Identifier, payload: SkipSupplement, response: Response, retry: bool = False):
        response.status_code, result = service.skip_supplement(meeting_id, retry=retry)
        return result

    @router.post('/meetings/{meeting_id}/minutes/retry', status_code=202)
    def retry_minutes(meeting_id: Identifier, response: Response):
        response.status_code, result = service.retry_minutes(meeting_id)
        return result

    @router.get('/tasks/{task_id}')
    def task(task_id: Identifier):
        return service.status(task_id)

    app.include_router(router)
    if settings.qa_enabled:
        from preflight_ai.app.qa_api import PREFIX as QA_PREFIX, create_qa_app

        close_qa_services = None
        if qa is None:
            from preflight_ai.app.qa_services import create_api_services

            qa_turns_svc, qa_sync_svc, close_qa_services = create_api_services(settings)
            qa = (qa_turns_svc, qa_sync_svc)
        qa_app = create_qa_app(settings, *qa)
        app.state.close_qa_listener = getattr(qa_app.state, 'close_qa_listener', None)
        app.state.close_qa_services = close_qa_services
        app.mount(QA_PREFIX, qa_app)
    if settings.risk_interpretation_enabled:
        from preflight_ai.app.risk_api import PREFIX as RISK_PREFIX, create_risk_app

        risk_run_store = None
        if getattr(settings, 'risk_interpretation_record_history', True):
            from preflight_ai.platform.risk_store import RiskRunStore

            risk_run_store = RiskRunStore(store.engine, role='api')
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
