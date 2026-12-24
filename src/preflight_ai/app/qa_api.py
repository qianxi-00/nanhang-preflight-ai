import asyncio
from functools import partial
import json
import logging
import sys
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from typing import Any
import weakref

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from preflight_ai.modules.qa.sync import receive_item
from preflight_ai.modules.qa.turns import TurnError
from preflight_ai.platform.asgi_auth import (
    BearerAuthMiddleware,
    SecurityHeadersMiddleware,
    apply_security_headers,
)
from preflight_ai.platform.logging_setup import sanitize_log_value
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import ProviderError
from preflight_ai.platform.qa_sync_ledger import PgListenHub, TURN_EVENTS_CHANNEL, postgres_dsn
from preflight_ai.platform.qa_turn_store import sync_faq_item
from preflight_ai.platform.wakeup import AdaptivePoll, TOPIC_QA_TURN_EVENT, WakeupBus


PREFIX = '/api/v1/qa'
log = logging.getLogger('preflight.qa.api')
_SSE_HEARTBEAT_SECONDS = 10.0
_SSE_FALLBACK_POLL_SECONDS = 30.0
_HUB_MAX_POLL_SECONDS = 1.0
_HUB_BACKOFF_FACTOR = 1.5
_HUB_MAX_CONSECUTIVE_ERRORS = 3
_HUB_ERROR_BACKOFF_BASE = 0.08
_HUB_ERROR_BACKOFF_MAX = 0.5
_HUB_MAX_TOTAL_SUBSCRIBERS = 256
_HUB_MAX_PER_TURN_SUBSCRIBERS = 8
_SYNC_MAX_ITEMS = 500
_TRANSIENT_POLL_ERRORS = (SQLAlchemyError, TimeoutError, ConnectionError, OSError)


def _is_transient_poll_error(exc: BaseException) -> bool:
    return isinstance(exc, _TRANSIENT_POLL_ERRORS) or (
        isinstance(exc, TurnError) and exc.status == 503 and exc.code == 'SERVICE_UNAVAILABLE'
    )
_MESSAGES = {
    'UNAUTHENTICATED': '服务凭证缺失或无效。',
    'FORBIDDEN': '服务凭证无权访问此接口。',
    'NOT_FOUND': '请求的接口不存在。',
    'METHOD_NOT_ALLOWED': '不支持的请求方法。',
    'PAYLOAD_TOO_LARGE': '请求体大小超过限制。',
    'RATE_LIMITED': '当前流式问答连接过多，请稍后重试。',
    'INVALID_REQUEST': '请求参数或内容无效。',
    'SERVICE_UNAVAILABLE': '知识问答暂不可用，请稍后重试。',
}
_AUTH_CODES = {
    401: 'UNAUTHENTICATED',
    403: 'FORBIDDEN',
    503: 'SERVICE_UNAVAILABLE',
}
_HTTP_STATUS_CODES = {
    401: 'UNAUTHENTICATED',
    403: 'FORBIDDEN',
    404: 'NOT_FOUND',
    405: 'METHOD_NOT_ALLOWED',
    413: 'PAYLOAD_TOO_LARGE',
    429: 'RATE_LIMITED',
}


def _problem(status, code, message=None):
    return JSONResponse({'code': code, 'message': message or _MESSAGES[code]}, status_code=status,
                        headers={'WWW-Authenticate': 'Bearer'} if status == 401 else None)


def _error(status, code):
    return TurnError(status, code, _MESSAGES[code])


def _qa_auth_error(status_code: int, _reason: str, _request_id: str) -> JSONResponse:
    return _problem(status_code, _AUTH_CODES.get(status_code, 'SERVICE_UNAVAILABLE'))


def _qa_access_log(scope: dict[str, Any], status: int, elapsed_ms: float, _request_id: str) -> None:
    log.info(
        'qa_api_access method=%s path=%s status=%s duration_ms=%.1f',
        sanitize_log_value(scope.get('method', '-')),
        sanitize_log_value(scope.get('path', '-')),
        status,
        elapsed_ms,
    )


