import asyncio
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import random
import re
import ssl
from threading import Event, Lock
from time import monotonic, perf_counter, sleep
from types import UnionType
from typing import Annotated, Literal, Union, get_args, get_origin

import httpx
from pydantic import BaseModel, ValidationError

from preflight_ai.platform.retry import (
    RetryPolicy,
    arun_with_retry,
    asleep_with_cancel,
    is_retryable_model_error,
    parse_retry_after,
    run_with_retry,
)
from preflight_ai.platform.sop_v07_model import (
    CallCancelled,
    ExecutionError,
    ProbeResult,
    StructuredModel,
    TransportError,
    fit_input,
    model_task,
)


log = logging.getLogger('preflight.hiagent')
_REQUEST_TRACKER: ContextVar[dict | None] = ContextVar('hiagent_request_tracker', default=None)
_FALLBACK_KEY_CACHE_LIMIT = 256


@contextmanager
def track_hiagent_request() -> Iterator[dict]:
    """Track upstream HiAgent workflow submissions and 504 fallbacks across retries of one request."""
    state = {'submissions': 0, 'sync_504_fallback_used': False}
    token = _REQUEST_TRACKER.set(state)
    try:
        yield state
    finally:
        _REQUEST_TRACKER.reset(token)
PROBE_METHOD = 'hiagent_workflow_json'
_API_PREFIX = '/api/proxy/api/v1'
_PENDING_STATUSES = ('to_start', 'processing')
_REMOTE_TERMINAL_FAILURE_STATUSES = ('failed', 'stopped', 'interrupted', 'timeout')
_TERMINAL_STATUSES = ('success', *_REMOTE_TERMINAL_FAILURE_STATUSES)
_ALL_STATUSES = (*_PENDING_STATUSES, *_TERMINAL_STATUSES)
_THINK_BLOCK = re.compile(r'<think>.*?</think>', re.S)
_ORPHAN_THINK_END = re.compile(r'^.*?</think>', re.S)
_WRAPPER_KEYS = ('raw_output', 'output', 'text', 'result', 'data')
_SAFE_ID = re.compile(r'^[A-Za-z0-9._-]{1,128}$')
_SAFE_LOC_PART = re.compile(r'^[A-Za-z0-9_.-]{1,40}$')
_INT_STR = re.compile(r'^[+-]?\d+$')
_PARSE_FAILED = object()
_JSON_DECODER = json.JSONDecoder(strict=False)
_DEFAULT_HTTP_LIMITS = httpx.Limits(
    max_connections=128,
    max_keepalive_connections=64,
    keepalive_expiry=30.0,
)

_TRANSIENT_ERROR_CODES = (
    'LLMRateLimitError',
    'LLMUnavailableError',
    'LLMNetworkError',
    'LLMAPIError',
    'InternalError',
    'LLMError',
)
_RETRYABLE_EXEC_ERROR_CODES = ('WorkflowError', 'ToolError')
_REJECTED_EXEC_ERROR_CODES = ('LLMBadRequestError', 'LLMAuthorizationError')
_STRUCTURE_EXEC_ERROR_CODES = ('LLMNotSupportedError',)
_OUTPUT_LIMIT_EXEC_ERROR_CODES = ('LLMOutputLimitError',)
_KNOWN_ERROR_CODES = (
    'LLMTimeoutError',
    *_TRANSIENT_ERROR_CODES,
    *_RETRYABLE_EXEC_ERROR_CODES,
    *_REJECTED_EXEC_ERROR_CODES,
    *_STRUCTURE_EXEC_ERROR_CODES,
    *_OUTPUT_LIMIT_EXEC_ERROR_CODES,
)


@dataclass(frozen=True)
class HiAgentWorkflowCompletion:
    output: str | dict
    status: str
    run_id: str
    cost_token: int | None
    cost_ms: int | None


class _Budget:
    def __init__(self, timeout: float):
        self.deadline = monotonic() + timeout

    def remaining(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TransportError('MODEL_TIMEOUT')
        return remaining


@contextmanager
def _take(lock: Lock, budget: _Budget):
    if not lock.acquire(timeout=budget.remaining()):
        raise TransportError('MODEL_TIMEOUT')
    try:
        budget.remaining()
        yield
    finally:
        lock.release()


def _base(value: str) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        url = httpx.URL(value)
        valid = (
            url.scheme in ('http', 'https')
            and bool(url.host)
            and (url.port is None or 0 < url.port < 65536)
            and not re.search(r'[?#@\\\s]', value)
        )
    except (httpx.InvalidURL, ValueError):
        valid = False
    if not valid:
        return None
    stripped = value.rstrip('/')
    if stripped.endswith(_API_PREFIX):
        return stripped
    return stripped + _API_PREFIX


def _loads(content):
    try:
        return json.loads(content)
    except (TypeError, ValueError, RecursionError):
        return None


def _timeout_for(rem: float) -> httpx.Timeout:
    return httpx.Timeout(rem, connect=min(10.0, rem), pool=min(10.0, rem))


def _route_for(settings, capability=None):
    if hasattr(settings, 'capability_route'):
        return settings.capability_route(capability)
    from preflight_ai.platform.config import CapabilityRoute

    return CapabilityRoute(
        capability=capability,
        backend='hiagent_workflow',
        model_name=getattr(settings, 'model_name', ''),
        thinking=getattr(settings, 'v07_model_thinking', None),
        api_key=settings.hiagent_api_key.get_secret_value(),
        transport_mode=getattr(settings, 'hiagent_transport_mode', 'async'),
        timeout_seconds=None,
    )


def _unconfigured(settings, route=None, *, cached_base: str | None = None, ca_checked: bool = False) -> str | None:
    route = route or _route_for(settings)
    ca = getattr(settings, 'hiagent_ca_file', '')
    user_id = getattr(settings, 'hiagent_user_id', '')
    base_bad = cached_base is None and _base(getattr(settings, 'hiagent_base_url', '')) is None
    ca_bad = (not ca_checked) and bool(ca) and not os.path.isfile(ca)
    checks = (
        ('hiagent_base_url', base_bad),
        ('hiagent_api_key', not re.fullmatch(r'[\x21-\x7e]+', route.api_key)),
        ('hiagent_user_id', not isinstance(user_id, str) or not user_id.strip()),
        ('hiagent_ca_file', ca_bad),
        ('v07_model_structure', getattr(settings, 'v07_model_structure', 'auto') in ('json_schema', 'function_calling')),
    )
    return next((name for name, failed in checks if failed), None)


def _detect_error_code(body: dict) -> str | None:
    """Match known HiAgent error codes strictly from structured error-code fields (never free-text message)."""
    candidates: list[str] = []
    for key in ('error_code', 'errorCode', 'code'):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip())
    err = body.get('error')
    if isinstance(err, dict):
        for key in ('error_code', 'errorCode', 'code', 'type'):
            value = err.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
    nodes = body.get('nodes')
    if isinstance(nodes, dict):
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            for key in ('error_code', 'errorCode', 'code'):
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    candidates.append(value.strip())

    for value in candidates:
        if value in _KNOWN_ERROR_CODES:
            return value
    return None


def _raise_for_hiagent_error(error_code: str, *, http_status: int | None = None, retry_after: float | None = None):
    non_retryable_4xx = (
        http_status is not None
        and 400 <= http_status < 500
        and http_status not in (408, 425, 429)
    )
    if non_retryable_4xx:
        if error_code in _STRUCTURE_EXEC_ERROR_CODES:
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED', retryable=False)
        if error_code in _OUTPUT_LIMIT_EXEC_ERROR_CODES:
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=False)
        raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
    if error_code == 'LLMTimeoutError':
        raise TransportError('MODEL_TIMEOUT')
    if error_code == 'LLMRateLimitError':
        raise TransportError('MODEL_UNAVAILABLE', status=http_status or 429, retry_after=retry_after)
    if error_code in _TRANSIENT_ERROR_CODES:
        raise TransportError('MODEL_UNAVAILABLE', status=http_status, retry_after=retry_after)
    if error_code in _STRUCTURE_EXEC_ERROR_CODES:
        raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
    if error_code in _OUTPUT_LIMIT_EXEC_ERROR_CODES:
        raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
    if error_code in _RETRYABLE_EXEC_ERROR_CODES:
        raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)
    if error_code in _REJECTED_EXEC_ERROR_CODES:
        raise ExecutionError('MODEL_REQUEST_REJECTED')


