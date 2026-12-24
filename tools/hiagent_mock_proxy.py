"""Lightweight HiAgent 2.6 Workflow Mock Proxy.

Simulates a single unified HiAgent 2.6 branching workflow (`IF 选择器` ->
fixed-thinking LLM nodes -> `End` node `OutputType: Variable`) backed by an
OpenAI-compatible upstream `/chat/completions` endpoint.

Run directly:
    python tools/hiagent_mock_proxy.py --host 127.0.0.1 --port 18095

Environment variables:
    HIAGENT_MOCK_HOST           Bind host (default: 127.0.0.1)
    HIAGENT_MOCK_PORT           Bind port (default: 18095)
    HIAGENT_MOCK_API_KEY        Primary HiAgent Apikey accepted by the proxy
    HIAGENT_MOCK_EXTRA_KEYS     Optional comma-separated extra Apikey values
    HIAGENT_MOCK_MAX_RUNS       Max completed/active runs retained in LRU (default: 500)
    HIAGENT_MOCK_ENABLED_MAX_TOKENS   Upstream max_tokens for thinking=enabled branch (default: 32768, >= 256)
    HIAGENT_MOCK_DISABLED_MAX_TOKENS  Upstream max_tokens for thinking=disabled branch (default: 16384, >= 256)
    HIAGENT_MOCK_REASONING_EFFORT     Optional reasoning_effort for thinking=enabled branch (default: low; ''|low|medium|high)
    HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT Optional comma-separated capability=effort overrides (default: empty)
    HIAGENT_MOCK_LOG_FILE       Optional JSONL file path for sanitized run summaries
    HIAGENT_MOCK_LOG_MAX_BYTES  Max bytes before rotating JSONL log to .1 (default: 20971520)
    UPSTREAM_BASE_URL           Required OpenAI-compatible base URL
    UPSTREAM_API_KEY            Upstream Bearer API key
    UPSTREAM_MODEL              Upstream model name (default: deepseek-flash)
    UPSTREAM_TIMEOUT_SECONDS    Upstream request timeout in seconds (default: 180)
"""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import json
import logging
import os
from pathlib import Path
import sys
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx
import uvicorn


log = logging.getLogger('hiagent.mock_proxy')
API_PREFIX = '/api/proxy/api/v1'
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_DEFAULT_ENABLED_MAX_TOKENS = 32768
_DEFAULT_DISABLED_MAX_TOKENS = 16384
_DEFAULT_REASONING_EFFORT = 'low'
_DEFAULT_CAPABILITY_REASONING_EFFORT = ''
_ALLOWED_REASONING_EFFORTS = frozenset({'', 'low', 'medium', 'high'})
_TRANSPORT_RETRY_DELAYS = (0.5, 1.5)
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 15.0
_ENABLED_FALLBACK_CAPABILITIES = frozenset({'sop_final_review'})
_DEFAULT_LOG_MAX_BYTES = 20 * 1024 * 1024
_DEFAULT_MAX_REQUEST_BYTES = 8 * 1024 * 1024
_MAX_UPSTREAM_DETAIL_CHARS = 300
_LOG_ENTRY_KEYS = (
    'timestamp',
    'run_id',
    'capability',
    'thinking',
    'transport',
    'status',
    'cost_ms',
    'cost_token',
    'code',
    'http_status',
    'error_code',
    'upstream_model',
)