def _sse(name, data):
    return 'event: ' + name + '\ndata: ' + json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n\n'


class _StreamSlot:
    __slots__ = ('key', 'loop', 'event', 'events', 'error', 'done', 'closed', 'consecutive_errors')

    def __init__(self, key: tuple[str, str], loop: asyncio.AbstractEventLoop) -> None:
        self.key = key
        self.loop = loop
        self.event = asyncio.Event()
        self.events: list[tuple[str, dict[str, Any]]] | None = None
        self.error: BaseException | None = None
        self.done = False
        self.closed = False
        self.consecutive_errors = 0


class _PgWakeProxy:
    """Fallback adapter for stubs implementing only register_async so PG NOTIFY bumps _wake_seq and _last_wakeup_at."""

    __slots__ = ('_hub', '_event')

    def __init__(self, hub: 'TurnStreamHub', event: asyncio.Event) -> None:
        self._hub = hub
        self._event = event

    def set(self) -> None:
        self._hub._last_wakeup_at = monotonic()
        self._hub._wake_seq += 1
        self._event.set()


def _wake_slot(slot: _StreamSlot, current_loop: asyncio.AbstractEventLoop | None = None) -> None:
    if current_loop is not None and slot.loop is current_loop:
        slot.event.set()
        return
    if not slot.loop.is_closed():
        try:
            slot.loop.call_soon_threadsafe(slot.event.set)
        except RuntimeError:
            pass