def _find_fences(text: str) -> list[tuple[int, int, str]]:
    """Linear O(N) markdown fence extractor avoiding regex backtracking on unclosed fences."""
    fences: list[tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find('```', pos)
        if start < 0:
            break
        body_start = start + 3
        if text.startswith('json', body_start):
            body_start += 4
        close = text.find('```', body_start)
        if close < 0:
            break
        fences.append((start, close + 3, text[body_start:close].strip()))
        pos = close + 3
    return fences


def _strip_fence(text: str) -> str:
    cleaned = _THINK_BLOCK.sub('', text).strip()
    fences = _find_fences(cleaned)
    if len(fences) == 1 and fences[0][0] == 0 and fences[0][1] == len(cleaned):
        return fences[0][2]
    if '</think>' in cleaned and not cleaned.startswith('{'):
        cleaned = _ORPHAN_THINK_END.sub('', cleaned).strip()
        fences = _find_fences(cleaned)
        if len(fences) == 1 and fences[0][0] == 0 and fences[0][1] == len(cleaned):
            return fences[0][2]
    if len(fences) == 1:
        start, end, inner = fences[0]
        lead = cleaned[:start].strip()
        tail = cleaned[end:].strip()
        if len(lead) <= 80 and len(tail) <= 40:
            return inner
    return cleaned


def _is_cancelled(cancel_event) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _sync_wait_cancel(delay: float, cancel_event) -> bool:
    if delay <= 0:
        return _is_cancelled(cancel_event)
    if cancel_event is not None:
        return bool(cancel_event.wait(delay))
    sleep(delay)
    return False


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas immediately before '}' or ']' outside JSON string literals."""
    out: list[str] = []
    n = len(text)
    depth = 0
    in_string = False
    escaped = False
    for i, ch in enumerate(text):
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"' and depth > 0:
            in_string = True
            out.append(ch)
            continue
        if ch == '{':
            if depth > 0 or _next_non_ws(text, i + 1) in ('"', '}'):
                depth += 1
            out.append(ch)
            continue
        if ch == '[':
            if depth > 0 or _looks_like_json_array_start(text, i):
                depth += 1
            out.append(ch)
            continue
        if ch in '}]':
            if depth > 0:
                depth -= 1
            out.append(ch)
            continue
        if ch == ',' and depth > 0:
            j = i + 1
            while j < n and text[j] in ' \t\r\n':
                j += 1
            if j < n and text[j] in '}]':
                continue
        out.append(ch)
    return ''.join(out)


def _next_non_ws(text: str, start: int) -> str:
    n = len(text)
    j = start
    while j < n and text[j] in ' \t\r\n':
        j += 1
    return text[j] if j < n else ''


def _looks_like_json_array_start(text: str, bracket_idx: int) -> bool:
    """Distinguish a truncated JSON array prefix from prose brackets like '[3\"管]' or '[2026年]'."""
    n = len(text)
    j = bracket_idx + 1
    while j < n and text[j] in ' \t\r\n':
        j += 1
    if j >= n:
        return True
    ch = text[j]
    if ch in (']', '{', '['):
        return True
    if not (ch in ('"', 't', 'f', 'n', '-') or ch.isdigit()):
        return False
    try:
        _, end = _JSON_DECODER.raw_decode(text, j)
    except (ValueError, RecursionError):
        return ch == '"' and '"' not in text[j + 1:]
    after = _next_non_ws(text, end)
    return after in ('', ',', ']')


def _scan_json_objects(text: str) -> tuple[dict | None, str]:
    """Scan prose for an unambiguous single depth-0 JSON object without descending into nested objects."""
    valid_dicts: list[dict] = []
    stack: list[str] = []
    in_string = False
    escaped = False
    saw_unbalanced = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if stack:
            if in_string:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch in ('{', '['):
                    stack.append(ch)
                elif ch == '}':
                    if stack[-1] == '{':
                        stack.pop()
                    else:
                        saw_unbalanced = True
                elif ch == ']':
                    if stack[-1] == '[':
                        stack.pop()
                    else:
                        saw_unbalanced = True
            i += 1
            continue

        if ch == '{':
            try:
                obj, end = _JSON_DECODER.raw_decode(text, i)
            except (ValueError, RecursionError):
                nxt = _next_non_ws(text, i + 1)
                if nxt == '' or nxt in ('"', '}'):
                    stack.append('{')
                i += 1
                continue
            if isinstance(obj, dict):
                valid_dicts.append(obj)
                if len(valid_dicts) > 1:
                    return None, 'multiple_objects'
            i = max(end, i + 1)
            continue

        if ch == '[':
            try:
                _, end = _JSON_DECODER.raw_decode(text, i)
            except (ValueError, RecursionError):
                if _looks_like_json_array_start(text, i):
                    stack.append('[')
                i += 1
                continue
            i = max(end, i + 1)
            continue

        i += 1

    if stack or in_string or saw_unbalanced:
        return None, 'truncated_json'
    if len(valid_dicts) == 1:
        return valid_dicts[0], 'ok'
    return None, 'json_decode_error'


def _try_json_loads(text: str):
    try:
        return json.loads(text, strict=False)
    except (ValueError, RecursionError):
        return _PARSE_FAILED


def _try_json_loads_with_trailing_comma(text: str):
    parsed = _try_json_loads(text)
    if parsed is not _PARSE_FAILED:
        return parsed
    cleaned = _strip_trailing_commas(text)
    if cleaned != text:
        return _try_json_loads(cleaned)
    return _PARSE_FAILED


def _parse_json_dict_with_reason(value, *, _depth: int = 0) -> tuple[dict | None, str]:
    if isinstance(value, dict):
        return value, 'ok'
    if not isinstance(value, str):
        return None, 'not_str_or_dict'
    cleaned = _strip_fence(value)
    if not cleaned:
        return None, 'empty'

    parsed = _try_json_loads_with_trailing_comma(cleaned)
    if parsed is not _PARSE_FAILED:
        if isinstance(parsed, dict):
            return parsed, 'ok'
        if isinstance(parsed, str) and _depth == 0:
            return _parse_json_dict_with_reason(parsed, _depth=1)
        return None, 'not_json_object'

    # Handle single fenced JSON block even when surrounding prose exceeds _strip_fence lead/tail limits.
    fence_matches = _find_fences(cleaned)
    if len(fence_matches) == 1:
        inner = fence_matches[0][2]
        if inner and inner != cleaned:
            parsed = _try_json_loads_with_trailing_comma(inner)
            if parsed is not _PARSE_FAILED:
                if isinstance(parsed, dict):
                    return parsed, 'ok'
                if isinstance(parsed, str) and _depth == 0:
                    return _parse_json_dict_with_reason(parsed, _depth=1)
                return None, 'not_json_object'

    # Fallback: depth-0 C-backed raw_decode scan in original prose first; try trailing-comma repair only on failure.
    found, reason = _scan_json_objects(cleaned)
    if found is not None or reason in ('multiple_objects', 'truncated_json'):
        return found, reason
    stripped_tc = _strip_trailing_commas(cleaned)
    if stripped_tc != cleaned:
        found, reason = _scan_json_objects(stripped_tc)
        if found is not None or reason in ('multiple_objects', 'truncated_json'):
            return found, reason
    if '</think>' in cleaned:
        after_think = _ORPHAN_THINK_END.sub('', cleaned).strip()
        if after_think and after_think != cleaned:
            return _parse_json_dict_with_reason(after_think, _depth=_depth + 1)
    return None, 'json_decode_error'


def _parse_json_dict(value):
    parsed, _ = _parse_json_dict_with_reason(value)
    return parsed


def _unwrap_annotated(annotation):
    while get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if not args:
            break
        annotation = args[0]
    return annotation


def _split_union(annotation) -> tuple[list, bool]:
    unwrapped = _unwrap_annotated(annotation)
    if get_origin(unwrapped) in (Union, UnionType):
        branches = []
        allows_none = False
        for arg in get_args(unwrapped):
            inner = _unwrap_annotated(arg)
            if inner is type(None):
                allows_none = True
            else:
                branches.append(inner)
        return branches, allows_none
    return [unwrapped], False


def _coerce_value(value, annotation, *, default_is_empty_str: bool = False):
    branches, allows_none = _split_union(annotation)

    if value is None:
        if allows_none:
            return None
        if len(branches) == 1 and get_origin(branches[0]) is list:
            return []
        return None

    str_literals: set[str] = set()
    for branch in branches:
        if get_origin(branch) is Literal:
            for item in get_args(branch):
                if isinstance(item, str):
                    str_literals.add(item)

    if isinstance(value, str):
        if allows_none and value not in str_literals:
            stripped = value.strip()
            if stripped.lower() in ('null', 'none') and stripped not in str_literals:
                return None
            if stripped == '' and not default_is_empty_str and '' not in str_literals:
                return None
        if str_literals:
            if value in str_literals:
                return value
            stripped = value.strip()
            if stripped in str_literals:
                return stripped
        if int in branches:
            stripped = value.strip()
            if _INT_STR.fullmatch(stripped):
                return int(stripped)
        return value

    if isinstance(value, bool):
        return value

    if isinstance(value, list):
        for branch in branches:
            if get_origin(branch) is list:
                elem_args = get_args(branch)
                if elem_args:
                    return [_coerce_value(item, elem_args[0]) for item in value]
                return value
        return value

    if isinstance(value, dict):
        for branch in branches:
            if isinstance(branch, type) and issubclass(branch, BaseModel):
                return _coerce_for_schema(value, branch)
        return value

    return value


def _coerce_for_schema(data, schema):
    """Best-effort benign format normalization guided by a Pydantic BaseModel schema.

    Caller must still validate the returned value with schema.model_validate().
    Never fabricates missing required fields, never coerces bool to int, and never
    strips an unrelated non-empty dict down to {} when zero keys match the schema.
    """
    if not isinstance(data, dict) or not (isinstance(schema, type) and issubclass(schema, BaseModel)):
        return data

    allow_extra = schema.model_config.get('extra') == 'allow'
    declared: dict[str, object] = {}
    for name, field_info in schema.model_fields.items():
        declared[name] = field_info
        if isinstance(field_info.alias, str):
            declared[field_info.alias] = field_info
        if isinstance(field_info.validation_alias, str):
            declared[field_info.validation_alias] = field_info

    if not allow_extra and data and not any(key in declared for key in data):
        return data

    coerced = {}
    for key, val in data.items():
        if key in declared:
            field_info = declared[key]
            default_is_empty = isinstance(field_info.default, str) and field_info.default == ''
            coerced[key] = _coerce_value(
                val,
                field_info.annotation,
                default_is_empty_str=default_is_empty,
            )
        elif allow_extra:
            coerced[key] = val
    return coerced


def _raw_output_len(output) -> int:
    if isinstance(output, str):
        return len(output)
    if isinstance(output, dict):
        try:
            return len(json.dumps(output, ensure_ascii=False, separators=(',', ':')))
        except (TypeError, ValueError):
            return len(output)
    return 0


def _format_validation_detail(exc: Exception | None) -> str:
    if isinstance(exc, ValidationError):
        items: list[str] = []
        errors = exc.errors(include_url=False, include_input=False)
        for err in errors[:8]:
            loc_parts = []
            for part in err.get('loc', ()):
                if isinstance(part, int):
                    loc_parts.append(str(part))
                elif isinstance(part, str) and _SAFE_LOC_PART.fullmatch(part):
                    loc_parts.append(part)
                else:
                    loc_parts.append('<key>')
            loc = '.'.join(loc_parts) or '<root>'
            err_type = str(err.get('type') or 'invalid')[:40]
            items.append(f'{loc}:{err_type}')
        if len(errors) > 8:
            items.append(f'+{len(errors) - 8}')
        detail = ','.join(items)
        return detail[:240] if detail else 'validation_error'
    if exc is not None:
        return type(exc).__name__
    return 'validation_error'


def _validate_structured_output(output, schema):
    """Validate structured output, returning (parsed, None, None) or (None, stage, detail)."""
    candidate, parse_reason = _parse_json_dict_with_reason(output)
    if candidate is None:
        return None, 'json_parse', parse_reason

    candidates = [candidate]
    last_err: Exception | None = None
    try:
        return schema.model_validate(candidate), None, None
    except (ValidationError, TypeError, ValueError) as exc:
        last_err = exc

    truncated_inner = False
    frontier = [candidate]
    for _ in range(2):
        next_frontier = []
        for current in frontier:
            for key in _WRAPPER_KEYS:
                if key in current:
                    unwrapped, inner_reason = _parse_json_dict_with_reason(current[key])
                    if unwrapped is not None:
                        candidates.append(unwrapped)
                        try:
                            return schema.model_validate(unwrapped), None, None
                        except (ValidationError, TypeError, ValueError) as exc:
                            last_err = exc
                            next_frontier.append(unwrapped)
                    elif inner_reason == 'truncated_json':
                        truncated_inner = True
        if not next_frontier:
            break
        frontier = next_frontier

    coerced_err: Exception | None = None
    for item in reversed(candidates):
        coerced = _coerce_for_schema(item, schema)
        try:
            return schema.model_validate(coerced), None, None
        except (ValidationError, TypeError, ValueError) as exc:
            if coerced_err is None:
                coerced_err = exc

    if truncated_inner and len(candidates) == 1:
        return None, 'json_parse', 'truncated_json'

    return None, 'schema_validate', _format_validation_detail(coerced_err or last_err)


def _validate_output(output, schema, *, capability: str | None = None):
    parsed, stage, detail = _validate_structured_output(output, schema)
    if parsed is not None:
        return parsed
    log.warning(
        'hiagent_invalid_output capability=%s schema=%s stage=%s detail=%s raw_len=%d',
        capability or '-',
        getattr(schema, '__name__', type(schema).__name__),
        stage,
        detail,
        _raw_output_len(output),
    )
    if stage == 'json_parse' and detail == 'truncated_json':
        raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
    raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)


def _extract_cost_token(body: dict) -> int | None:
    value = body.get('costToken')
    if type(value) is int:
        return value
    nodes = body.get('nodes')
    if isinstance(nodes, dict):
        totals = [
            node.get('costToken')
            for node in nodes.values()
            if isinstance(node, dict) and type(node.get('costToken')) is int
        ]
        if totals:
            return sum(totals)
    return None


def _extract_cost_ms(body: dict) -> int | None:
    value = body.get('costMs')
    return value if type(value) is int else None


def _transient_wait_delay(exc: TransportError, transient_backoff: float, rem: float, *, rng=None) -> float:
    retry_after = getattr(exc, 'retry_after', None)
    cap = min(max(0.0, float(transient_backoff)), 4.0)
    uniform = rng.uniform if rng is not None else random.uniform
    wait_s = float(uniform(0.0, cap)) if cap > 0.0 else 0.0
    if retry_after is not None:
        wait_s = min(max(wait_s, float(retry_after)), 4.0)
    return max(0.0, min(wait_s, rem))


class HiAgentWorkflowClient:
    def __init__(self, settings, *, http_client=None, async_http_client=None, observer=None):
        self.settings = settings
        self.http = http_client
        self._async_http = async_http_client
        self._owns_async_http = async_http_client is None
        self._async_http_loop: asyncio.AbstractEventLoop | None = None
        self.observer = observer
        self.lock = Lock()
        self._closed = False
        self._sync_in_flight = 0
        self._async_in_flight: dict[httpx.AsyncClient, int] = {}
        self._sync_unsupported_keys: set[str] = set()
        # Cached (raw_base_url, normalized_base_url) and (ca_file, ssl_verify) avoid per-poll stat/SSL rebuilds.
        self._cached_base: tuple[str, str | None] | None = None
        self._cached_ssl: tuple[str, object] | None = None

    def close(self):
        to_close = None
        with self.lock:
            self._closed = True
            if self._sync_in_flight == 0 and self.http is not None:
                to_close = self.http
                self.http = None
        if to_close is not None:
            to_close.close()

    async def aclose(self):
        sync_to_close = None
        async_to_close = None
        async_loop = None
        with self.lock:
            self._closed = True
            if self._sync_in_flight == 0 and self.http is not None:
                sync_to_close = self.http
                self.http = None
            if self._async_http is not None and self._async_in_flight.get(self._async_http, 0) == 0:
                async_to_close = self._async_http
                async_loop = self._async_http_loop
                self._async_http = None
                self._async_http_loop = None
        if async_to_close is not None and not async_to_close.is_closed:
            if async_loop is None or (not async_loop.is_closed() and async_loop is asyncio.get_running_loop()):
                await async_to_close.aclose()
        if sync_to_close is not None:
            sync_to_close.close()

    def _resolved_base(self) -> str | None:
        raw = getattr(self.settings, 'hiagent_base_url', '')
        cached = self._cached_base
        if cached is not None and cached[0] == raw:
            return cached[1]
        normalized = _base(raw)
        self._cached_base = (raw, normalized)
        return normalized

    def _cached_ssl_verify(self):
        ca = getattr(self.settings, 'hiagent_ca_file', '') or ''
        cached = self._cached_ssl
        if cached is not None and cached[0] == ca:
            return cached[1]
        if not ca:
            verify: object = True
        else:
            if not os.path.isfile(ca):
                log.warning('hiagent_not_configured field=hiagent_ca_file')
                raise ExecutionError('MODEL_NOT_CONFIGURED')
            try:
                verify = ssl.create_default_context(cafile=ca)
            except OSError:
                log.warning('hiagent_not_configured field=hiagent_ca_file')
                raise ExecutionError('MODEL_NOT_CONFIGURED') from None
        self._cached_ssl = (ca, verify)
        return verify

    def _validate_request_config(self, route) -> str:
        base = self._resolved_base()
        self._cached_ssl_verify()
        field = _unconfigured(self.settings, route, cached_base=base, ca_checked=True)
        if field or base is None:
            log.warning('hiagent_not_configured field=%s', field or 'hiagent_base_url')
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        return base

    @contextmanager
    def _acquire_http(self, budget: _Budget | None = None):
        budget = budget or _Budget(self.settings.model_timeout_seconds)
        verify = self._cached_ssl_verify() if self.http is None else None
        with _take(self.lock, budget):
            if self._closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if self.http is None:
                self.http = httpx.Client(
                    verify=verify if verify is not None else self._cached_ssl_verify(),
                    limits=_DEFAULT_HTTP_LIMITS,
                    trust_env=False,
                    follow_redirects=False,
                )
            client = self.http
            self._sync_in_flight += 1
        try:
            yield client
        finally:
            to_close = None
            with self.lock:
                self._sync_in_flight -= 1
                if self._closed and self._sync_in_flight == 0 and self.http is not None:
                    to_close = self.http
                    self.http = None
            if to_close is not None:
                to_close.close()

    @asynccontextmanager
    async def _acquire_async_http(self, budget: _Budget | None = None):
        if budget is not None:
            budget.remaining()
        loop = asyncio.get_running_loop()
        verify = self._cached_ssl_verify() if self._async_http is None else None
        stale_to_close = None
        stale_loop = None
        with self.lock:
            if self._closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if self._async_http is not None and self._owns_async_http:
                if self._async_http.is_closed or self._async_http_loop is not loop:
                    if self._async_in_flight.get(self._async_http, 0) == 0 and not self._async_http.is_closed:
                        stale_to_close = self._async_http
                        stale_loop = self._async_http_loop
                    self._async_http = None
                    self._async_http_loop = None
            if self._async_http is None:
                self._async_http = httpx.AsyncClient(
                    verify=verify if verify is not None else self._cached_ssl_verify(),
                    limits=_DEFAULT_HTTP_LIMITS,
                    trust_env=False,
                    follow_redirects=False,
                )
                self._async_http_loop = loop
            client = self._async_http
            self._async_in_flight[client] = self._async_in_flight.get(client, 0) + 1
        if stale_to_close is not None and not stale_to_close.is_closed:
            try:
                if stale_loop is not None and not stale_loop.is_closed() and stale_loop is not loop:
                    if stale_loop.is_running():
                        asyncio.run_coroutine_threadsafe(stale_to_close.aclose(), stale_loop)
                else:
                    await stale_to_close.aclose()
            except Exception:
                pass
        try:
            yield client
        finally:
            to_close = None
            with self.lock:
                remaining = self._async_in_flight.get(client, 1) - 1
                if remaining <= 0:
                    self._async_in_flight.pop(client, None)
                else:
                    self._async_in_flight[client] = remaining
                if self._async_http is client:
                    if self._closed and remaining <= 0:
                        to_close = self._async_http
                        self._async_http = None
                        self._async_http_loop = None
                elif self._owns_async_http and remaining <= 0:
                    to_close = client
            if to_close is not None and not to_close.is_closed:
                try:
                    await to_close.aclose()
                except Exception:
                    pass

    def _send(self, path: str, budget: _Budget, body: dict, *, route, is_sync_workflow: bool = False) -> httpx.Response:
        budget.remaining()
        base = self._validate_request_config(route)
        headers = {'Apikey': route.api_key}
        url = base + path
        try:
            with self._acquire_http(budget) as http:
                return http.request(
                    'POST',
                    url,
                    json=body,
                    headers=headers,
                    timeout=_timeout_for(budget.remaining()),
                    follow_redirects=False,
                )
        except httpx.ConnectTimeout:
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TimeoutException:
            if is_sync_workflow:
                raise ExecutionError('MODEL_TIMEOUT', retryable=False) from None
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

    async def _asend(self, path: str, budget: _Budget, body: dict, *, route, is_sync_workflow: bool = False) -> httpx.Response:
        budget.remaining()
        base = self._validate_request_config(route)
        headers = {'Apikey': route.api_key}
        url = base + path
        try:
            async with self._acquire_async_http(budget) as http:
                return await http.request(
                    'POST',
                    url,
                    json=body,
                    headers=headers,
                    timeout=_timeout_for(budget.remaining()),
                    follow_redirects=False,
                )
        except httpx.ConnectTimeout:
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TimeoutException:
            if is_sync_workflow:
                raise ExecutionError('MODEL_TIMEOUT', retryable=False) from None
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

    def _stop_run(self, run_id: str, route) -> None:
        if not run_id:
            return
        base = self._resolved_base()
        if not base or not route.api_key:
            return
        body = {'RunId': run_id, 'UserID': self.settings.hiagent_user_id}
        headers = {'Apikey': route.api_key}
        try:
            with self._acquire_http(_Budget(5.0)) as http:
                http.request(
                    'POST',
                    base + '/stop_run_app_workflow',
                    json=body,
                    headers=headers,
                    timeout=_timeout_for(5.0),
                    follow_redirects=False,
                )
        except Exception:
            log.warning('hiagent_stop_failed run=%s', run_id if _SAFE_ID.match(run_id) else '-')

    async def _astop_run(self, run_id: str, route) -> None:
        if not run_id:
            return
        base = self._resolved_base()
        if not base or not route.api_key:
            return
        body = {'RunId': run_id, 'UserID': self.settings.hiagent_user_id}
        headers = {'Apikey': route.api_key}
        try:
            async with self._acquire_async_http(_Budget(5.0)) as http:
                await http.request(
                    'POST',
                    base + '/stop_run_app_workflow',
                    json=body,
                    headers=headers,
                    timeout=_timeout_for(5.0),
                    follow_redirects=False,
                )
        except Exception:
            log.warning('hiagent_stop_failed run=%s', run_id if _SAFE_ID.match(run_id) else '-')

    def _sync_key(self, route) -> str:
        return hashlib.sha256(route.api_key.encode('utf-8')).hexdigest()[:16]

    def _should_prefer_sync(self, route) -> bool:
        if route.transport_mode == 'sync':
            return False
        cap = route.capability
        if not cap:
            return False
        preferred = getattr(self.settings, 'hiagent_prefer_sync_capabilities', ())
        if cap not in preferred:
            return False
        with self.lock:
            return self._sync_key(route) not in self._sync_unsupported_keys

    @staticmethod
    def _is_sync_unsupported_response(response: httpx.Response) -> bool:
        if response.status_code in (404, 405, 501):
            return True
        body = _loads(response.content)
        if not isinstance(body, dict):
            return False
        if _detect_error_code(body) == 'LLMNotSupportedError':
            return True
        if response.status_code in (400, 422):
            msg = ' '.join(str(body.get(k) or '') for k in ('message', 'msg', 'error')).lower()
            if any(
                token in msg
                for token in ('sync_run_app_workflow', 'not supported', 'not found', 'method not allowed')
            ):
                return True
        return False

    def _mark_sync_unsupported(self, route, status_code: int) -> None:
        key = self._sync_key(route)
        with self.lock:
            first = key not in self._sync_unsupported_keys
            self._sync_unsupported_keys.add(key)
        if first:
            log.warning(
                'hiagent_sync_unsupported_fallback capability=%s http=%s',
                route.capability or '-',
                status_code,
            )

    def _poll_schedule(self) -> tuple[float, float, float]:
        fields_set = getattr(self.settings, 'model_fields_set', set())
        base_poll = float(getattr(self.settings, 'hiagent_poll_interval_seconds', 0.5))
        initial = float(getattr(self.settings, 'hiagent_poll_initial_interval_seconds', 0.4))
        if 'hiagent_poll_initial_interval_seconds' not in fields_set:
            initial = min(initial, base_poll)
        cap = float(getattr(self.settings, 'hiagent_poll_max_interval_seconds', 1.5))
        max_interval = max(initial, cap) if initial > 0 else cap
        step_start = initial if initial > 0 else min(base_poll, max_interval)
        return initial, step_start, max_interval

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        status = response.status_code
        body = _loads(response.content)
        error_code = _detect_error_code(body) if isinstance(body, dict) else None
        if status in (408, 425, 429) or status >= 500:
            retry_after = parse_retry_after(response, max_seconds=30.0)
            if error_code == 'LLMTimeoutError':
                raise TransportError('MODEL_TIMEOUT')
            raise TransportError('MODEL_UNAVAILABLE', status=status, retry_after=retry_after)
        if not 200 <= status < 300:
            if error_code:
                _raise_for_hiagent_error(error_code, http_status=status)
            if status in (415, 422):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED', retryable=False)
            raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
        if not isinstance(body, dict):
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED', retryable=False)
        return body

    def _emit_telemetry(self, event: dict) -> None:
        observer = self.observer
        if observer is None:
            return
        if callable(observer):
            observer(event)
        elif hasattr(observer, 'record'):
            observer.record(event)

    def _effective_timeout(self, timeout: float | None, route) -> float:
        if timeout is None:
            return route.timeout_seconds if route.timeout_seconds is not None else float(self.settings.model_timeout_seconds)
        if route.timeout_seconds is not None:
            return min(timeout, route.timeout_seconds)
        return timeout

    def run(
        self,
        system_prompt: str,
        user_content: str,
        *,
        timeout: float | None = None,
        output_tokens: int,
        capability: str | None = None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
    ) -> HiAgentWorkflowCompletion:
        route = _route_for(self.settings, capability)
        budget = _Budget(self._effective_timeout(timeout, route))
        return self._run(
            system_prompt,
            user_content,
            budget,
            output_tokens,
            route=route,
            cancel_event=cancel_event,
            allow_sync_fallback=allow_sync_fallback,
        )

    async def arun(
        self,
        system_prompt: str,
        user_content: str,
        *,
        timeout: float | None = None,
        output_tokens: int,
        capability: str | None = None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
    ) -> HiAgentWorkflowCompletion:
        route = _route_for(self.settings, capability)
        budget = _Budget(self._effective_timeout(timeout, route))
        return await self._arun(
            system_prompt,
            user_content,
            budget,
            output_tokens,
            route=route,
            cancel_event=cancel_event,
            allow_sync_fallback=allow_sync_fallback,
        )

    def _build_payload(self, system_prompt: str, user_content: str, route) -> dict:
        thinking = route.thinking if route.thinking in ('enabled', 'disabled') else 'disabled'
        input_data = json.dumps(
            {
                'system_prompt': system_prompt,
                'user_content': user_content,
                'capability': route.capability or '',
                'thinking': thinking,
            },
            ensure_ascii=False,
            separators=(',', ':'),
        )
        return {
            'UserID': self.settings.hiagent_user_id,
            'NoDebug': bool(self.settings.hiagent_no_debug),
            'InputData': input_data,
        }

    def _log_run(
        self,
        *,
        route,
        effective_mode: str,
        code: str,
        http_status,
        run_id: str,
        state: str,
        cost_token: int | None,
        cost_ms: int | None,
        started: float,
        sizes: tuple[int, int],
        output_tokens: int,
    ) -> None:
        elapsed_ms = round((perf_counter() - started) * 1000, 1)
        safe_run = run_id if _SAFE_ID.match(run_id) else '-'
        self._emit_telemetry(
            {
                'backend': 'hiagent_workflow',
                'task_id': model_task.get(),
                'capability': route.capability,
                'mode': effective_mode,
                'run_id': safe_run if safe_run != '-' else '',
                'status': state if state in _ALL_STATUSES else None,
                'cost_token': cost_token,
                'cost_ms': cost_ms,
                'elapsed_ms': elapsed_ms,
                'outcome': code,
            }
        )
        log.info(
            'hiagent_run task_id=%s capability=%s mode=%s code=%s http=%s run=%s status=%s '
            'cost_token=%s cost_ms=%s elapsed_ms=%.1f input_bytes=%d+%d output_cap=%s',
            model_task.get(),
            route.capability or '-',
            effective_mode,
            code,
            http_status,
            safe_run,
            state if state in _ALL_STATUSES else '-',
            cost_token if cost_token is not None else '-',
            cost_ms if cost_ms is not None else '-',
            elapsed_ms,
            *sizes,
            output_tokens,
        )

    def _handle_terminal(self, body: dict, run_id: str, budget: _Budget) -> HiAgentWorkflowCompletion:
        status = body.get('status')
        if status == 'success':
            output = body.get('output')
            if not isinstance(output, (str, dict)):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            budget.remaining()
            return HiAgentWorkflowCompletion(
                output=output,
                status='success',
                run_id=run_id,
                cost_token=_extract_cost_token(body),
                cost_ms=_extract_cost_ms(body),
            )
        if status == 'timeout':
            raise TransportError('MODEL_TIMEOUT')
        if status in ('failed', 'stopped', 'interrupted'):
            error_code = _detect_error_code(body)
            if error_code:
                _raise_for_hiagent_error(error_code)
            raise TransportError('MODEL_UNAVAILABLE')
        raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')

    def _consume_sync_response(
        self,
        response: httpx.Response,
        *,
        route,
        prefer_sync: bool,
        meta: dict,
        budget: _Budget | None = None,
        allow_504_fallback: bool = True,
    ) -> dict | None:
        """Process /sync_run_app_workflow response; return parsed body or None to fall back to async."""
        if prefer_sync and response.status_code == 504:
            if not allow_504_fallback or meta.get('sync_504_fallback'):
                raise TransportError('MODEL_TIMEOUT', status=504)
            if budget is not None:
                rem = budget.deadline - monotonic()
                if rem < 5.0:
                    raise TransportError('MODEL_TIMEOUT')
            meta['sync_504_fallback'] = True
            tracker = _REQUEST_TRACKER.get()
            if tracker is not None:
                tracker['sync_504_fallback_used'] = True
            log.warning('hiagent_sync_504_fallback capability=%s', route.capability or '-')
            return None
        if prefer_sync and self._is_sync_unsupported_response(response):
            self._mark_sync_unsupported(route, response.status_code)
            return None
        meta['effective_mode'] = 'sync'
        meta['is_async'] = False
        meta['http_status'] = response.status_code
        body = self._json(response)
        meta['run_id'] = body.get('runId') if isinstance(body.get('runId'), str) else ''
        meta['state'] = body.get('status') if isinstance(body.get('status'), str) else '-'
        meta['cost_token'] = _extract_cost_token(body)
        meta['cost_ms'] = _extract_cost_ms(body)
        if meta['state'] in _REMOTE_TERMINAL_FAILURE_STATUSES:
            meta['terminal_reached'] = True
        return body

    def _extract_submitted_run_id(self, response: httpx.Response, meta: dict) -> str:
        meta['http_status'] = response.status_code
        submit_body = self._json(response)
        submitted_id = submit_body.get('runId')
        if not isinstance(submitted_id, str) or not submitted_id:
            error_code = _detect_error_code(submit_body)
            if error_code:
                _raise_for_hiagent_error(error_code, http_status=response.status_code)
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        meta['run_id'] = submitted_id
        return submitted_id

    def _inspect_poll_body(self, body: dict, *, run_id: str, budget: _Budget, meta: dict) -> HiAgentWorkflowCompletion | None:
        state = body.get('status') if isinstance(body.get('status'), str) else '-'
        meta['state'] = state
        meta['cost_token'] = _extract_cost_token(body)
        meta['cost_ms'] = _extract_cost_ms(body)
        if state in _TERMINAL_STATUSES:
            if state in _REMOTE_TERMINAL_FAILURE_STATUSES:
                meta['terminal_reached'] = True
            return self._handle_terminal(body, run_id, budget)
        if state not in _PENDING_STATUSES:
            error_code = _detect_error_code(body)
            if error_code:
                _raise_for_hiagent_error(error_code, http_status=meta['http_status'])
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        return None

    def _run(
        self,
        system_prompt: str,
        user_content: str,
        budget: _Budget,
        output_tokens: int,
        *,
        route=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
        skip_prefer_sync: bool = False,
    ) -> HiAgentWorkflowCompletion:
        route = route or _route_for(self.settings)
        sizes = len(system_prompt.encode('utf-8')), len(user_content.encode('utf-8'))
        started = perf_counter()
        payload = self._build_payload(system_prompt, user_content, route)
        tracker = _REQUEST_TRACKER.get()
        tracker_fallback_used = bool(tracker is not None and tracker.get('sync_504_fallback_used'))
        prefer_sync = (not skip_prefer_sync) and (not tracker_fallback_used) and self._should_prefer_sync(route)
        allow_504_fallback = bool(allow_sync_fallback) and not tracker_fallback_used
        meta = {
            'code': 'error',
            'http_status': '-',
            'state': '-',
            'run_id': '',
            'cost_token': None,
            'cost_ms': None,
            'effective_mode': route.transport_mode,
            'is_async': route.transport_mode != 'sync',
            'terminal_reached': False,
            'submissions': 0,
            'sync_504_fallback': False,
        }
        stopped = False

        def record_submission() -> None:
            meta['submissions'] += 1
            if tracker is not None:
                tracker['submissions'] += 1

        def stop_once() -> None:
            nonlocal stopped
            rid = meta['run_id']
            if rid and not stopped and not meta['terminal_reached']:
                stopped = True
                try:
                    self._stop_run(rid, route)
                except Exception:
                    log.warning('hiagent_stop_failed run=%s', rid if _SAFE_ID.match(rid) else '-')

        try:
            if _is_cancelled(cancel_event):
                raise CallCancelled

            completion: HiAgentWorkflowCompletion | None = None
            if route.transport_mode == 'sync' or prefer_sync:
                record_submission()
                response = self._send(
                    '/sync_run_app_workflow', budget, payload, route=route, is_sync_workflow=True,
                )
                body = self._consume_sync_response(
                    response,
                    route=route,
                    prefer_sync=prefer_sync,
                    meta=meta,
                    budget=budget,
                    allow_504_fallback=allow_504_fallback,
                )
                if body is not None:
                    if _is_cancelled(cancel_event):
                        stop_once()
                        raise CallCancelled
                    completion = self._handle_terminal(body, meta['run_id'], budget)

            if completion is None:
                meta['effective_mode'] = 'async'
                meta['is_async'] = True
                record_submission()
                response = self._send('/run_app_workflow', budget, payload, route=route)
                run_id = self._extract_submitted_run_id(response, meta)
                initial_wait, poll_interval, max_poll = self._poll_schedule()
                transient_backoff = 0.5
                poll_404_retries = 0
                poll_body = {'RunID': run_id, 'UserID': self.settings.hiagent_user_id}

                if initial_wait > 0:
                    if _sync_wait_cancel(min(initial_wait, budget.remaining()), cancel_event):
                        stop_once()
                        raise CallCancelled
                    poll_interval = min(poll_interval * 1.5, max_poll)

                while True:
                    if _is_cancelled(cancel_event):
                        stop_once()
                        raise CallCancelled
                    try:
                        poll_response = self._send('/query_run_app_process', budget, poll_body, route=route)
                        meta['http_status'] = poll_response.status_code
                        if poll_response.status_code == 404:
                            if poll_404_retries < 1:
                                poll_404_retries += 1
                                rem = budget.deadline - monotonic()
                                if rem <= 0:
                                    meta['terminal_reached'] = True
                                    raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
                                log.warning(
                                    'hiagent_poll_404_retry capability=%s run=%s attempt=%d',
                                    route.capability or '-',
                                    run_id if _SAFE_ID.match(run_id) else '-',
                                    poll_404_retries,
                                )
                                if _sync_wait_cancel(
                                    _transient_wait_delay(
                                        TransportError('MODEL_UNAVAILABLE', status=404), transient_backoff, rem,
                                    ),
                                    cancel_event,
                                ):
                                    stop_once()
                                    raise CallCancelled
                                if budget.deadline - monotonic() <= 0:
                                    meta['terminal_reached'] = True
                                    raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
                                transient_backoff = min(transient_backoff * 2.0, 4.0)
                                continue
                            meta['terminal_reached'] = True
                        body = self._json(poll_response)
                    except TransportError as exc:
                        rem = budget.deadline - monotonic()
                        if rem <= 0:
                            raise exc from None
                        if _sync_wait_cancel(_transient_wait_delay(exc, transient_backoff, rem), cancel_event):
                            stop_once()
                            raise CallCancelled
                        if budget.deadline - monotonic() <= 0:
                            raise exc from None
                        transient_backoff = min(transient_backoff * 2.0, 4.0)
                        continue
                    transient_backoff = 0.5
                    completion = self._inspect_poll_body(body, run_id=run_id, budget=budget, meta=meta)
                    if completion is not None:
                        break
                    if _is_cancelled(cancel_event):
                        stop_once()
                        raise CallCancelled
                    if _sync_wait_cancel(min(poll_interval, budget.remaining()), cancel_event):
                        stop_once()
                        raise CallCancelled
                    poll_interval = min(poll_interval * 1.5, max_poll)

            meta['code'] = 'ok'
            return completion
        except CallCancelled:
            meta['code'] = 'CANCELLED'
            stop_once()
            raise
        except ExecutionError as exc:
            meta['code'] = exc.code
            exc.hiagent_submissions = meta['submissions']  # type: ignore[attr-defined]
            exc.hiagent_sync_504_fallback = meta['sync_504_fallback']  # type: ignore[attr-defined]
            if meta['is_async']:
                stop_once()
            raise
        except BaseException:
            if meta['is_async']:
                stop_once()
            raise
        finally:
            self._log_run(
                route=route,
                effective_mode=meta['effective_mode'],
                code=meta['code'],
                http_status=meta['http_status'],
                run_id=meta['run_id'],
                state=meta['state'],
                cost_token=meta['cost_token'],
                cost_ms=meta['cost_ms'],
                started=started,
                sizes=sizes,
                output_tokens=output_tokens,
            )

    async def _arun(
        self,
        system_prompt: str,
        user_content: str,
        budget: _Budget,
        output_tokens: int,
        *,
        route=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
        skip_prefer_sync: bool = False,
    ) -> HiAgentWorkflowCompletion:
        route = route or _route_for(self.settings)
        sizes = len(system_prompt.encode('utf-8')), len(user_content.encode('utf-8'))
        started = perf_counter()
        payload = self._build_payload(system_prompt, user_content, route)
        tracker = _REQUEST_TRACKER.get()
        tracker_fallback_used = bool(tracker is not None and tracker.get('sync_504_fallback_used'))
        prefer_sync = (not skip_prefer_sync) and (not tracker_fallback_used) and self._should_prefer_sync(route)
        allow_504_fallback = bool(allow_sync_fallback) and not tracker_fallback_used
        meta = {
            'code': 'error',
            'http_status': '-',
            'state': '-',
            'run_id': '',
            'cost_token': None,
            'cost_ms': None,
            'effective_mode': route.transport_mode,
            'is_async': route.transport_mode != 'sync',
            'terminal_reached': False,
            'submissions': 0,
            'sync_504_fallback': False,
        }
        stopped = False

        def record_submission() -> None:
            meta['submissions'] += 1
            if tracker is not None:
                tracker['submissions'] += 1

        async def astop_once() -> None:
            nonlocal stopped
            rid = meta['run_id']
            if rid and not stopped and not meta['terminal_reached']:
                stopped = True
                try:
                    await self._astop_run(rid, route)
                except Exception:
                    log.warning('hiagent_stop_failed run=%s', rid if _SAFE_ID.match(rid) else '-')

        try:
            if _is_cancelled(cancel_event):
                raise CallCancelled

            completion: HiAgentWorkflowCompletion | None = None
            if route.transport_mode == 'sync' or prefer_sync:
                record_submission()
                response = await self._asend(
                    '/sync_run_app_workflow', budget, payload, route=route, is_sync_workflow=True,
                )
                body = self._consume_sync_response(
                    response,
                    route=route,
                    prefer_sync=prefer_sync,
                    meta=meta,
                    budget=budget,
                    allow_504_fallback=allow_504_fallback,
                )
                if body is not None:
                    if _is_cancelled(cancel_event):
                        await astop_once()
                        raise CallCancelled
                    completion = self._handle_terminal(body, meta['run_id'], budget)

            if completion is None:
                meta['effective_mode'] = 'async'
                meta['is_async'] = True
                record_submission()
                response = await self._asend('/run_app_workflow', budget, payload, route=route)
                run_id = self._extract_submitted_run_id(response, meta)
                initial_wait, poll_interval, max_poll = self._poll_schedule()
                transient_backoff = 0.5
                poll_404_retries = 0
                poll_body = {'RunID': run_id, 'UserID': self.settings.hiagent_user_id}

                if initial_wait > 0:
                    if await asleep_with_cancel(min(initial_wait, budget.remaining()), cancel_event):
                        await astop_once()
                        raise CallCancelled
                    poll_interval = min(poll_interval * 1.5, max_poll)

                while True:
                    if _is_cancelled(cancel_event):
                        await astop_once()
                        raise CallCancelled
                    try:
                        poll_response = await self._asend('/query_run_app_process', budget, poll_body, route=route)
                        meta['http_status'] = poll_response.status_code
                        if poll_response.status_code == 404:
                            if poll_404_retries < 1:
                                poll_404_retries += 1
                                rem = budget.deadline - monotonic()
                                if rem <= 0:
                                    meta['terminal_reached'] = True
                                    raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
                                log.warning(
                                    'hiagent_poll_404_retry capability=%s run=%s attempt=%d',
                                    route.capability or '-',
                                    run_id if _SAFE_ID.match(run_id) else '-',
                                    poll_404_retries,
                                )
                                if await asleep_with_cancel(
                                    _transient_wait_delay(
                                        TransportError('MODEL_UNAVAILABLE', status=404), transient_backoff, rem,
                                    ),
                                    cancel_event,
                                ):
                                    await astop_once()
                                    raise CallCancelled
                                if budget.deadline - monotonic() <= 0:
                                    meta['terminal_reached'] = True
                                    raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)
                                transient_backoff = min(transient_backoff * 2.0, 4.0)
                                continue
                            meta['terminal_reached'] = True
                        body = self._json(poll_response)
                    except TransportError as exc:
                        rem = budget.deadline - monotonic()
                        if rem <= 0:
                            raise exc from None
                        if await asleep_with_cancel(_transient_wait_delay(exc, transient_backoff, rem), cancel_event):
                            await astop_once()
                            raise CallCancelled
                        if budget.deadline - monotonic() <= 0:
                            raise exc from None
                        transient_backoff = min(transient_backoff * 2.0, 4.0)
                        continue
                    transient_backoff = 0.5
                    completion = self._inspect_poll_body(body, run_id=run_id, budget=budget, meta=meta)
                    if completion is not None:
                        break
                    if _is_cancelled(cancel_event):
                        await astop_once()
                        raise CallCancelled
                    if await asleep_with_cancel(min(poll_interval, budget.remaining()), cancel_event):
                        await astop_once()
                        raise CallCancelled
                    poll_interval = min(poll_interval * 1.5, max_poll)

            meta['code'] = 'ok'
            return completion
        except asyncio.CancelledError:
            meta['code'] = 'CANCELLED'
            if meta['is_async']:
                try:
                    await asyncio.shield(astop_once())
                except BaseException:
                    pass
            raise
        except CallCancelled:
            meta['code'] = 'CANCELLED'
            await astop_once()
            raise
        except ExecutionError as exc:
            meta['code'] = exc.code
            exc.hiagent_submissions = meta['submissions']  # type: ignore[attr-defined]
            exc.hiagent_sync_504_fallback = meta['sync_504_fallback']  # type: ignore[attr-defined]
            if meta['is_async']:
                await astop_once()
            raise
        except BaseException:
            if meta['is_async']:
                await astop_once()
            raise
        finally:
            self._log_run(
                route=route,
                effective_mode=meta['effective_mode'],
                code=meta['code'],
                http_status=meta['http_status'],
                run_id=meta['run_id'],
                state=meta['state'],
                cost_token=meta['cost_token'],
                cost_ms=meta['cost_ms'],
                started=started,
                sizes=sizes,
                output_tokens=output_tokens,
            )


class HiAgentStructuredModel:
    def __init__(self, settings, *, http_client=None, async_http_client=None, observer=None):
        self.settings = settings
        self.observer = observer
        self.client = HiAgentWorkflowClient(
            settings,
            http_client=http_client,
            async_http_client=async_http_client,
            observer=observer,
        )
        self.method = None
        self.probed_routes: set[tuple[str, str]] = set()
        self.lock = Lock()
        self._probing: dict[tuple[str, str], Event] = {}
        self._aprobing: dict[tuple[int, tuple[str, str]], asyncio.Event] = {}
        self._fallback_exhausted_keys: OrderedDict[str, None] = OrderedDict()

    def close(self):
        self.client.close()

    async def aclose(self):
        await self.client.aclose()

    def fits(self, prompt, payload, schema) -> bool:
        return fit_input(prompt, payload, schema) <= self.settings.v07_model_context_tokens

    def _route_key(self, route) -> tuple[str, str]:
        digest = hashlib.sha256(route.api_key.encode('utf-8')).hexdigest()[:16]
        return (route.transport_mode, digest)

    def _is_probed(self, route) -> bool:
        route_key = self._route_key(route)
        if route_key in self.probed_routes:
            return True
        default_route = _route_for(self.settings)
        return self.method is not None and route_key == self._route_key(default_route)

    def _invoke(
        self,
        prompt,
        payload,
        schema,
        budget: _Budget,
        output_tokens: int,
        *,
        route=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
        skip_prefer_sync: bool = False,
    ):
        (_, system), (_, human) = StructuredModel.messages(prompt, payload, schema, 'json_mode')
        completion = self.client._run(
            system,
            human,
            budget,
            output_tokens,
            route=route,
            cancel_event=cancel_event,
            allow_sync_fallback=allow_sync_fallback,
            skip_prefer_sync=skip_prefer_sync,
        )
        result = _validate_output(completion.output, schema, capability=route.capability if route else None)
        budget.remaining()
        return result

    async def _ainvoke(
        self,
        prompt,
        payload,
        schema,
        budget: _Budget,
        output_tokens: int,
        *,
        route=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
        skip_prefer_sync: bool = False,
    ):
        (_, system), (_, human) = StructuredModel.messages(prompt, payload, schema, 'json_mode')
        completion = await self.client._arun(
            system,
            human,
            budget,
            output_tokens,
            route=route,
            cancel_event=cancel_event,
            allow_sync_fallback=allow_sync_fallback,
            skip_prefer_sync=skip_prefer_sync,
        )
        result = _validate_output(completion.output, schema, capability=route.capability if route else None)
        budget.remaining()
        return result

    def _probe_retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            max_retries=min(3, max(0, int(getattr(self.settings, 'v07_model_retries', 3)))),
            base_delay=0.3,
            max_delay=4.0,
            min_remaining_seconds=0.5,
        )

    def probe(self, timeout: float, *, capability: str | None = None, cancel_event=None):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        return run_with_retry(
            lambda: self._probe(budget, route=route, cancel_event=cancel_event),
            policy=self._probe_retry_policy(),
            is_retryable=lambda exc: is_retryable_model_error(exc, include_invalid_output=True),
            remaining_fn=lambda: max(0.0, budget.deadline - monotonic()),
            cancel_event=cancel_event,
            on_retry=lambda attempt, delay, exc: log.warning(
                'hiagent_probe_retry capability=%s attempt=%d delay=%.2f code=%s',
                route.capability or '-',
                attempt,
                delay,
                getattr(exc, 'code', type(exc).__name__),
            ),
        )

    async def aprobe(self, timeout: float, *, capability: str | None = None, cancel_event=None):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        return await arun_with_retry(
            lambda: self._aprobe(budget, route=route, cancel_event=cancel_event),
            policy=self._probe_retry_policy(),
            is_retryable=lambda exc: is_retryable_model_error(exc, include_invalid_output=True),
            remaining_fn=lambda: max(0.0, budget.deadline - monotonic()),
            cancel_event=cancel_event,
            on_retry=lambda attempt, delay, exc: log.warning(
                'hiagent_probe_retry capability=%s attempt=%d delay=%.2f code=%s',
                route.capability or '-',
                attempt,
                delay,
                getattr(exc, 'code', type(exc).__name__),
            ),
        )

    def _probe(self, budget: _Budget, *, route=None, cancel_event=None):
        route = route or _route_for(self.settings)
        route_key = self._route_key(route)
        while True:
            budget.remaining()
            if _is_cancelled(cancel_event):
                raise CallCancelled
            if self._is_probed(route):
                return PROBE_METHOD
            waiter: Event | None = None
            leader_event: Event | None = None
            with _take(self.lock, budget):
                if self._is_probed(route):
                    return PROBE_METHOD
                waiter = self._probing.get(route_key)
                if waiter is None:
                    leader_event = Event()
                    self._probing[route_key] = leader_event
            if waiter is not None:
                while not waiter.is_set():
                    if _is_cancelled(cancel_event):
                        raise CallCancelled
                    rem = budget.remaining()
                    waiter.wait(min(0.05, rem))
                continue
            assert leader_event is not None
            try:
                self._invoke(
                    '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                    {'sample': '合成'},
                    ProbeResult,
                    budget,
                    512,
                    route=route,
                    cancel_event=cancel_event,
                )
                with self.lock:
                    self.probed_routes.add(route_key)
                    self.method = PROBE_METHOD
                return PROBE_METHOD
            finally:
                with self.lock:
                    self._probing.pop(route_key, None)
                leader_event.set()

    async def _aprobe(self, budget: _Budget, *, route=None, cancel_event=None):
        route = route or _route_for(self.settings)
        route_key = self._route_key(route)
        loop_key = (id(asyncio.get_running_loop()), route_key)
        while True:
            budget.remaining()
            if _is_cancelled(cancel_event):
                raise CallCancelled
            if self._is_probed(route):
                return PROBE_METHOD
            waiter: asyncio.Event | None = None
            leader_event: asyncio.Event | None = None
            with self.lock:
                if self._is_probed(route):
                    return PROBE_METHOD
                waiter = self._aprobing.get(loop_key)
                if waiter is None:
                    leader_event = asyncio.Event()
                    self._aprobing[loop_key] = leader_event
            if waiter is not None:
                while not waiter.is_set():
                    if _is_cancelled(cancel_event):
                        raise CallCancelled
                    rem = budget.remaining()
                    try:
                        await asyncio.wait_for(waiter.wait(), timeout=min(0.05, rem))
                    except TimeoutError:
                        pass
                continue
            assert leader_event is not None
            try:
                await self._ainvoke(
                    '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                    {'sample': '合成'},
                    ProbeResult,
                    budget,
                    512,
                    route=route,
                    cancel_event=cancel_event,
                )
                with self.lock:
                    self.probed_routes.add(route_key)
                    self.method = PROBE_METHOD
                return PROBE_METHOD
            finally:
                with self.lock:
                    self._aprobing.pop(loop_key, None)
                leader_event.set()

    def _key_exhausted_fallback(self, key: str | None) -> bool:
        if not key:
            return False
        with self.lock:
            return key in self._fallback_exhausted_keys

    def _mark_key_fallback_exhausted(self, key: str | None) -> None:
        if not key:
            return
        with self.lock:
            self._fallback_exhausted_keys[key] = None
            self._fallback_exhausted_keys.move_to_end(key)
            while len(self._fallback_exhausted_keys) > _FALLBACK_KEY_CACHE_LIMIT:
                self._fallback_exhausted_keys.popitem(last=False)

    def _clear_key_fallback_exhausted(self, key: str | None) -> None:
        if not key:
            return
        with self.lock:
            self._fallback_exhausted_keys.pop(key, None)

    def __call__(
        self,
        key,
        prompt,
        payload,
        schema,
        *,
        timeout,
        output_tokens,
        capability=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
    ):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        key_str = str(key) if key is not None else ''
        used_before = self._key_exhausted_fallback(key_str)
        try:
            result = self._invoke(
                prompt,
                payload,
                schema,
                budget,
                output_tokens,
                route=route,
                cancel_event=cancel_event,
                allow_sync_fallback=allow_sync_fallback and not used_before,
                skip_prefer_sync=used_before,
            )
        except ExecutionError as exc:
            if getattr(exc, 'hiagent_sync_504_fallback', False):
                self._mark_key_fallback_exhausted(key_str)
            raise
        if used_before:
            self._clear_key_fallback_exhausted(key_str)
        return result

    async def ainvoke(
        self,
        key,
        prompt,
        payload,
        schema,
        *,
        timeout,
        output_tokens,
        capability=None,
        cancel_event=None,
        allow_sync_fallback: bool = True,
    ):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        key_str = str(key) if key is not None else ''
        used_before = self._key_exhausted_fallback(key_str)
        try:
            result = await self._ainvoke(
                prompt,
                payload,
                schema,
                budget,
                output_tokens,
                route=route,
                cancel_event=cancel_event,
                allow_sync_fallback=allow_sync_fallback and not used_before,
                skip_prefer_sync=used_before,
            )
        except ExecutionError as exc:
            if getattr(exc, 'hiagent_sync_504_fallback', False):
                self._mark_key_fallback_exhausted(key_str)
            raise
        if used_before:
            self._clear_key_fallback_exhausted(key_str)
        return result


def binding(settings) -> dict:
    result: dict = {
        'backend': 'hiagent_workflow',
        'base': _base(settings.hiagent_base_url),
        'user_id': settings.hiagent_user_id,
        'transport_mode': settings.hiagent_transport_mode,
        'no_debug': bool(settings.hiagent_no_debug),
    }
    routes = {}
    for capability, prefix in (
        ('sop_review', 'hiagent_sop_review'),
        ('sop_final_review', 'hiagent_sop_final_review'),
        ('minutes_route', 'hiagent_minutes_route'),
        ('minutes_compose', 'hiagent_minutes_compose'),
        ('qa', 'hiagent_qa'),
        ('risk_interpretation', 'hiagent_risk_interpretation'),
    ):
        has_key = bool(getattr(settings, f'{prefix}_api_key').get_secret_value())
        if has_key:
            routes[capability] = {'configured': True}
    if routes:
        result['routes'] = routes
    return result