def _parse_capability_reasoning_efforts(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse comma-separated `capability=effort` overrides into normalized pairs."""
    if not isinstance(raw, str):
        raise ValueError('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT must be a string')
    parsed: dict[str, str] = {}
    for entry in raw.split(','):
        item = entry.strip()
        if not item:
            continue
        if '=' not in item:
            raise ValueError('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT entries must use capability=effort syntax')
        cap_raw, effort_raw = item.split('=', 1)
        cap = cap_raw.strip()
        effort = effort_raw.strip().lower()
        if not cap or effort not in _ALLOWED_REASONING_EFFORTS:
            raise ValueError("HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT effort must be one of '', 'low', 'medium', 'high'")
        parsed[cap] = effort
    return tuple(parsed.items())


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


@dataclass(frozen=True)
class ProxyConfig:
    api_key: str = ''
    extra_keys: tuple[str, ...] = ()
    upstream_base_url: str = ''
    upstream_api_key: str = ''
    upstream_model: str = 'deepseek-flash'
    upstream_timeout_seconds: float = 180.0
    max_runs: int = 500
    enabled_max_tokens: int = _DEFAULT_ENABLED_MAX_TOKENS
    disabled_max_tokens: int = _DEFAULT_DISABLED_MAX_TOKENS
    reasoning_effort: str = _DEFAULT_REASONING_EFFORT
    capability_reasoning_efforts: tuple[tuple[str, str], ...] = ()
    log_file: str = ''
    log_max_bytes: int = _DEFAULT_LOG_MAX_BYTES
    max_request_bytes: int = _DEFAULT_MAX_REQUEST_BYTES

    def __post_init__(self) -> None:
        if type(self.enabled_max_tokens) is not int or self.enabled_max_tokens < 256:
            raise ValueError('HIAGENT_MOCK_ENABLED_MAX_TOKENS must be an integer >= 256')
        if type(self.disabled_max_tokens) is not int or self.disabled_max_tokens < 256:
            raise ValueError('HIAGENT_MOCK_DISABLED_MAX_TOKENS must be an integer >= 256')
        if not isinstance(self.reasoning_effort, str):
            raise ValueError("HIAGENT_MOCK_REASONING_EFFORT must be one of '', 'low', 'medium', 'high'")
        normalized_effort = self.reasoning_effort.strip().lower()
        if normalized_effort not in _ALLOWED_REASONING_EFFORTS:
            raise ValueError("HIAGENT_MOCK_REASONING_EFFORT must be one of '', 'low', 'medium', 'high'")
        object.__setattr__(self, 'reasoning_effort', normalized_effort)
        normalized_caps: dict[str, str] = {}
        for cap_raw, eff_raw in self.capability_reasoning_efforts:
            cap = str(cap_raw).strip()
            eff = str(eff_raw).strip().lower()
            if not cap or eff not in _ALLOWED_REASONING_EFFORTS:
                raise ValueError("HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT effort must be one of '', 'low', 'medium', 'high'")
            normalized_caps[cap] = eff
        object.__setattr__(self, 'capability_reasoning_efforts', tuple(normalized_caps.items()))

    def reasoning_effort_for(self, capability: str) -> str:
        """Resolve reasoning_effort for the given capability with per-capability override fallback."""
        cap = capability.strip()
        for key, effort in self.capability_reasoning_efforts:
            if key == cap:
                return effort
        return self.reasoning_effort

    @property
    def allowed_keys(self) -> tuple[str, ...]:
        keys: list[str] = []
        if self.api_key:
            keys.append(self.api_key)
        for item in self.extra_keys:
            if item and item not in keys:
                keys.append(item)
        return tuple(keys)

    @property
    def upstream_completions_url(self) -> str:
        base = self.upstream_base_url.rstrip('/')
        if base.endswith('/chat/completions'):
            return base
        return base + '/chat/completions'

    @property
    def upstream_is_loopback(self) -> bool:
        host = (urlsplit(self.upstream_base_url).hostname or '').lower()
        return host in _LOOPBACK_HOSTS

    @classmethod
    def from_env(cls) -> ProxyConfig:
        upstream_base_url = os.environ.get('UPSTREAM_BASE_URL', '').strip()
        if not upstream_base_url:
            raise ValueError('UPSTREAM_BASE_URL must be set and non-empty')
        extra_raw = os.environ.get('HIAGENT_MOCK_EXTRA_KEYS', '')
        extra_keys = tuple(part.strip() for part in extra_raw.split(',') if part.strip())
        timeout_raw = os.environ.get('UPSTREAM_TIMEOUT_SECONDS', '180').strip() or '180'
        max_runs_raw = os.environ.get('HIAGENT_MOCK_MAX_RUNS', '500').strip() or '500'
        enabled_max_raw = os.environ.get('HIAGENT_MOCK_ENABLED_MAX_TOKENS', str(_DEFAULT_ENABLED_MAX_TOKENS)).strip()
        disabled_max_raw = os.environ.get('HIAGENT_MOCK_DISABLED_MAX_TOKENS', str(_DEFAULT_DISABLED_MAX_TOKENS)).strip()
        try:
            enabled_max_tokens = int(enabled_max_raw) if enabled_max_raw else _DEFAULT_ENABLED_MAX_TOKENS
        except ValueError:
            raise ValueError('HIAGENT_MOCK_ENABLED_MAX_TOKENS must be an integer >= 256') from None
        try:
            disabled_max_tokens = int(disabled_max_raw) if disabled_max_raw else _DEFAULT_DISABLED_MAX_TOKENS
        except ValueError:
            raise ValueError('HIAGENT_MOCK_DISABLED_MAX_TOKENS must be an integer >= 256') from None
        reasoning_effort = os.environ.get('HIAGENT_MOCK_REASONING_EFFORT', _DEFAULT_REASONING_EFFORT).strip().lower()
        cap_effort_raw = os.environ.get(
            'HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT',
            _DEFAULT_CAPABILITY_REASONING_EFFORT,
        )
        capability_reasoning_efforts = _parse_capability_reasoning_efforts(cap_effort_raw)
        log_max_raw = os.environ.get('HIAGENT_MOCK_LOG_MAX_BYTES', str(_DEFAULT_LOG_MAX_BYTES)).strip()
        log_max_bytes = int(log_max_raw) if log_max_raw else _DEFAULT_LOG_MAX_BYTES
        max_req_raw = os.environ.get('HIAGENT_MOCK_MAX_REQUEST_BYTES', str(_DEFAULT_MAX_REQUEST_BYTES)).strip()
        max_request_bytes = int(max_req_raw) if max_req_raw else _DEFAULT_MAX_REQUEST_BYTES
        return cls(
            api_key=os.environ.get('HIAGENT_MOCK_API_KEY', '').strip(),
            extra_keys=extra_keys,
            upstream_base_url=upstream_base_url,
            upstream_api_key=os.environ.get('UPSTREAM_API_KEY', '').strip(),
            upstream_model=os.environ.get('UPSTREAM_MODEL', 'deepseek-flash').strip() or 'deepseek-flash',
            upstream_timeout_seconds=max(1.0, float(timeout_raw)),
            max_runs=max(1, int(max_runs_raw)),
            enabled_max_tokens=enabled_max_tokens,
            disabled_max_tokens=disabled_max_tokens,
            reasoning_effort=reasoning_effort,
            capability_reasoning_efforts=capability_reasoning_efforts,
            log_file=os.environ.get('HIAGENT_MOCK_LOG_FILE', '').strip(),
            log_max_bytes=max(1024, log_max_bytes),
            max_request_bytes=max(1024, max_request_bytes),
        )


@dataclass(frozen=True)
class WorkflowInput:
    user_id: str
    no_debug: bool
    system_prompt: str
    user_content: str
    capability: str
    thinking: str


@dataclass
class RunRecord:
    run_id: str
    user_id: str
    capability: str
    thinking: str
    started_at: float
    transport: str = 'async'
    upstream_model: str = ''
    started_iso: str = ''
    status: str = 'processing'
    output: str = ''
    cost_ms: int = 0
    cost_token: int = 0
    code: int = 0
    http_status: int | None = None
    message: str = ''
    error_code: str = ''
    retry_after: str = ''
    stop_requested: bool = False
    logged: bool = False
    task: asyncio.Task[None] | None = None

    def elapsed_ms(self) -> int:
        return max(0, int(round((monotonic() - self.started_at) * 1000)))

    def to_log_entry(self, *, timestamp: str | None = None) -> dict[str, Any]:
        cost_ms = self.elapsed_ms() if self.status == 'processing' else self.cost_ms
        return {
            'timestamp': timestamp or self.started_iso or _utc_timestamp(),
            'run_id': self.run_id,
            'capability': self.capability,
            'thinking': self.thinking,
            'transport': self.transport,
            'status': self.status,
            'cost_ms': cost_ms,
            'cost_token': self.cost_token,
            'code': self.code,
            'http_status': self.http_status,
            'error_code': self.error_code,
            'upstream_model': self.upstream_model,
        }

    def to_response(self) -> dict[str, Any]:
        cost_ms = self.elapsed_ms() if self.status == 'processing' else self.cost_ms
        payload: dict[str, Any] = {
            'runId': self.run_id,
            'status': self.status,
            'output': self.output,
            'costMs': cost_ms,
            'costToken': self.cost_token,
            'code': self.code,
            'message': self.message,
        }
        if self.error_code:
            payload['error_code'] = self.error_code
        if self.retry_after:
            payload['retryAfter'] = self.retry_after
        return payload


class RunStore:
    """Bounded LRU store retaining active and recent completed workflow runs."""

    def __init__(self, max_runs: int = 500):
        self._max_runs = max(1, int(max_runs))
        self._runs: OrderedDict[str, RunRecord] = OrderedDict()

    def put(self, record: RunRecord) -> None:
        self._runs[record.run_id] = record
        self._runs.move_to_end(record.run_id)
        self._evict()

    def get(self, run_id: str) -> RunRecord | None:
        record = self._runs.get(run_id)
        if record is not None:
            self._runs.move_to_end(run_id)
        return record

    def active_runs(self) -> list[RunRecord]:
        return [rec for rec in self._runs.values() if rec.status == 'processing' and not rec.logged]

    def active_tasks(self) -> list[asyncio.Task[None]]:
        return [
            rec.task
            for rec in self._runs.values()
            if rec.task is not None and not rec.task.done()
        ]

    def prune(self) -> None:
        self._evict()

    def _evict(self) -> None:
        while len(self._runs) > self._max_runs:
            evicted = False
            for key, rec in list(self._runs.items()):
                if rec.status != 'processing':
                    del self._runs[key]
                    evicted = True
                    break
            if not evicted:
                # Never evict active processing runs; wait until they finish.
                break


def _sanitize_log_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    run_id = raw.get('run_id')
    status = raw.get('status')
    if not isinstance(run_id, str) or not run_id or not isinstance(status, str) or not status:
        return None
    http_status = raw.get('http_status')
    if http_status is not None and type(http_status) is not int:
        http_status = None
    cost_ms = raw.get('cost_ms', 0)
    cost_token = raw.get('cost_token', 0)
    code = raw.get('code', 0)
    return {
        'timestamp': str(raw.get('timestamp', '')),
        'run_id': run_id,
        'capability': str(raw.get('capability', '')),
        'thinking': str(raw.get('thinking', '')),
        'transport': str(raw.get('transport', '')),
        'status': status,
        'cost_ms': cost_ms if type(cost_ms) is int and cost_ms >= 0 else 0,
        'cost_token': cost_token if type(cost_token) is int and cost_token >= 0 else 0,
        'code': code if type(code) is int else 0,
        'http_status': http_status,
        'error_code': str(raw.get('error_code', '')),
        'upstream_model': str(raw.get('upstream_model', '')),
    }


class RunLogStore:
    """Bounded sanitized run-log ring buffer with optional JSONL persistence and size rotation."""

    def __init__(self, log_file: str = '', *, max_entries: int = 500, max_bytes: int = _DEFAULT_LOG_MAX_BYTES):
        self._path = Path(log_file) if log_file else None
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1024, int(max_bytes))
        self._lock = Lock()
        self._disk_lock = Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        self._load_tail()

    def _load_tail(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            tail: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
            with self._path.open('r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        continue
                    entry = _sanitize_log_entry(parsed)
                    if entry is not None:
                        tail.append(entry)
            self._entries.extend(tail)
        except OSError as exc:
            log.warning('hiagent_mock_log_load_failed error=%s', type(exc).__name__)

    def _write_disk_bytes(self, encoded: bytes) -> None:
        if self._path is None:
            return
        with self._disk_lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                if self._path.exists() and self._path.stat().st_size + len(encoded) > self._max_bytes:
                    backup = self._path.with_name(self._path.name + '.1')
                    os.replace(self._path, backup)
                with self._path.open('ab') as fh:
                    fh.write(encoded)
                    fh.flush()
            except OSError as exc:
                log.warning('hiagent_mock_log_write_failed error=%s', type(exc).__name__)

    def prepare_append(self, entry: dict[str, Any]) -> bytes | None:
        sanitized = _sanitize_log_entry(entry)
        if sanitized is None:
            return None
        line = json.dumps({k: sanitized[k] for k in _LOG_ENTRY_KEYS}, ensure_ascii=False, separators=(',', ':')) + '\n'
        encoded = line.encode('utf-8')
        with self._lock:
            self._entries.append(sanitized)
        return encoded if self._path is not None else None

    def append(self, entry: dict[str, Any]) -> None:
        encoded = self.prepare_append(entry)
        if encoded is not None:
            self._write_disk_bytes(encoded)

    async def aappend(self, entry: dict[str, Any]) -> None:
        encoded = self.prepare_append(entry)
        if encoded is not None:
            await asyncio.to_thread(self._write_disk_bytes, encoded)

    def query(
        self,
        *,
        limit: int = 50,
        capability: str = '',
        status: str = '',
        active: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            combined = list(self._entries)
        if active:
            combined.extend(active)

        cap_filter = capability.strip()
        status_filter = status.strip()
        filtered = [
            item
            for item in combined
            if (not cap_filter or item['capability'] == cap_filter)
            and (not status_filter or item['status'] == status_filter)
        ]

        total = len(filtered)
        success = 0
        stopped = 0
        failed = 0
        total_cost_ms = 0
        total_tokens = 0
        by_capability: dict[str, int] = {}
        by_thinking: dict[str, int] = {}

        for item in filtered:
            st = item['status']
            if st == 'success':
                success += 1
            elif st == 'stopped':
                stopped += 1
            elif st in ('failed', 'timeout'):
                failed += 1
            total_cost_ms += item['cost_ms']
            total_tokens += item['cost_token']
            cap_key = item['capability'] or 'unknown'
            by_capability[cap_key] = by_capability.get(cap_key, 0) + 1
            think_key = item['thinking'] or 'unknown'
            by_thinking[think_key] = by_thinking.get(think_key, 0) + 1

        clamped_limit = max(1, min(500, int(limit)))
        newest_first = list(reversed(filtered))[:clamped_limit]
        return {
            'summary': {
                'total': total,
                'success': success,
                'stopped': stopped,
                'failed': failed,
                'avg_cost_ms': round(total_cost_ms / total, 2) if total else 0.0,
                'total_tokens': total_tokens,
                'by_capability': by_capability,
                'by_thinking': by_thinking,
            },
            'items': newest_first,
        }


def resolve_thinking_branch(thinking: str, capability: str) -> str:
    """Simulate HiAgent `IF 选择器` routing on `thinking` with `capability` fallback."""
    normalized = thinking.strip().lower()
    if normalized == 'enabled':
        return 'enabled'
    if normalized == 'disabled':
        return 'disabled'
    if capability.strip() in _ENABLED_FALLBACK_CAPABILITIES:
        return 'enabled'
    return 'disabled'


def build_upstream_payload(config: ProxyConfig, wf_input: WorkflowInput) -> tuple[str, dict[str, Any]]:
    branch = resolve_thinking_branch(wf_input.thinking, wf_input.capability)
    max_tokens = config.enabled_max_tokens if branch == 'enabled' else config.disabled_max_tokens
    payload: dict[str, Any] = {
        'model': config.upstream_model,
        'messages': [
            {'role': 'system', 'content': wf_input.system_prompt},
            {'role': 'user', 'content': wf_input.user_content},
        ],
        'temperature': 0,
        'max_tokens': max_tokens,
        'response_format': {'type': 'json_object'},
        'thinking': {'type': branch},
    }
    effort = config.reasoning_effort_for(wf_input.capability)
    if branch == 'enabled' and effort:
        payload['reasoning_effort'] = effort
    return branch, payload


def _extract_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = usage.get('total_tokens')
    if type(total) is int and total >= 0:
        return total
    prompt = usage.get('prompt_tokens')
    completion = usage.get('completion_tokens')
    if type(prompt) is int and type(completion) is int:
        return max(0, prompt + completion)
    return 0


def _extract_finish_reason(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    choices = body.get('choices')
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    reason = first.get('finish_reason')
    return reason if isinstance(reason, str) else None


def _extract_content(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    choices = body.get('choices')
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get('message')
    if not isinstance(message, dict):
        return None
    content = message.get('content')
    return content if isinstance(content, str) else None


def _parse_workflow_request(body: Any) -> tuple[WorkflowInput | None, str | None]:
    if not isinstance(body, dict):
        return None, 'request body must be a JSON object'
    user_id = body.get('UserID')
    if not isinstance(user_id, str) or not user_id.strip():
        return None, 'UserID must be a non-empty string'
    no_debug = bool(body.get('NoDebug', True))

    raw_input = body.get('InputData')
    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except ValueError:
            return None, 'InputData must be a valid JSON string'
    elif isinstance(raw_input, dict):
        parsed = raw_input
    else:
        return None, 'InputData must be a JSON string'

    if not isinstance(parsed, dict):
        return None, 'InputData JSON must decode to an object'

    system_prompt = parsed.get('system_prompt')
    user_content = parsed.get('user_content')
    if not isinstance(system_prompt, str) or not isinstance(user_content, str):
        return None, 'InputData requires string fields system_prompt and user_content'

    capability = parsed.get('capability', '')
    thinking = parsed.get('thinking', '')
    if capability is None:
        capability = ''
    if thinking is None:
        thinking = ''
    if not isinstance(capability, str) or not isinstance(thinking, str):
        return None, 'capability and thinking must be strings'

    return (
        WorkflowInput(
            user_id=user_id.strip(),
            no_debug=no_debug,
            system_prompt=system_prompt,
            user_content=user_content,
            capability=capability.strip(),
            thinking=thinking.strip(),
        ),
        None,
    )


def _check_apikey(request: Request, allowed_keys: tuple[str, ...]) -> JSONResponse | None:
    provided = request.headers.get('apikey', '')
    provided_bytes = provided.encode('utf-8')
    if (
        not allowed_keys
        or not provided
        or not any(hmac.compare_digest(provided_bytes, key.encode('utf-8')) for key in allowed_keys)
    ):
        return JSONResponse(
            status_code=401,
            content={
                'code': 401,
                'error_code': 'LLMAuthorizationError',
                'message': 'invalid or missing Apikey',
            },
        )
    return None


def _extract_upstream_error_detail(response: httpx.Response) -> str:
    detail = ''
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            err = parsed.get('error')
            if isinstance(err, dict) and isinstance(err.get('message'), str):
                detail = err['message']
            elif isinstance(parsed.get('message'), str):
                detail = parsed['message']
            elif isinstance(err, str):
                detail = err
    except ValueError:
        detail = response.text or ''
    cleaned = ' '.join(detail.split()).strip()
    if len(cleaned) > _MAX_UPSTREAM_DETAIL_CHARS:
        cleaned = cleaned[:_MAX_UPSTREAM_DETAIL_CHARS].rstrip() + '...'
    return cleaned


def _map_upstream_http_error(
    status_code: int,
    *,
    detail: str = '',
    retry_after: str = '',
) -> tuple[str, int, str, str]:
    suffix = f' ({detail})' if detail else ''
    ra_suffix = f' [Retry-After={retry_after}]' if retry_after else ''
    if status_code == 429:
        return 'failed', 429, 'LLMRateLimitError', f'LLMRateLimitError: upstream rate limited{ra_suffix}{suffix}'
    if status_code in (408, 504):
        return 'timeout', status_code, 'LLMTimeoutError', f'LLMTimeoutError: upstream HTTP {status_code}{suffix}'
    if status_code >= 500:
        return 'failed', status_code, 'LLMUnavailableError', f'LLMUnavailableError: upstream HTTP {status_code}{ra_suffix}{suffix}'
    if status_code in (401, 403):
        return 'failed', status_code, 'LLMAuthorizationError', f'LLMAuthorizationError: upstream HTTP {status_code}{suffix}'
    if status_code in (400, 422):
        return 'failed', status_code, 'LLMBadRequestError', f'LLMBadRequestError: upstream HTTP {status_code}{suffix}'
    return 'failed', status_code, 'LLMAPIError', f'LLMAPIError: upstream HTTP {status_code}{suffix}'


async def _read_json_body(request: Request, max_bytes: int) -> tuple[Any, JSONResponse | None]:
    raw_len = request.headers.get('content-length')
    if raw_len is not None:
        try:
            if int(raw_len.strip()) > max_bytes:
                return None, JSONResponse(
                    status_code=413,
                    content={'code': 413, 'error_code': 'LLMBadRequestError', 'message': 'request body too large'},
                )
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            return None, JSONResponse(
                status_code=413,
                content={'code': 413, 'error_code': 'LLMBadRequestError', 'message': 'request body too large'},
            )
        buf.extend(chunk)
    try:
        return json.loads(buf.decode('utf-8')), None
    except (UnicodeDecodeError, ValueError):
        return None, JSONResponse(
            status_code=400,
            content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'invalid JSON body'},
        )


class _ProxyRuntime:
    def __init__(self, config: ProxyConfig):
        self.config = config
        self.store = RunStore(max_runs=config.max_runs)
        self.log_store = RunLogStore(
            log_file=config.log_file,
            max_entries=config.max_runs,
            max_bytes=config.log_max_bytes,
        )
        self.client: httpx.AsyncClient | None = None
        self._pending_log_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        total_timeout = float(self.config.upstream_timeout_seconds)
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(total_timeout, connect=min(_DEFAULT_CONNECT_TIMEOUT_SECONDS, total_timeout)),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            follow_redirects=False,
            trust_env=not self.config.upstream_is_loopback,
        )

    async def close(self) -> None:
        tasks = self.store.active_tasks()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._pending_log_tasks:
            await asyncio.gather(*list(self._pending_log_tasks), return_exceptions=True)
            self._pending_log_tasks.clear()
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def execute_run(self, record: RunRecord, wf_input: WorkflowInput) -> None:
        assert self.client is not None
        branch, payload = build_upstream_payload(self.config, wf_input)
        record.thinking = branch

        headers = {'Content-Type': 'application/json'}
        if self.config.upstream_api_key:
            headers['Authorization'] = f'Bearer {self.config.upstream_api_key}'

        try:
            if record.stop_requested:
                record.status = 'stopped'
                record.cost_ms = record.elapsed_ms()
                record.message = 'stopped'
                await self._log_run_async(record)
                return

            response = None
            for attempt in range(len(_TRANSPORT_RETRY_DELAYS) + 1):
                if record.stop_requested:
                    record.status = 'stopped'
                    record.cost_ms = record.elapsed_ms()
                    record.message = 'stopped'
                    await self._log_run_async(record)
                    return
                try:
                    response = await self.client.post(
                        self.config.upstream_completions_url,
                        json=payload,
                        headers=headers,
                    )
                    break
                except httpx.TimeoutException:
                    raise
                except httpx.TransportError as exc:
                    if attempt >= len(_TRANSPORT_RETRY_DELAYS):
                        raise
                    delay = _TRANSPORT_RETRY_DELAYS[attempt]
                    log.warning(
                        'hiagent_mock_transport_retry run_id=%s attempt=%d delay=%.1fs error=%s',
                        record.run_id,
                        attempt + 1,
                        delay,
                        type(exc).__name__,
                    )
                    await asyncio.sleep(delay)
            assert response is not None

            if record.stop_requested:
                record.status = 'stopped'
                record.cost_ms = record.elapsed_ms()
                record.message = 'stopped'
                await self._log_run_async(record)
                return

            record.http_status = response.status_code
            record.cost_ms = record.elapsed_ms()
            if not 200 <= response.status_code < 300:
                retry_after = (response.headers.get('retry-after') or '').strip()[:64]
                detail = _extract_upstream_error_detail(response)
                status, code, error_code, message = _map_upstream_http_error(
                    response.status_code,
                    detail=detail,
                    retry_after=retry_after,
                )
                record.status = status
                record.code = code
                record.error_code = error_code
                record.retry_after = retry_after
                record.message = message
                await self._log_run_async(record)
                return

            try:
                body = response.json()
            except ValueError:
                record.status = 'failed'
                record.code = 502
                record.error_code = 'LLMAPIError'
                record.message = 'LLMAPIError: invalid upstream JSON'
                await self._log_run_async(record)
                return

            record.cost_token = _extract_tokens(body.get('usage'))
            if _extract_finish_reason(body) == 'length':
                record.status = 'failed'
                record.code = 422
                record.error_code = 'LLMOutputLimitError'
                record.message = 'LLMOutputLimitError: upstream response truncated at max_tokens'
                await self._log_run_async(record)
                return

            content = _extract_content(body)
            if content is None:
                record.status = 'failed'
                record.code = 502
                record.error_code = 'LLMAPIError'
                record.message = 'LLMAPIError: missing assistant content'
                await self._log_run_async(record)
                return

            record.output = json.dumps({'output': content}, ensure_ascii=False)
            record.status = 'success'
            record.code = 0
            record.message = ''
            record.error_code = ''
            await self._log_run_async(record)
        except asyncio.CancelledError:
            record.status = 'stopped'
            record.cost_ms = record.elapsed_ms()
            record.message = 'stopped'
            self._log_run_background(record)
            raise
        except httpx.TimeoutException:
            record.status = 'timeout'
            record.cost_ms = record.elapsed_ms()
            record.code = 504
            record.error_code = 'LLMTimeoutError'
            record.message = 'LLMTimeoutError: upstream request timed out'
            await self._log_run_async(record)
        except httpx.TransportError:
            record.status = 'failed'
            record.cost_ms = record.elapsed_ms()
            record.code = 503
            record.error_code = 'LLMUnavailableError'
            record.message = 'LLMUnavailableError: upstream transport error'
            await self._log_run_async(record)
        except Exception:
            record.status = 'failed'
            record.cost_ms = record.elapsed_ms()
            record.code = 500
            record.error_code = 'InternalError'
            record.message = 'InternalError: proxy execution failed'
            await self._log_run_async(record)
        finally:
            record.task = None
            self.store.prune()

    def _emit_run_log_info(self, record: RunRecord) -> None:
        log.info(
            'hiagent_mock_run run_id=%s capability=%s thinking=%s status=%s costMs=%d costToken=%d code=%s',
            record.run_id,
            record.capability or '-',
            record.thinking or '-',
            record.status,
            record.cost_ms,
            record.cost_token,
            record.error_code or record.code,
        )

    def _log_run_background(self, record: RunRecord) -> None:
        if record.logged:
            return
        record.logged = True
        encoded = self.log_store.prepare_append(record.to_log_entry(timestamp=_utc_timestamp()))
        self._emit_run_log_info(record)
        if encoded is not None:
            task = asyncio.create_task(asyncio.to_thread(self.log_store._write_disk_bytes, encoded))
            self._pending_log_tasks.add(task)
            task.add_done_callback(self._pending_log_tasks.discard)

    async def _log_run_async(self, record: RunRecord) -> None:
        if record.logged:
            return
        record.logged = True
        await self.log_store.aappend(record.to_log_entry(timestamp=_utc_timestamp()))
        self._emit_run_log_info(record)


def create_app(config: ProxyConfig | None = None) -> FastAPI:
    cfg = config or ProxyConfig.from_env()
    runtime = _ProxyRuntime(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runtime.start()
        try:
            yield
        finally:
            await runtime.close()

    app = FastAPI(
        title='HiAgent 2.6 Workflow Mock Proxy',
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.proxy_runtime = runtime

    @app.get('/healthz')
    async def healthz() -> dict[str, str]:
        return {'status': 'ok'}

    @app.get('/admin/logs')
    async def admin_logs(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error
        raw_limit = request.query_params.get('limit', '').strip()
        if not raw_limit:
            limit = 50
        else:
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'limit must be an integer'},
                )
        capability = request.query_params.get('capability', '')
        status = request.query_params.get('status', '')
        active_entries = [rec.to_log_entry() for rec in runtime.store.active_runs()]
        return runtime.log_store.query(
            limit=limit,
            capability=capability,
            status=status,
            active=active_entries,
        )

    @app.post(f'{API_PREFIX}/run_app_workflow')
    async def run_app_workflow(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        body, body_err = await _read_json_body(request, cfg.max_request_bytes)
        if body_err is not None:
            return body_err

        wf_input, error = _parse_workflow_request(body)
        if error or wf_input is None:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': error or 'invalid request'},
            )

        branch = resolve_thinking_branch(wf_input.thinking, wf_input.capability)
        run_id = f'run-{uuid4().hex}'
        record = RunRecord(
            run_id=run_id,
            user_id=wf_input.user_id,
            capability=wf_input.capability,
            thinking=branch,
            started_at=monotonic(),
            transport='async',
            upstream_model=cfg.upstream_model,
            started_iso=_utc_timestamp(),
        )
        runtime.store.put(record)
        record.task = asyncio.create_task(runtime.execute_run(record, wf_input))
        return {'runId': run_id}

    @app.post(f'{API_PREFIX}/query_run_app_process')
    async def query_run_app_process(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        body, body_err = await _read_json_body(request, cfg.max_request_bytes)
        if body_err is not None:
            return body_err

        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'request body must be an object'},
            )
        run_id = body.get('RunID') or body.get('RunId')
        if not isinstance(run_id, str) or not run_id.strip():
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'RunID is required'},
            )

        record = runtime.store.get(run_id.strip())
        if record is None:
            return JSONResponse(
                status_code=404,
                content={'code': 404, 'error_code': 'WorkflowError', 'message': 'run not found'},
            )
        return record.to_response()

    @app.post(f'{API_PREFIX}/sync_run_app_workflow')
    async def sync_run_app_workflow(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        body, body_err = await _read_json_body(request, cfg.max_request_bytes)
        if body_err is not None:
            return body_err

        wf_input, error = _parse_workflow_request(body)
        if error or wf_input is None:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': error or 'invalid request'},
            )

        branch = resolve_thinking_branch(wf_input.thinking, wf_input.capability)
        run_id = f'run-{uuid4().hex}'
        record = RunRecord(
            run_id=run_id,
            user_id=wf_input.user_id,
            capability=wf_input.capability,
            thinking=branch,
            started_at=monotonic(),
            transport='sync',
            upstream_model=cfg.upstream_model,
            started_iso=_utc_timestamp(),
        )
        runtime.store.put(record)
        task = asyncio.create_task(runtime.execute_run(record, wf_input))
        record.task = task
        try:
            await task
        except asyncio.CancelledError:
            if not record.stop_requested:
                record.stop_requested = True
                if not task.done():
                    task.cancel()
                raise
        return record.to_response()

    @app.post(f'{API_PREFIX}/stop_run_app_workflow')
    async def stop_run_app_workflow(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        body, body_err = await _read_json_body(request, cfg.max_request_bytes)
        if body_err is not None:
            return body_err

        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'request body must be an object'},
            )
        run_id = body.get('RunId') or body.get('RunID')
        if not isinstance(run_id, str) or not run_id.strip():
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'RunId is required'},
            )

        record = runtime.store.get(run_id.strip())
        if record is not None and record.status == 'processing':
            record.stop_requested = True
            record.status = 'stopped'
            record.cost_ms = record.elapsed_ms()
            record.message = 'stopped'
            await runtime._log_run_async(record)
            if record.task is not None and not record.task.done():
                record.task.cancel()
        return {}

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='HiAgent 2.6 Workflow Mock Proxy')
    parser.add_argument('--host', default=os.environ.get('HIAGENT_MOCK_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('HIAGENT_MOCK_PORT', '18095')))
    args = parser.parse_args(argv)

    try:
        cfg = ProxyConfig.from_env()
    except ValueError as exc:
        print(f'error: {exc}', file=sys.stderr)
        raise SystemExit(2) from None

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    app = create_app(cfg)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, server_header=False)


if __name__ == '__main__':
    main()
