"""Shared Bearer authentication and sanitized access-logging ASGI middleware."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hmac
import logging
from time import monotonic
from typing import Any
from uuid import uuid4

from fastapi.responses import JSONResponse

from preflight_ai.platform.logging_setup import sanitize_log_value


__all__ = [
    'AuthDecision',
    'ensure_request_id',
    'extract_bearer_headers',
    'check_bearer_auth',
    'apply_security_headers',
    'SecurityHeadersMiddleware',
    'BearerAuthMiddleware',
]

_DEFAULT_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ('X-Content-Type-Options', 'nosniff'),
    ('X-Frame-Options', 'DENY'),
    ('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'"),
    ('Referrer-Policy', 'no-referrer'),
    ('Cache-Control', 'no-store'),
)
_DEFAULT_SECURITY_HEADERS_RAW: tuple[tuple[bytes, bytes], ...] = tuple(
    (name.lower().encode('ascii'), value.encode('ascii')) for name, value in _DEFAULT_SECURITY_HEADERS
)

_DEFAULT_LOGGER = logging.getLogger('preflight.api.auth')
_DEFAULT_MESSAGES = {
    401: ('UNAUTHENTICATED', '服务凭证缺失或无效。'),
    403: ('FORBIDDEN', '服务凭证无权访问此接口。'),
    413: ('PAYLOAD_TOO_LARGE', '请求体大小超过限制。'),
    503: ('SERVICE_UNAVAILABLE', '服务暂不可用，请稍后重试。'),
}


def _to_bytes(value: bytes | str | None) -> bytes:
    if value is None:
        return b''
    if isinstance(value, bytes):
        return value
    return value.encode('utf-8')


@dataclass(frozen=True)
class AuthDecision:
    allowed: bool
    status_code: int = 200
    reason: str = 'ok'


def ensure_request_id(scope: dict[str, Any]) -> str:
    """Ensure ``scope['state']['request_id']`` holds a non-empty request ID and return it."""
    state = scope.setdefault('state', {})
    existing = state.get('request_id')
    if isinstance(existing, str) and existing.strip():
        return existing
    generated = f'req-{uuid4().hex}'
    state['request_id'] = generated
    return generated


def extract_bearer_headers(scope: dict[str, Any]) -> list[bytes]:
    """Return all raw Authorization header values from an ASGI scope."""
    return [value for name, value in scope.get('headers', ()) if name == b'authorization']


def check_bearer_auth(
    scope: dict[str, Any],
    *,
    expected_token: bytes | str,
    auth_disabled: bool = False,
    forbidden_tokens: Sequence[bytes | str] = (),
    misconfigured: bool = False,
) -> AuthDecision:
    """Validate Authorization: Bearer header with constant-time comparison."""
    if auth_disabled:
        return AuthDecision(True, 200, 'auth_disabled')
    token_bytes = _to_bytes(expected_token)
    if misconfigured or not token_bytes:
        reason = 'token_misconfigured' if misconfigured else 'token_unconfigured'
        return AuthDecision(False, 503, reason)
    auth_headers = extract_bearer_headers(scope)
    if len(auth_headers) == 1 and hmac.compare_digest(auth_headers[0], b'Bearer ' + token_bytes):
        return AuthDecision(True, 200, 'ok')
    if len(auth_headers) == 1:
        for candidate in forbidden_tokens:
            cand_bytes = _to_bytes(candidate)
            if cand_bytes and hmac.compare_digest(auth_headers[0], b'Bearer ' + cand_bytes):
                return AuthDecision(False, 403, 'forbidden_token')
    return AuthDecision(False, 401, 'invalid_token')


def _default_error_response(status_code: int, _reason: str, request_id: str) -> JSONResponse:
    code, message = _DEFAULT_MESSAGES.get(status_code, _DEFAULT_MESSAGES[503])
    headers = {'WWW-Authenticate': 'Bearer'} if status_code == 401 else None
    return JSONResponse(
        {'code': code, 'message': message, 'request_id': request_id},
        status_code=status_code,
        headers=headers,
    )


def apply_security_headers(response: Any) -> Any:
    """Apply baseline HTTP security headers to a Starlette/FastAPI response without overwriting existing values."""
    headers = getattr(response, 'headers', None)
    if headers is not None:
        for name, value in _DEFAULT_SECURITY_HEADERS:
            headers.setdefault(name, value)
    return response


class SecurityHeadersMiddleware:
    """Outermost ASGI middleware adding baseline security headers without overwriting existing ones."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get('type') != 'http':
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message.get('type') == 'http.response.start':
                raw_headers = list(message.get('headers') or ())
                existing = {name.lower() for name, _ in raw_headers}
                for name, value in _DEFAULT_SECURITY_HEADERS_RAW:
                    if name not in existing:
                        raw_headers.append((name, value))
                message = {**message, 'headers': raw_headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class BearerAuthMiddleware:
    """Reusable ASGI middleware for Bearer auth, optional POST size limits, and sanitized access logs."""

    def __init__(
        self,
        app: Any,
        *,
        expected_token: bytes | str,
        auth_disabled: bool = False,
        forbidden_tokens: Sequence[bytes | str] = (),
        misconfigured: bool = False,
        path_prefix: str | None = None,
        exempt_paths: frozenset[str] = frozenset({'/healthz'}),
        generate_request_id: bool = True,
        error_response: Callable[[int, str, str], Any] | None = None,
        logger: logging.Logger | None = None,
        log_prefix: str = 'api',
        access_log_fn: Callable[[dict[str, Any], int, float, str], None] | None = None,
        max_post_bytes: int | None = None,
    ) -> None:
        self.app = app
        self.expected_token = _to_bytes(expected_token)
        self.auth_disabled = bool(auth_disabled)
        self.forbidden_tokens = tuple(_to_bytes(tok) for tok in forbidden_tokens if _to_bytes(tok))
        self.misconfigured = bool(misconfigured)
        self.path_prefix = path_prefix
        self.exempt_paths = frozenset(exempt_paths)
        self.generate_request_id = bool(generate_request_id)
        self.error_response = error_response or _default_error_response
        self.logger = logger or _DEFAULT_LOGGER
        self.log_prefix = log_prefix
        self.access_log_fn = access_log_fn
        self.max_post_bytes = max_post_bytes

    def _is_exempt(self, path: str) -> bool:
        return path in self.exempt_paths

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get('type') != 'http':
            await self.app(scope, receive, send)
            return

        path = scope.get('path', '-')
        if self.path_prefix is not None and not path.startswith(self.path_prefix):
            await self.app(scope, receive, send)
            return

        request_id = ensure_request_id(scope) if self.generate_request_id else str(
            scope.get('state', {}).get('request_id') or ''
        )
        started = monotonic()
        status = 500
        method = scope.get('method', '-')

        async def record_status(message: dict[str, Any]) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            if not self._is_exempt(path):
                decision = check_bearer_auth(
                    scope,
                    expected_token=self.expected_token,
                    auth_disabled=self.auth_disabled,
                    forbidden_tokens=self.forbidden_tokens,
                    misconfigured=self.misconfigured,
                )
                if not decision.allowed:
                    self.logger.warning(
                        '%s_auth_rejected request_id=%s path=%s status=%d reason=%s',
                        self.log_prefix,
                        sanitize_log_value(request_id or '-'),
                        sanitize_log_value(path),
                        decision.status_code,
                        decision.reason,
                    )
                    response = self.error_response(decision.status_code, decision.reason, request_id)
                    await response(scope, receive, record_status)
                    return

            if self.max_post_bytes is not None and method == 'POST':
                body = bytearray()
                while True:
                    event = await receive()
                    if event['type'] == 'http.disconnect':
                        scope.setdefault('state', {})['disconnected'] = True
                        return
                    chunk = event.get('body', b'')
                    if len(body) + len(chunk) > self.max_post_bytes:
                        response = self.error_response(413, 'payload_too_large', request_id)
                        await response(scope, receive, record_status)
                        return
                    body.extend(chunk)
                    if not event.get('more_body'):
                        break
                original_receive = receive
                delivered = False

                async def replay_receive() -> dict[str, Any]:
                    nonlocal delivered
                    if delivered:
                        return await original_receive()
                    delivered = True
                    return {'type': 'http.request', 'body': bytes(body), 'more_body': False}

                receive = replay_receive

            await self.app(scope, receive, record_status)
        finally:
            if scope.get('state', {}).get('disconnected') and status == 500:
                status = 499
            elapsed_ms = (monotonic() - started) * 1000.0
            if self.access_log_fn is not None:
                self.access_log_fn(scope, status, elapsed_ms, request_id)
            else:
                self.logger.info(
                    '%s_access method=%s path=%s status=%d request_id=%s duration_ms=%.1f',
                    self.log_prefix,
                    sanitize_log_value(method),
                    sanitize_log_value(path),
                    status,
                    sanitize_log_value(request_id or '-'),
                    elapsed_ms,
                )
