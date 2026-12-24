from contextlib import asynccontextmanager
import json
import logging
import re
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from preflight_ai.contracts.risk_interpretation import (
    RiskErrorCode,
    RiskInterpretRequest,
    RiskInterpretResponse,
    RiskProblem,
)
from preflight_ai.modules.risk_interpretation.service import RiskInterpretationService, RiskServiceError
from preflight_ai.platform.asgi_auth import (
    BearerAuthMiddleware,
    SecurityHeadersMiddleware,
    apply_security_headers,
)
from preflight_ai.platform.logging_setup import sanitize_log_value


PREFIX = '/api/v1/risk'
log = logging.getLogger('preflight.risk.api')
_SAFE_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')

_MESSAGES: dict[RiskErrorCode, str] = {
    'UNAUTHENTICATED': '服务凭证缺失或无效。',
    'FORBIDDEN': '无权访问 AI 风险解读接口。',
    'INVALID_REQUEST': '请求参数或内容不符合接口契约。',
    'INPUT_TOO_LARGE': '请求体或事实源数据超出安全输入上限。',
    'RATE_LIMITED': '当前风险解读并发请求过多，请稍后退避重试。',
    'MODEL_CALL_FAILED': '模型服务调用失败，请稍后重试或点击重新生成。',
    'VALIDATION_FAILED': '模型输出未通过反幻觉事实核验，请稍后重试或点击重新生成。',
    'SERVICE_UNAVAILABLE': '风险解读服务暂不可用，请稍后重试。',
    'MODEL_TIMEOUT': '风险解读处理超时，请稍后重试或点击重新生成。',
}


def _problem(
    status: int,
    code: RiskErrorCode,
    request_id: str,
    *,
    retryable: bool,
    message: str | None = None,
) -> JSONResponse:
    body = RiskProblem(
        code=code,
        message=message or _MESSAGES[code],
        request_id=request_id,
        retryable=retryable,
    ).model_dump(mode='json')
    headers = {'WWW-Authenticate': 'Bearer'} if status == 401 else None
    return JSONResponse(body, status_code=status, headers=headers)


def _request_id_for(request: Request) -> str:
    existing = getattr(request.state, 'request_id', None)
    if isinstance(existing, str) and existing.strip():
        return existing
    generated = f'req-{uuid4().hex}'
    request.state.request_id = generated
    return generated


def _risk_auth_error(status_code: int, _reason: str, request_id: str) -> JSONResponse:
    if status_code == 503:
        return _problem(503, 'SERVICE_UNAVAILABLE', request_id, retryable=True)
    if status_code == 403:
        return _problem(403, 'FORBIDDEN', request_id, retryable=False)
    return _problem(401, 'UNAUTHENTICATED', request_id, retryable=False)


def _risk_access_log(scope: dict, status: int, elapsed_ms: float, request_id: str) -> None:
    final_req_id = scope.get('state', {}).get('request_id') or request_id
    log.info(
        'risk_api_access method=%s path=%s status=%s request_id=%s duration_ms=%.1f',
        sanitize_log_value(scope.get('method', '-')),
        sanitize_log_value(scope.get('path', '-')),
        status,
        sanitize_log_value(final_req_id),
        elapsed_ms,
    )


async def shutdown_risk_service(service_or_app: RiskInterpretationService | FastAPI | None) -> None:
    """Flush async risk audit queue and close owned model and dedicated DB pool."""
    if service_or_app is None:
        return
    service = (
        getattr(service_or_app.state, 'risk_service', None)
        if isinstance(service_or_app, FastAPI)
        else service_or_app
    )
    if service is None:
        return
    if hasattr(service, 'aclose') and callable(service.aclose):
        await service.aclose()
    elif hasattr(service, 'close') and callable(service.close):
        service.close()


