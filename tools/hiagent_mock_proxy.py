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
    UPSTREAM_BASE_URL           Required OpenAI-compatible base URL
    UPSTREAM_API_KEY            Upstream Bearer API key
    UPSTREAM_MODEL              Upstream model name (default: deepseek-flash)
    UPSTREAM_TIMEOUT_SECONDS    Upstream request timeout in seconds (default: 180)
"""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hmac
import json
import logging
import os
import sys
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
_ENABLED_BRANCH_MAX_TOKENS = 16384
_DISABLED_BRANCH_MAX_TOKENS = 8192
_ENABLED_FALLBACK_CAPABILITIES = frozenset({'sop_final_review'})


@dataclass(frozen=True)
class ProxyConfig:
    api_key: str = ''
    extra_keys: tuple[str, ...] = ()
    upstream_base_url: str = ''
    upstream_api_key: str = ''
    upstream_model: str = 'deepseek-flash'
    upstream_timeout_seconds: float = 180.0
    max_runs: int = 500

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
        return cls(
            api_key=os.environ.get('HIAGENT_MOCK_API_KEY', '').strip(),
            extra_keys=extra_keys,
            upstream_base_url=upstream_base_url,
            upstream_api_key=os.environ.get('UPSTREAM_API_KEY', '').strip(),
            upstream_model=os.environ.get('UPSTREAM_MODEL', 'deepseek-flash').strip() or 'deepseek-flash',
            upstream_timeout_seconds=max(1.0, float(timeout_raw)),
            max_runs=max(1, int(max_runs_raw)),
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
    status: str = 'processing'
    output: str = ''
    cost_ms: int = 0
    cost_token: int = 0
    code: int = 0
    message: str = ''
    error_code: str = ''
    stop_requested: bool = False
    task: asyncio.Task[None] | None = None

    def elapsed_ms(self) -> int:
        return max(0, int(round((monotonic() - self.started_at) * 1000)))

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

    def active_tasks(self) -> list[asyncio.Task[None]]:
        return [
            rec.task
            for rec in self._runs.values()
            if rec.task is not None and not rec.task.done()
        ]

    def _evict(self) -> None:
        while len(self._runs) > self._max_runs:
            evicted = False
            for key, rec in list(self._runs.items()):
                if rec.status != 'processing':
                    del self._runs[key]
                    evicted = True
                    break
            if not evicted:
                self._runs.popitem(last=False)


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
    max_tokens = _ENABLED_BRANCH_MAX_TOKENS if branch == 'enabled' else _DISABLED_BRANCH_MAX_TOKENS
    payload = {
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
    if not allowed_keys or not provided or not any(hmac.compare_digest(provided, key) for key in allowed_keys):
        return JSONResponse(
            status_code=401,
            content={
                'code': 401,
                'error_code': 'LLMAuthorizationError',
                'message': 'invalid or missing Apikey',
            },
        )
    return None


def _map_upstream_http_error(status_code: int) -> tuple[str, int, str, str]:
    if status_code == 429:
        return 'failed', 429, 'LLMRateLimitError', 'LLMRateLimitError: upstream rate limited'
    if status_code in (408, 504):
        return 'timeout', status_code, 'LLMTimeoutError', f'LLMTimeoutError: upstream HTTP {status_code}'
    if status_code >= 500:
        return 'failed', status_code, 'LLMUnavailableError', f'LLMUnavailableError: upstream HTTP {status_code}'
    if status_code in (401, 403):
        return 'failed', status_code, 'LLMAuthorizationError', f'LLMAuthorizationError: upstream HTTP {status_code}'
    if status_code in (400, 422):
        return 'failed', status_code, 'LLMBadRequestError', f'LLMBadRequestError: upstream HTTP {status_code}'
    return 'failed', status_code, 'LLMAPIError', f'LLMAPIError: upstream HTTP {status_code}'


class _ProxyRuntime:
    def __init__(self, config: ProxyConfig):
        self.config = config
        self.store = RunStore(max_runs=config.max_runs)
        self.client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.upstream_timeout_seconds),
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
                return

            response = await self.client.post(
                self.config.upstream_completions_url,
                json=payload,
                headers=headers,
            )

            if record.stop_requested:
                record.status = 'stopped'
                record.cost_ms = record.elapsed_ms()
                record.message = 'stopped'
                return

            record.cost_ms = record.elapsed_ms()
            if not 200 <= response.status_code < 300:
                status, code, error_code, message = _map_upstream_http_error(response.status_code)
                record.status = status
                record.code = code
                record.error_code = error_code
                record.message = message
                self._log_run(record)
                return

            try:
                body = response.json()
            except ValueError:
                record.status = 'failed'
                record.code = 502
                record.error_code = 'LLMAPIError'
                record.message = 'LLMAPIError: invalid upstream JSON'
                self._log_run(record)
                return

            content = _extract_content(body)
            if content is None:
                record.status = 'failed'
                record.code = 502
                record.error_code = 'LLMAPIError'
                record.message = 'LLMAPIError: missing assistant content'
                self._log_run(record)
                return

            record.cost_token = _extract_tokens(body.get('usage'))
            record.output = json.dumps({'output': content}, ensure_ascii=False)
            record.status = 'success'
            record.code = 0
            record.message = ''
            record.error_code = ''
            self._log_run(record)
        except asyncio.CancelledError:
            record.status = 'stopped'
            record.cost_ms = record.elapsed_ms()
            record.message = 'stopped'
            self._log_run(record)
            raise
        except httpx.TimeoutException:
            record.status = 'timeout'
            record.cost_ms = record.elapsed_ms()
            record.code = 504
            record.error_code = 'LLMTimeoutError'
            record.message = 'LLMTimeoutError: upstream request timed out'
            self._log_run(record)
        except httpx.TransportError:
            record.status = 'failed'
            record.cost_ms = record.elapsed_ms()
            record.code = 503
            record.error_code = 'LLMUnavailableError'
            record.message = 'LLMUnavailableError: upstream transport error'
            self._log_run(record)
        except Exception:
            record.status = 'failed'
            record.cost_ms = record.elapsed_ms()
            record.code = 500
            record.error_code = 'InternalError'
            record.message = 'InternalError: proxy execution failed'
            self._log_run(record)
        finally:
            record.task = None

    @staticmethod
    def _log_run(record: RunRecord) -> None:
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

    app = FastAPI(title='HiAgent 2.6 Workflow Mock Proxy', lifespan=lifespan)
    app.state.proxy_runtime = runtime

    @app.get('/healthz')
    async def healthz() -> dict[str, str]:
        return {'status': 'ok'}

    @app.post(f'{API_PREFIX}/run_app_workflow')
    async def run_app_workflow(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'invalid JSON body'},
            )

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
        )
        runtime.store.put(record)
        record.task = asyncio.create_task(runtime.execute_run(record, wf_input))
        return {'runId': run_id}

    @app.post(f'{API_PREFIX}/query_run_app_process')
    async def query_run_app_process(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'invalid JSON body'},
            )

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

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'invalid JSON body'},
            )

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
        )
        runtime.store.put(record)
        await runtime.execute_run(record, wf_input)
        return record.to_response()

    @app.post(f'{API_PREFIX}/stop_run_app_workflow')
    async def stop_run_app_workflow(request: Request):
        auth_error = _check_apikey(request, cfg.allowed_keys)
        if auth_error is not None:
            return auth_error

        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={'code': 400, 'error_code': 'LLMBadRequestError', 'message': 'invalid JSON body'},
            )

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
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == '__main__':
    main()
