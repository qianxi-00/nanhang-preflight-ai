"""Shared sync/async exponential-backoff retry primitives for model, HTTP, and retrieval calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import inspect
import math
import random
import time
from typing import Any, NoReturn, TypeVar


__all__ = [
    'RetryPolicy',
    'parse_retry_after',
    'compute_backoff',
    'is_retryable_model_error',
    'is_retryable_http_status',
    'sleep_with_cancel',
    'asleep_with_cancel',
    'run_with_retry',
    'arun_with_retry',
]

T = TypeVar('T')

_SYNC_EVENT_POLL_SECONDS = 0.02

_NON_RETRYABLE_EXECUTION_CODES = frozenset({
    'MODEL_NOT_CONFIGURED',
    'MODEL_STRUCTURE_UNSUPPORTED',
    'MODEL_CONFIGURATION_CHANGED',
    'INPUT_BUDGET_EXCEEDED',
    'TASK_DEADLINE',
    'TASK_BUDGET_EXHAUSTED',
})


def _model_errors():
    # Lazy import avoids circular dependencies when sop_v07_model imports this module.
    from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, TransportError

    return CallCancelled, ExecutionError, TransportError


def _is_cancelled(cancel_event: Any) -> bool:
    return cancel_event is not None and bool(cancel_event.is_set())


def _abort_cancelled(on_cancel: Callable[[], Any] | None, call_cancelled_cls: type[Exception]) -> NoReturn:
    if on_cancel is not None:
        on_cancel()
    raise call_cancelled_cls()


async def _aabort_cancelled(on_cancel: Callable[[], Any] | None, call_cancelled_cls: type[Exception]) -> NoReturn:
    if on_cancel is not None:
        res = on_cancel()
        if inspect.isawaitable(res):
            await res
    raise call_cancelled_cls()


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    jitter_ratio: float = 0.25
    min_remaining_seconds: float = 0.0


def parse_retry_after(value: Any, *, max_seconds: float | None = None) -> float | None:
    """Parse delta-seconds Retry-After from a response, headers mapping, or scalar value."""
    raw = value
    if raw is None or isinstance(raw, bool):
        return None
    headers = getattr(raw, 'headers', None)
    if headers is not None and hasattr(headers, 'get'):
        raw = headers.get('retry-after')
        if raw is None:
            raw = headers.get('Retry-After')
    elif isinstance(raw, Mapping):
        raw = raw.get('retry-after') if 'retry-after' in raw else raw.get('Retry-After')
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        seconds = float(raw)
    else:
        text = str(raw).strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            return None
    if not math.isfinite(seconds) or seconds < 0.0:
        return None
    if max_seconds is not None:
        return min(seconds, float(max_seconds))
    return seconds


def compute_backoff(
    attempt: int,
    *,
    policy: RetryPolicy,
    retry_after: float | None = None,
    remaining: float | None = None,
    rng: Any = None,
) -> float:
    """Compute bounded exponential backoff (0-based attempt) honoring Retry-After and remaining budget."""
    max_delay = max(0.0, float(policy.max_delay))

    ra: float | None = None
    if retry_after is not None and not isinstance(retry_after, bool):
        try:
            candidate = float(retry_after)
        except (TypeError, ValueError):
            candidate = math.nan
        if math.isfinite(candidate) and candidate >= 0.0:
            ra = candidate

    if ra is not None:
        delay = min(ra, max_delay)
    else:
        base = max(0.0, float(policy.base_delay))
        exp = max(0, int(attempt))
        if base == 0.0 or max_delay == 0.0:
            raw = 0.0
        elif exp >= 100:
            raw = max_delay
        else:
            raw = min(max_delay, base * (2 ** exp))

        jitter = float(policy.jitter_ratio)
        if jitter > 0.0 and raw > 0.0:
            uniform = rng.uniform if rng is not None else random.uniform
            low = max(0.0, 1.0 - jitter)
            high = 1.0 + jitter
            delay = min(max_delay, max(0.0, raw * float(uniform(low, high))))
        else:
            delay = raw

    if not math.isfinite(delay):
        delay = max_delay

    if remaining is not None:
        rem = float(remaining)
        if math.isfinite(rem):
            delay = min(delay, max(0.0, rem))
        elif rem < 0.0:
            delay = 0.0

    return max(0.0, delay)


def is_retryable_http_status(status_code: int) -> bool:
    """Return True for transient HTTP status codes (408, 425, 429, and 5xx)."""
    if isinstance(status_code, bool):
        return False
    return status_code in (408, 425, 429) or 500 <= status_code < 600


def is_retryable_model_error(
    exc: BaseException,
    *,
    include_invalid_output: bool = True,
    include_output_limit: bool = False,
) -> bool:
    """Classify whether a model execution error is safe to retry."""
    if isinstance(exc, asyncio.CancelledError):
        return False
    call_cancelled_cls, execution_error_cls, transport_error_cls = _model_errors()
    if isinstance(exc, call_cancelled_cls):
        return False
    if isinstance(exc, transport_error_cls):
        return True
    if isinstance(exc, execution_error_cls):
        if not getattr(exc, 'retryable', False):
            return False
        code = getattr(exc, 'code', None)
        if code in _NON_RETRYABLE_EXECUTION_CODES:
            return False
        if code == 'MODEL_INVALID_OUTPUT':
            return bool(include_invalid_output)
        if code == 'MODEL_OUTPUT_LIMIT':
            return bool(include_output_limit)
        return True
    return False


def sleep_with_cancel(delay: float, cancel_event: Any = None) -> bool:
    """Sleep up to ``delay`` seconds; return True immediately if ``cancel_event`` is set."""
    if _is_cancelled(cancel_event):
        return True
    wait = float(delay)
    if wait <= 0.0 or not math.isfinite(wait):
        return False
    if cancel_event is not None:
        return bool(cancel_event.wait(wait))
    time.sleep(wait)
    return False


async def asleep_with_cancel(delay: float, cancel_event: Any = None) -> bool:
    """Asynchronously sleep up to ``delay`` seconds; supports both asyncio.Event and threading.Event."""
    if _is_cancelled(cancel_event):
        return True
    wait = float(delay)
    if wait <= 0.0 or not math.isfinite(wait):
        return False
    if cancel_event is None:
        await asyncio.sleep(wait)
        return False
    if isinstance(cancel_event, asyncio.Event) or inspect.iscoroutinefunction(getattr(cancel_event, 'wait', None)):
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=wait)
            return True
        except TimeoutError:
            return _is_cancelled(cancel_event)

    deadline = time.monotonic() + wait
    while True:
        if _is_cancelled(cancel_event):
            return True
        left = deadline - time.monotonic()
        if left <= 0.0:
            return _is_cancelled(cancel_event)
        await asyncio.sleep(min(_SYNC_EVENT_POLL_SECONDS, left))


def run_with_retry(
    fn: Callable[[], T],
    *,
    policy: RetryPolicy,
    is_retryable: Callable[[Exception], bool],
    get_retry_after: Callable[[Exception], float | None] | None = None,
    remaining_fn: Callable[[], float | None] | None = None,
    cancel_event: Any = None,
    on_retry: Callable[[int, float, Exception], Any] | None = None,
    on_cancel: Callable[[], Any] | None = None,
) -> T:
    """Execute ``fn()`` synchronously with bounded exponential backoff, deadline, and cancel checks."""
    call_cancelled_cls, _, _ = _model_errors()
    max_retries = max(0, int(policy.max_retries))
    for attempt in range(max_retries + 1):
        if _is_cancelled(cancel_event):
            _abort_cancelled(on_cancel, call_cancelled_cls)
        try:
            return fn()
        except Exception as exc:
            if _is_cancelled(cancel_event):
                _abort_cancelled(on_cancel, call_cancelled_cls)
            if isinstance(exc, call_cancelled_cls):
                if on_cancel is not None:
                    on_cancel()
                raise
            if attempt >= max_retries or not is_retryable(exc):
                raise
            remaining = remaining_fn() if remaining_fn is not None else None
            if remaining is not None and float(remaining) <= float(policy.min_remaining_seconds):
                raise
            retry_after = get_retry_after(exc) if get_retry_after is not None else getattr(exc, 'retry_after', None)
            delay = compute_backoff(attempt, policy=policy, retry_after=retry_after, remaining=remaining)
            if on_retry is not None:
                on_retry(attempt + 1, delay, exc)
            if sleep_with_cancel(delay, cancel_event):
                _abort_cancelled(on_cancel, call_cancelled_cls)
    raise AssertionError('unreachable')  # pragma: no cover


async def arun_with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy,
    is_retryable: Callable[[Exception], bool],
    get_retry_after: Callable[[Exception], float | None] | None = None,
    remaining_fn: Callable[[], float | None] | None = None,
    cancel_event: Any = None,
    on_retry: Callable[[int, float, Exception], Any] | None = None,
    on_cancel: Callable[[], Any] | None = None,
) -> T:
    """Execute ``await fn()`` asynchronously with bounded exponential backoff, deadline, and cancel checks."""
    call_cancelled_cls, _, _ = _model_errors()
    max_retries = max(0, int(policy.max_retries))
    for attempt in range(max_retries + 1):
        if _is_cancelled(cancel_event):
            await _aabort_cancelled(on_cancel, call_cancelled_cls)
        try:
            return await fn()
        except Exception as exc:
            if _is_cancelled(cancel_event):
                await _aabort_cancelled(on_cancel, call_cancelled_cls)
            if isinstance(exc, call_cancelled_cls):
                if on_cancel is not None:
                    res = on_cancel()
                    if inspect.isawaitable(res):
                        await res
                raise
            if attempt >= max_retries or not is_retryable(exc):
                raise
            remaining = remaining_fn() if remaining_fn is not None else None
            if remaining is not None and float(remaining) <= float(policy.min_remaining_seconds):
                raise
            retry_after = get_retry_after(exc) if get_retry_after is not None else getattr(exc, 'retry_after', None)
            delay = compute_backoff(attempt, policy=policy, retry_after=retry_after, remaining=remaining)
            if on_retry is not None:
                res = on_retry(attempt + 1, delay, exc)
                if inspect.isawaitable(res):
                    await res
            if await asleep_with_cancel(delay, cancel_event):
                await _aabort_cancelled(on_cancel, call_cancelled_cls)
    raise AssertionError('unreachable')  # pragma: no cover