def create_risk_app(
    settings,
    *,
    service: RiskInterpretationService | None = None,
    model=None,
    run_store=None,
) -> FastAPI:
    owns_service = service is None
    active_service = (
        service if service is not None else RiskInterpretationService(settings, model=model, run_store=run_store)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if owns_service:
                await shutdown_risk_service(active_service)
            elif hasattr(active_service, 'flush_audit_queue'):
                await active_service.flush_audit_queue()

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.risk_service = active_service

    explicit_risk = settings.risk_service_token.get_secret_value().encode()
    sop_token = settings.service_token.get_secret_value().encode()
    qa_token = settings.qa_service_token.get_secret_value().encode()
    expected_token = explicit_risk or sop_token
    outbound_tokens = tuple(
        tok for tok in (
            settings.sop_result_token.get_secret_value().encode(),
            settings.qa_provider_token.get_secret_value().encode(),
            settings.qa_file_token.get_secret_value().encode(),
        )
        if tok
    )
    misconfigured = bool(expected_token and expected_token in outbound_tokens)
    forbidden_tokens = tuple(tok for tok in (sop_token, qa_token) if tok and tok != expected_token)
    app.add_middleware(
        BearerAuthMiddleware,
        expected_token=expected_token,
        auth_disabled=bool(getattr(settings, 'auth_disabled', False)),
        forbidden_tokens=forbidden_tokens,
        misconfigured=misconfigured,
        exempt_paths=frozenset(),
        error_response=_risk_auth_error,
        logger=log,
        log_prefix='risk',
        access_log_fn=_risk_access_log,
    )
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(RiskServiceError)
    async def known_error(request: Request, exc: RiskServiceError):
        return _problem(
            exc.status,
            exc.code,
            exc.request_id or _request_id_for(request),
            retryable=exc.retryable,
            message=exc.message,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, _exc: RequestValidationError):
        return _problem(422, 'INVALID_REQUEST', _request_id_for(request), retryable=False)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        req_id = _request_id_for(request)
        log.error(
            'risk_api_unexpected_error request_id=%s error_type=%s',
            sanitize_log_value(req_id),
            type(exc).__name__,
            exc_info=True,
        )
        return apply_security_headers(_problem(503, 'SERVICE_UNAVAILABLE', req_id, retryable=True))

    async def parsed_request(request: Request) -> RiskInterpretRequest:
        req_id = _request_id_for(request)
        limit = settings.risk_interpretation_request_max_bytes
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise RiskServiceError(
                    422,
                    'INPUT_TOO_LARGE',
                    f'请求正文超过 {limit} 字节。',
                    retryable=False,
                    request_id=req_id,
                )
            data.extend(chunk)

        try:
            decoded = json.loads(data)
        except (ValueError, RecursionError):
            raise RiskServiceError(
                422,
                'INVALID_REQUEST',
                _MESSAGES['INVALID_REQUEST'],
                retryable=False,
                request_id=req_id,
            ) from None

        if not isinstance(decoded, dict):
            raise RiskServiceError(
                422,
                'INVALID_REQUEST',
                _MESSAGES['INVALID_REQUEST'],
                retryable=False,
                request_id=req_id,
            )

        candidate_req_id = decoded.get('request_id')
        if isinstance(candidate_req_id, str):
            if not _SAFE_REQUEST_ID_RE.fullmatch(candidate_req_id):
                log.warning(
                    'risk_api_invalid_request_id request_id=%s candidate=%s',
                    sanitize_log_value(req_id),
                    sanitize_log_value(candidate_req_id, max_len=128),
                )
                flight_raw = decoded.get('flight') if isinstance(decoded.get('flight'), dict) else {}
                rule_raw = decoded.get('rule') if isinstance(decoded.get('rule'), dict) else {}
                await active_service.record_run_best_effort(
                    request_id=req_id,
                    rule_id=sanitize_log_value(rule_raw.get('rule_id') or '-'),
                    rule_name=sanitize_log_value(rule_raw.get('rule_name') or ''),
                    flight_no=sanitize_log_value(flight_raw.get('flight_no') or ''),
                    flight_date=sanitize_log_value(flight_raw.get('flight_date') or ''),
                    status='failed',
                    http_status=422,
                    error_code='INVALID_REQUEST',
                    retryable=False,
                    request_payload=None,
                    response_payload={
                        'code': 'INVALID_REQUEST',
                        'message': _MESSAGES['INVALID_REQUEST'],
                        'request_id': req_id,
                        'retryable': False,
                    },
                )
                raise RiskServiceError(
                    422,
                    'INVALID_REQUEST',
                    _MESSAGES['INVALID_REQUEST'],
                    retryable=False,
                    request_id=req_id,
                )
            req_id = candidate_req_id
            request.state.request_id = req_id

        try:
            return RiskInterpretRequest.model_validate(decoded)
        except ValidationError as exc:
            locs = [sanitize_log_value('.'.join(str(p) for p in err.get('loc', ()))) for err in exc.errors()[:5]]
            log.warning('risk_api_validation_error request_id=%s fields=%s', sanitize_log_value(req_id), locs)
            flight_raw = decoded.get('flight') if isinstance(decoded.get('flight'), dict) else {}
            rule_raw = decoded.get('rule') if isinstance(decoded.get('rule'), dict) else {}
            await active_service.record_run_best_effort(
                request_id=req_id,
                rule_id=sanitize_log_value(rule_raw.get('rule_id') or '-'),
                rule_name=sanitize_log_value(rule_raw.get('rule_name') or ''),
                flight_no=sanitize_log_value(flight_raw.get('flight_no') or ''),
                flight_date=sanitize_log_value(flight_raw.get('flight_date') or ''),
                status='failed',
                http_status=422,
                error_code='INVALID_REQUEST',
                retryable=False,
                request_payload=None,
                response_payload={
                    'code': 'INVALID_REQUEST',
                    'message': _MESSAGES['INVALID_REQUEST'],
                    'request_id': req_id,
                    'retryable': False,
                },
            )
            raise RiskServiceError(
                422,
                'INVALID_REQUEST',
                _MESSAGES['INVALID_REQUEST'],
                retryable=False,
                request_id=req_id,
            ) from None

    @app.post('/interpret', response_model=RiskInterpretResponse)
    async def interpret(
        request: Request,
        payload: RiskInterpretRequest = Depends(parsed_request),
    ) -> RiskInterpretResponse:
        req_id = payload.request_id or _request_id_for(request)
        return await active_service.interpret(payload, request_id=req_id)

    return app