class TurnStreamHub:
    """Process-local O(1) batched SSE turn-event hub driven by UDP wakeup, PG LISTEN, and AdaptivePoll.

    All concurrent ``/api/v1/qa/ask`` streams register ``(session_id, request_id)`` here and share
    a single background dispatcher task that fetches new events via ``turns.events_batch(active_keys)``.
    """

    def __init__(
        self,
        turns: Any,
        *,
        poll_seconds: float = 0.25,
        pg_dsn: str | None = None,
        wakeup_bus: WakeupBus | None = None,
        max_total_subscribers: int = _HUB_MAX_TOTAL_SUBSCRIBERS,
        max_per_turn_subscribers: int = _HUB_MAX_PER_TURN_SUBSCRIBERS,
    ) -> None:
        self._turns = turns
        initial = max(0.005, float(poll_seconds))
        self._poll_cfg = AdaptivePoll(
            initial=initial,
            max_interval=max(initial, _HUB_MAX_POLL_SECONDS),
            factor=_HUB_BACKOFF_FACTOR,
            active_interval=min(initial, 0.05),
        )
        self._pg_dsn = pg_dsn
        self._owns_bus = wakeup_bus is None
        self._bus = WakeupBus() if self._owns_bus else wakeup_bus
        self._max_total_subscribers = max(1, int(max_total_subscribers))
        self._max_per_turn_subscribers = max(1, int(max_per_turn_subscribers))
        self._init_lock = Lock()
        self._udp_listener = None
        self._pg_hub: PgListenHub | None = None
        self._closed = False
        self._last_wakeup_at = 0.0
        self._wake_seq = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._pg_wake_proxy: _PgWakeProxy | None = None
        self._runner: asyncio.Task[None] | None = None
        self._subscribers: dict[tuple[str, str], set[_StreamSlot]] = {}
        self._pending_total = 0
        self._pending_per_turn: dict[tuple[str, str], int] = {}
        self._force_poll = False
        self._current_delay = self._poll_cfg.initial
        self.batch_calls = 0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_wakeup_at(self) -> float:
        return self._last_wakeup_at

    @property
    def udp_active(self) -> bool:
        return bool(self._udp_listener is not None and self._udp_listener.active)

    @property
    def pg_connected(self) -> bool:
        return bool(self._pg_hub is not None and self._pg_hub.connected)

    @property
    def active_streams(self) -> int:
        return sum(len(bucket) for bucket in self._subscribers.values())

    def ensure_listeners_started(self) -> None:
        if self._closed:
            return
        if self._udp_listener is not None and (self._pg_dsn is None or self._pg_hub is not None):
            return
        with self._init_lock:
            if self._closed:
                return
            if self._udp_listener is None:
                self._udp_listener = self._bus.listen(TOPIC_QA_TURN_EVENT, on_wakeup=self._on_external_wakeup)
            if self._pg_dsn is not None and self._pg_hub is None:
                pg_hub = PgListenHub(self._pg_dsn, (TURN_EVENTS_CHANNEL,))
                if hasattr(pg_hub, 'register_callback'):
                    pg_hub.register_callback(TURN_EVENTS_CHANNEL, '', self._on_external_wakeup)
                self._pg_hub = pg_hub

    def _on_external_wakeup(self, _payload: str = '') -> None:
        self._last_wakeup_at = monotonic()
        self._wake_seq += 1
        self._signal_loop()

    def _signal_loop(self) -> None:
        loop = self._loop
        ev = self._wake_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def _ensure_runner(self, loop: asyncio.AbstractEventLoop) -> None:
        self.ensure_listeners_started()
        if self._closed:
            return
        if self._loop is loop and self._runner is not None and not self._runner.done():
            return
        old_loop = self._loop
        old_runner = self._runner
        old_wake_event = self._wake_event
        if self._pg_hub is not None and old_loop is not None and self._pg_wake_proxy is not None:
            self._pg_hub.unregister_async(TURN_EVENTS_CHANNEL, '', old_loop, self._pg_wake_proxy)
            self._pg_wake_proxy = None
        if old_runner is not None and not old_runner.done():
            if old_loop is not None and not old_loop.is_closed():
                if old_loop is loop:
                    old_runner.cancel()
                else:
                    try:
                        if old_wake_event is not None:
                            old_loop.call_soon_threadsafe(old_wake_event.set)
                        old_loop.call_soon_threadsafe(old_runner.cancel)
                    except RuntimeError:
                        pass
            else:
                try:
                    old_runner.cancel()
                except RuntimeError:
                    pass
        if old_loop is not None and old_loop is not loop:
            stale_slots = [slot for bucket in self._subscribers.values() for slot in list(bucket)]
            self._subscribers.clear()
            for slot in stale_slots:
                slot.error = _error(503, 'SERVICE_UNAVAILABLE')
                _wake_slot(slot)
        self._loop = loop
        self._wake_event = asyncio.Event()
        if self._pg_hub is not None and not hasattr(self._pg_hub, 'register_callback'):
            self._pg_wake_proxy = _PgWakeProxy(self, self._wake_event)
            self._pg_hub.register_async(TURN_EVENTS_CHANNEL, '', loop, self._pg_wake_proxy)
        self._runner = loop.create_task(self._run_loop(loop, self._wake_event), name='qa-turn-stream-hub')

    def reserve_capacity(self, key: tuple[str, str]) -> None:
        total = self.active_streams + self._pending_total
        per_turn = len(self._subscribers.get(key, ())) + self._pending_per_turn.get(key, 0)
        if total >= self._max_total_subscribers or per_turn >= self._max_per_turn_subscribers:
            raise _error(429, 'RATE_LIMITED')
        self._pending_total += 1
        self._pending_per_turn[key] = self._pending_per_turn.get(key, 0) + 1

    def release_capacity(self, key: tuple[str, str]) -> None:
        self._pending_total = max(0, self._pending_total - 1)
        cur = self._pending_per_turn.get(key, 0)
        if cur <= 1:
            self._pending_per_turn.pop(key, None)
        else:
            self._pending_per_turn[key] = cur - 1

    def register(self, key: tuple[str, str], *, immediate: bool = False) -> _StreamSlot:
        loop = asyncio.get_running_loop()
        slot = _StreamSlot(key, loop)
        if self._closed:
            slot.closed = True
            slot.done = True
            slot.event.set()
            return slot
        total = self.active_streams + self._pending_total
        per_turn = len(self._subscribers.get(key, ())) + self._pending_per_turn.get(key, 0)
        if total >= self._max_total_subscribers or per_turn >= self._max_per_turn_subscribers:
            raise _error(429, 'RATE_LIMITED')
        self._ensure_runner(loop)
        was_empty = not self._subscribers
        self._subscribers.setdefault(key, set()).add(slot)
        if immediate:
            self._force_poll = True
            self._wake_seq += 1
            if self._wake_event is not None:
                self._wake_event.set()
        elif was_empty:
            self._current_delay = self._poll_cfg.initial
            if self._wake_event is not None:
                self._wake_event.set()
        elif self._current_delay > self._poll_cfg.initial:
            self._current_delay = self._poll_cfg.initial
        return slot

    def unregister(self, slot: _StreamSlot) -> None:
        bucket = self._subscribers.get(slot.key)
        if bucket is not None:
            bucket.discard(slot)
            if not bucket:
                self._subscribers.pop(slot.key, None)

    def _fetch_batch(
        self,
        keys: list[tuple[str, str]],
    ) -> tuple[dict[tuple[str, str], tuple[str | None, list[tuple[str, dict[str, Any]]]]], dict[tuple[str, str], BaseException]]:
        if callable(getattr(self._turns, 'events_batch', None)):
            self.batch_calls += 1
            return self._turns.events_batch(keys), {}
        # Fallback for lightweight test stubs implementing only single-key events().
        self.batch_calls += 1
        data: dict[tuple[str, str], tuple[str | None, list[tuple[str, dict[str, Any]]]]] = {}
        errors: dict[tuple[str, str], BaseException] = {}
        for key in keys:
            sid, rid = key
            try:
                ev = self._turns.events(sid, rid)
            except Exception as exc:
                errors[key] = exc
            else:
                status = None
                if ev and ev[-1][0] == 'done' and isinstance(ev[-1][1], dict):
                    status = ev[-1][1].get('status')
                data[key] = (status, ev)
        return data, errors

    async def _run_loop(self, my_loop: asyncio.AbstractEventLoop, wake_event: asyncio.Event) -> None:
        seen_seq = self._wake_seq
        self._current_delay = self._poll_cfg.initial
        consecutive_batch_errors = 0
        try:
            while not self._closed and self._loop is my_loop:
                try:
                    if not self._subscribers:
                        wake_event.clear()
                        if not self._subscribers and not self._closed and self._loop is my_loop:
                            await wake_event.wait()
                        self._current_delay = self._poll_cfg.initial
                        consecutive_batch_errors = 0
                        continue

                    if self._force_poll or self._wake_seq != seen_seq:
                        self._force_poll = False
                        wake_event.clear()
                    else:
                        wait_cap = _SSE_FALLBACK_POLL_SECONDS if self.pg_connected else self._current_delay
                        wake_event.clear()
                        if not self._force_poll and self._wake_seq == seen_seq and not self._closed and self._loop is my_loop:
                            try:
                                await asyncio.wait_for(wake_event.wait(), timeout=wait_cap)
                            except asyncio.TimeoutError:
                                pass
                            else:
                                self._current_delay = self._poll_cfg.initial
                                self._force_poll = False

                    if self._closed or self._loop is not my_loop or not self._subscribers:
                        continue

                    seen_seq = self._wake_seq
                    keys = list(self._subscribers.keys())
                    try:
                        batch_data, key_errors = await run_in_threadpool(self._fetch_batch, keys)
                    except Exception as exc:
                        is_transient = _is_transient_poll_error(exc)
                        consecutive_batch_errors = (
                            consecutive_batch_errors + 1 if is_transient else _HUB_MAX_CONSECUTIVE_ERRORS
                        )
                        log.warning(
                            'qa_turn_hub_fetch_error error=%s active=%d consecutive_failures=%d transient=%s',
                            type(exc).__name__, len(keys), consecutive_batch_errors, is_transient,
                            exc_info=not is_transient,
                        )
                        if consecutive_batch_errors >= _HUB_MAX_CONSECUTIVE_ERRORS:
                            for key in keys:
                                for slot in list(self._subscribers.get(key, ())):
                                    slot.error = exc
                                    _wake_slot(slot, my_loop)
                            consecutive_batch_errors = 0
                            self._current_delay = min(
                                self._poll_cfg.max_interval,
                                max(self._poll_cfg.initial, self._current_delay * self._poll_cfg.factor),
                            )
                        else:
                            backoff = min(
                                _HUB_ERROR_BACKOFF_MAX,
                                _HUB_ERROR_BACKOFF_BASE * (2 ** (consecutive_batch_errors - 1)),
                            )
                            self._force_poll = True
                            await asyncio.sleep(backoff)
                        continue

                    consecutive_batch_errors = 0
                    any_progress = False
                    max_transient_key_failures = 0
                    for key, exc in key_errors.items():
                        is_transient = _is_transient_poll_error(exc)
                        for slot in list(self._subscribers.get(key, ())):
                            slot.consecutive_errors = (
                                slot.consecutive_errors + 1 if is_transient else _HUB_MAX_CONSECUTIVE_ERRORS
                            )
                            log.warning(
                                'qa_turn_hub_key_fetch_error error=%s consecutive_failures=%d transient=%s',
                                type(exc).__name__, slot.consecutive_errors, is_transient,
                            )
                            if slot.consecutive_errors >= _HUB_MAX_CONSECUTIVE_ERRORS:
                                slot.error = exc
                                _wake_slot(slot, my_loop)
                                any_progress = True
                            else:
                                max_transient_key_failures = max(max_transient_key_failures, slot.consecutive_errors)

                    for key in keys:
                        if key in key_errors:
                            continue
                        entry = batch_data.get(key)
                        if entry is None:
                            continue
                        status, events = entry
                        for slot in list(self._subscribers.get(key, ())):
                            slot.consecutive_errors = 0
                            prev_len = -1 if slot.events is None else len(slot.events)
                            if len(events) > prev_len or (status is not None and not slot.done):
                                slot.events = events
                                if status is not None:
                                    slot.done = True
                                _wake_slot(slot, my_loop)
                                any_progress = True

                    if max_transient_key_failures > 0:
                        backoff = min(
                            _HUB_ERROR_BACKOFF_MAX,
                            _HUB_ERROR_BACKOFF_BASE * (2 ** (max_transient_key_failures - 1)),
                        )
                        self._force_poll = True
                        await asyncio.sleep(backoff)
                    elif any_progress:
                        self._current_delay = self._poll_cfg.initial
                    else:
                        self._current_delay = min(
                            self._poll_cfg.max_interval,
                            max(self._poll_cfg.initial, self._current_delay * self._poll_cfg.factor),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    is_transient = _is_transient_poll_error(exc)
                    consecutive_batch_errors = (
                        consecutive_batch_errors + 1 if is_transient else _HUB_MAX_CONSECUTIVE_ERRORS
                    )
                    log.warning(
                        'qa_turn_hub_loop_error error=%s active=%d consecutive_failures=%d transient=%s',
                        type(exc).__name__, self.active_streams, consecutive_batch_errors, is_transient,
                        exc_info=not is_transient,
                    )
                    if consecutive_batch_errors >= _HUB_MAX_CONSECUTIVE_ERRORS:
                        for bucket in list(self._subscribers.values()):
                            for slot in list(bucket):
                                slot.error = exc
                                _wake_slot(slot, my_loop)
                        consecutive_batch_errors = 0
                        self._current_delay = min(
                            self._poll_cfg.max_interval,
                            max(self._poll_cfg.initial, self._current_delay * self._poll_cfg.factor),
                        )
                        await asyncio.sleep(self._current_delay)
                    else:
                        backoff = min(
                            _HUB_ERROR_BACKOFF_MAX,
                            _HUB_ERROR_BACKOFF_BASE * (2 ** (consecutive_batch_errors - 1)),
                        )
                        self._force_poll = True
                        await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            return

    def close(self) -> None:
        with self._init_lock:
            if self._closed:
                return
            self._closed = True
            udp_listener = self._udp_listener
            self._udp_listener = None
            pg_hub = self._pg_hub
            self._pg_hub = None
            pg_proxy = self._pg_wake_proxy
            self._pg_wake_proxy = None
            loop = self._loop
            runner = self._runner
            wake_event = self._wake_event
            self._runner = None
        active_slots = [slot for bucket in list(self._subscribers.values()) for slot in list(bucket)]
        for slot in active_slots:
            slot.closed = True
            slot.done = True
            _wake_slot(slot)
        if pg_hub is not None:
            if hasattr(pg_hub, 'unregister_callback'):
                pg_hub.unregister_callback(TURN_EVENTS_CHANNEL, '', self._on_external_wakeup)
            if loop is not None and pg_proxy is not None:
                pg_hub.unregister_async(TURN_EVENTS_CHANNEL, '', loop, pg_proxy)
        if loop is not None and not loop.is_closed():
            if wake_event is not None:
                try:
                    loop.call_soon_threadsafe(wake_event.set)
                except RuntimeError:
                    pass
            if runner is not None and not runner.done():
                try:
                    loop.call_soon_threadsafe(runner.cancel)
                except RuntimeError:
                    pass
        if udp_listener is not None:
            udp_listener.close()
        if self._owns_bus:
            self._bus.close()
        if pg_hub is not None:
            pg_hub.close()


def create_qa_app(settings, turns, knowledge):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    auth_disabled = bool(getattr(settings, 'auth_disabled', False))
    share_sop_token = settings.qa_share_sop_ingress_token
    ingress_token = settings.service_token if share_sop_token else settings.qa_service_token
    token = ingress_token.get_secret_value().encode()
    provider_token = settings.qa_provider_token.get_secret_value().encode()
    file_token = settings.qa_file_token.get_secret_value().encode()
    sop_result_token = settings.sop_result_token.get_secret_value().encode()
    sop_token = settings.service_token.get_secret_value().encode()
    misconfigured = (
        not token
        or token == provider_token
        or (bool(file_token) and token == file_token)
        or (bool(sop_result_token) and token == sop_result_token)
        or (not share_sop_token and token == sop_token)
    )
    app.add_middleware(
        BearerAuthMiddleware,
        expected_token=token,
        auth_disabled=auth_disabled,
        forbidden_tokens=(provider_token,) if provider_token else (),
        misconfigured=misconfigured,
        exempt_paths=frozenset(),
        generate_request_id=False,
        error_response=_qa_auth_error,
        logger=log,
        log_prefix='qa',
        access_log_fn=_qa_access_log,
    )
    app.add_middleware(SecurityHeadersMiddleware)

    schema_check = getattr(turns, 'check_new_work', None)
    turn_store = getattr(turns, 'store', None)
    pg_dsn = postgres_dsn(getattr(turn_store, 'engine', None))
    stream_hub = TurnStreamHub(turns, poll_seconds=settings.qa_poll_seconds, pg_dsn=pg_dsn)
    weakref.finalize(app, stream_hub.close)
    app.state.turn_stream_hub = stream_hub
    app.state.close_qa_listener = stream_hub.close

    async def known(request, exc):
        log.warning('qa_known_error path=%s status=%s code=%s',
                    sanitize_log_value(request.url.path), exc.status, exc.code)
        return _problem(exc.status, exc.code, exc.message)

    app.add_exception_handler(TurnError, known)
    knowledge_mod = sys.modules.get('preflight_ai.modules.qa.knowledge')
    knowledge_err = getattr(knowledge_mod, 'KnowledgeError', None) if knowledge_mod is not None else None
    if knowledge_err is not None:
        app.add_exception_handler(knowledge_err, known)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        log.warning('qa_storage_error path=%s error=%s',
                    sanitize_log_value(request.url.path), type(exc).__name__, exc_info=True)
        return _problem(503, 'SERVICE_UNAVAILABLE')

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        status = exc.status_code if isinstance(exc.status_code, int) and 400 <= exc.status_code < 600 else 500
        code = _HTTP_STATUS_CODES.get(status, 'SERVICE_UNAVAILABLE' if status >= 500 else 'INVALID_REQUEST')
        return _problem(status, code)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        log.error(
            'qa_unexpected_error path=%s error=%s',
            sanitize_log_value(request.url.path),
            type(exc).__name__,
            exc_info=True,
        )
        return apply_security_headers(_problem(500, 'SERVICE_UNAVAILABLE'))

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

    @app.get('/readiness')
    def readiness():
        if callable(getattr(turns, 'readiness', None)):
            return turns.readiness()
        faq_etag = None
        enabled_faq_count = 0
        store = getattr(turns, 'store', None)
        if store is not None and callable(getattr(store, 'faq_readiness', None)):
            faq_etag, enabled_faq_count = store.faq_readiness()
        stats = {'active_doc_count': 0, 'processing_doc_count': 0, 'failed_doc_count': 0, 'total_doc_count': None}
        stats_fn = (
            getattr(knowledge, 'readiness_stats', None)
            or getattr(getattr(knowledge, 'store', None), 'readiness_stats', None)
        )
        if callable(stats_fn):
            stats = stats_fn()
        active_docs = int(stats.get('active_doc_count', 0))
        processing_docs = int(stats.get('processing_doc_count', 0))
        failed_docs = int(stats.get('failed_doc_count', 0))
        total_docs = stats.get('total_doc_count')
        if faq_etag is None:
            ready, detail = False, 'faq_snapshot_missing'
        elif active_docs > 0:
            ready, detail = True, 'ready'
        elif processing_docs > 0:
            ready, detail = False, 'documents_processing'
        elif enabled_faq_count > 0 and total_docs == 0:
            ready, detail = True, 'faq_only'
        else:
            ready, detail = False, 'no_active_documents'
        return {
            'ready': ready,
            'faq_etag': faq_etag,
            'enabled_faq_count': int(enabled_faq_count),
            'active_doc_count': active_docs,
            'processing_doc_count': processing_docs,
            'failed_doc_count': failed_docs,
            'detail': detail,
        }

    @app.post('/ask')
    async def ask(request: Request, body=Depends(json_body)):
        if set(body) != {'session_id', 'request_id', 'question'} or any(type(value) is not str for value in body.values()):
            raise _error(422, 'INVALID_REQUEST')
        session_id, request_id = body['session_id'], body['request_id']
        safe_session_id = sanitize_log_value(session_id)
        safe_request_id = sanitize_log_value(request_id)
        turn_key = (session_id, request_id)
        stream_hub.reserve_capacity(turn_key)
        slot: _StreamSlot | None = None
        try:
            stream_hub.ensure_listeners_started()
            submitted_at = monotonic()
            if callable(getattr(turns, 'submit_turn', None)):
                created = bool(await run_in_threadpool(turns.submit_turn, body))
            else:
                await run_in_threadpool(turns.submit, body)
                created = False
            immediate = (stream_hub.last_wakeup_at >= submitted_at) if created else True
        finally:
            stream_hub.release_capacity(turn_key)

        if not stream_hub.closed:
            slot = stream_hub.register(turn_key, immediate=immediate)

        async def stream():
            stream_started = monotonic()
            log.info(
                'qa_sse_open session_id=%s request_id=%s pg_listen=%s udp_wakeup=%s created=%s',
                safe_session_id,
                safe_request_id,
                pg_dsn is not None,
                stream_hub.udp_active,
                created,
            )
            last = 0
            heartbeat = monotonic()
            try:
                if created:
                    # Emit the known initial progress frame immediately without a redundant 1ms empty DB query.
                    yield _sse('progress', {'stage': 'faq_match'})
                    last = 1
                if slot is None or stream_hub.closed:
                    return
                while True:
                    if stream_hub.closed or slot.closed:
                        log.info('qa_sse_shutdown session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                 safe_session_id, safe_request_id, last, (monotonic() - stream_started) * 1000)
                        return
                    if await request.is_disconnected():
                        log.info('qa_sse_disconnect session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                 safe_session_id, safe_request_id, last, (monotonic() - stream_started) * 1000)
                        return
                    if not slot.event.is_set():
                        next_hb = max(0.05, _SSE_HEARTBEAT_SECONDS - (monotonic() - heartbeat))
                        try:
                            await asyncio.wait_for(slot.event.wait(), timeout=next_hb)
                        except asyncio.TimeoutError:
                            if stream_hub.closed or slot.closed:
                                log.info('qa_sse_shutdown session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                         safe_session_id, safe_request_id, last, (monotonic() - stream_started) * 1000)
                                return
                            if await request.is_disconnected():
                                log.info('qa_sse_disconnect session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                         safe_session_id, safe_request_id, last, (monotonic() - stream_started) * 1000)
                                return
                            now = monotonic()
                            if now - heartbeat >= _SSE_HEARTBEAT_SECONDS:
                                yield ': heartbeat\n\n'
                                heartbeat = now
                            continue
                    slot.event.clear()
                    if stream_hub.closed or slot.closed:
                        log.info('qa_sse_shutdown session_id=%s request_id=%s events=%d duration_ms=%.1f',
                                 safe_session_id, safe_request_id, last, (monotonic() - stream_started) * 1000)
                        return
                    if slot.error is not None:
                        exc = slot.error
                        code = exc.code if isinstance(exc, TurnError) else 'SERVICE_UNAVAILABLE'
                        message = exc.message if isinstance(exc, TurnError) else _MESSAGES['SERVICE_UNAVAILABLE']
                        log.warning('qa_sse_error session_id=%s request_id=%s code=%s error=%s duration_ms=%.1f',
                                    safe_session_id, safe_request_id, code, type(exc).__name__, (monotonic() - stream_started) * 1000)
                        yield _sse('error', {'code': code, 'message': message})
                        return
                    events = slot.events or []
                    for name, data in events[last:]:
                        last += 1
                        heartbeat = monotonic()
                        yield _sse(name, data)
                        if name == 'done':
                            done_status = data.get('status') if isinstance(data, dict) else '-'
                            log.info('qa_sse_done session_id=%s request_id=%s status=%s events=%d duration_ms=%.1f',
                                     safe_session_id, safe_request_id, done_status, last, (monotonic() - stream_started) * 1000)
                            return
            finally:
                if slot is not None:
                    stream_hub.unregister(slot)

        cleanup = BackgroundTask(stream_hub.unregister, slot) if slot is not None else None
        return StreamingResponse(
            stream(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
            background=cleanup,
        )

    @app.post('/suggestions')
    def suggest(body=Depends(json_body)):
        if set(body) != {'query'} or type(body['query']) is not str:
            raise _error(422, 'INVALID_REQUEST')
        return turns.suggest(body['query'])

    def batch(body):
        if set(body) != {'items'} or not isinstance(body['items'], list) or not body['items']:
            raise _error(422, 'INVALID_REQUEST')
        if len(body['items']) > _SYNC_MAX_ITEMS:
            raise TurnError(422, 'INVALID_REQUEST', f'单次同步条目数不能超过 {_SYNC_MAX_ITEMS} 条。')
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
