import hashlib
import json
import logging
import os
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from time import monotonic, perf_counter, sleep

import httpx
from pydantic import ValidationError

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
PROBE_METHOD = 'hiagent_workflow_json'
_API_PREFIX = '/api/proxy/api/v1'
_PENDING_STATUSES = ('to_start', 'processing')
_TERMINAL_STATUSES = ('success', 'failed', 'stopped', 'interrupted', 'timeout')
_ALL_STATUSES = (*_PENDING_STATUSES, *_TERMINAL_STATUSES)
_THINK_BLOCK = re.compile(r'<think>.*?</think>', re.S)
_FENCE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.S)
_WRAPPER_KEYS = ('raw_output', 'output', 'text', 'result', 'data')
_SAFE_ID = re.compile(r'^[A-Za-z0-9._-]{1,128}$')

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


def _retry_after(response: httpx.Response) -> float | None:
    try:
        seconds = float(response.headers.get('Retry-After', ''))
        return min(seconds, 30.0) if isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        return None


def _route_for(settings, capability=None):
    if hasattr(settings, 'capability_route'):
        return settings.capability_route(capability)
    from preflight_ai.platform.config import CapabilityRoute

    return CapabilityRoute(
        capability=capability,
        backend='hiagent_workflow',
        model_name=getattr(settings, 'model_name', ''),
        thinking=getattr(settings, 'v07_model_thinking', None),
        workflow_id='',
        api_key=settings.hiagent_api_key.get_secret_value(),
        profile_id='',
        transport_mode=getattr(settings, 'hiagent_transport_mode', 'async'),
        timeout_seconds=None,
    )


def _unconfigured(settings, route=None) -> str | None:
    route = route or _route_for(settings)
    ca = getattr(settings, 'hiagent_ca_file', '')
    user_id = getattr(settings, 'hiagent_user_id', '')
    checks = (
        ('hiagent_base_url', _base(getattr(settings, 'hiagent_base_url', '')) is None),
        ('hiagent_api_key', not re.fullmatch(r'[\x21-\x7e]+', route.api_key)),
        ('hiagent_user_id', not isinstance(user_id, str) or not user_id.strip()),
        ('hiagent_ca_file', bool(ca) and not os.path.isfile(ca)),
        ('v07_model_structure', getattr(settings, 'v07_model_structure', 'auto') in ('json_schema', 'function_calling')),
    )
    return next((name for name, failed in checks if failed), None)


def _detect_error_code(body: dict) -> str | None:
    candidates: list[str] = []
    for key in ('error_code', 'errorCode', 'code'):
        value = body.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    err = body.get('error')
    if isinstance(err, dict):
        for key in ('error_code', 'errorCode', 'code', 'type', 'message'):
            value = err.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)
    elif isinstance(err, str) and err:
        candidates.append(err)
    for key in ('message', 'msg'):
        value = body.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    nodes = body.get('nodes')
    if isinstance(nodes, dict):
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            for key in ('error_code', 'errorCode', 'code', 'message', 'msg'):
                value = node.get(key)
                if isinstance(value, str) and value:
                    candidates.append(value)

    for value in candidates:
        if value in _KNOWN_ERROR_CODES:
            return value
    for value in candidates:
        for known in _KNOWN_ERROR_CODES:
            if known in value:
                return known
    return None


def _raise_for_hiagent_error(error_code: str, *, http_status: int | None = None, retry_after: float | None = None):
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


def _strip_fence(text: str) -> str:
    cleaned = _THINK_BLOCK.sub('', text).strip()
    match = _FENCE.fullmatch(cleaned)
    return match.group(1).strip() if match else cleaned


def _parse_json_dict(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    cleaned = _strip_fence(value)
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned, strict=False)
    except (ValueError, RecursionError):
        return None
    if isinstance(parsed, str):
        nested = _strip_fence(parsed)
        try:
            parsed = json.loads(nested, strict=False)
        except (ValueError, RecursionError):
            return None
    return parsed if isinstance(parsed, dict) else None


def _validate_output(output, schema):
    candidate = _parse_json_dict(output)
    if candidate is None:
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
    try:
        return schema.model_validate(candidate)
    except (ValidationError, TypeError, ValueError):
        pass
    frontier = [candidate]
    for _ in range(2):
        next_frontier = []
        for current in frontier:
            for key in _WRAPPER_KEYS:
                if key in current:
                    unwrapped = _parse_json_dict(current[key])
                    if unwrapped is not None:
                        try:
                            return schema.model_validate(unwrapped)
                        except (ValidationError, TypeError, ValueError):
                            next_frontier.append(unwrapped)
        if not next_frontier:
            break
        frontier = next_frontier
    raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)


def _extract_cost_token(body: dict) -> int | None:
    value = body.get('costToken')
    if type(value) is int:
        return value
    nodes = body.get('nodes')
    if isinstance(nodes, dict):
        totals = [node.get('costToken') for node in nodes.values() if isinstance(node, dict) and type(node.get('costToken')) is int]
        if totals:
            return sum(totals)
    return None


def _extract_cost_ms(body: dict) -> int | None:
    value = body.get('costMs')
    return value if type(value) is int else None


class HiAgentWorkflowClient:
    def __init__(self, settings, *, http_client=None, observer=None):
        self.settings = settings
        self.http = http_client
        self.observer = observer
        self.lock = Lock()

    def close(self):
        if self.http is not None:
            self.http.close()

    def _http(self, budget: _Budget | None = None) -> httpx.Client:
        if self.http is not None:
            return self.http
        budget = budget or _Budget(self.settings.model_timeout_seconds)
        with _take(self.lock, budget):
            if self.http is None:
                ca = self.settings.hiagent_ca_file
                try:
                    verify = ssl.create_default_context(cafile=ca) if ca else True
                except OSError:
                    log.warning('hiagent_not_configured field=hiagent_ca_file')
                    raise ExecutionError('MODEL_NOT_CONFIGURED') from None
                self.http = httpx.Client(verify=verify, trust_env=False, follow_redirects=False)
            return self.http

    def _send(self, path: str, budget: _Budget, body: dict, *, route) -> httpx.Response:
        budget.remaining()
        field = _unconfigured(self.settings, route)
        if field:
            log.warning('hiagent_not_configured field=%s', field)
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        headers = {'Apikey': route.api_key}
        url = _base(self.settings.hiagent_base_url) + path
        try:
            http = self._http(budget)
            return http.request(
                'POST',
                url,
                json=body,
                headers=headers,
                timeout=httpx.Timeout(budget.remaining()),
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

    def _stop_run(self, run_id: str, route) -> None:
        if not run_id:
            return
        base = _base(self.settings.hiagent_base_url)
        if not base or not route.api_key:
            return
        body = {'RunId': run_id, 'UserID': self.settings.hiagent_user_id}
        headers = {'Apikey': route.api_key}
        try:
            http = self._http(_Budget(5.0))
            http.request(
                'POST',
                base + '/stop_run_app_workflow',
                json=body,
                headers=headers,
                timeout=httpx.Timeout(5.0),
                follow_redirects=False,
            )
        except Exception:
            log.warning('hiagent_stop_failed run=%s', run_id if _SAFE_ID.match(run_id) else '-')

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        status = response.status_code
        body = _loads(response.content)
        error_code = _detect_error_code(body) if isinstance(body, dict) else None
        if status in (408, 429) or status >= 500:
            retry_after = _retry_after(response)
            if error_code == 'LLMTimeoutError':
                raise TransportError('MODEL_TIMEOUT')
            raise TransportError('MODEL_UNAVAILABLE', status=status, retry_after=retry_after)
        if not 200 <= status < 300:
            if error_code:
                _raise_for_hiagent_error(error_code, http_status=status)
            if status in (415, 422):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            raise ExecutionError('MODEL_REQUEST_REJECTED')
        if not isinstance(body, dict):
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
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
    ) -> HiAgentWorkflowCompletion:
        route = _route_for(self.settings, capability)
        budget = _Budget(self._effective_timeout(timeout, route))
        return self._run(system_prompt, user_content, budget, output_tokens, route=route, cancel_event=cancel_event)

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

    def _run(
        self,
        system_prompt: str,
        user_content: str,
        budget: _Budget,
        output_tokens: int,
        *,
        route=None,
        cancel_event=None,
    ) -> HiAgentWorkflowCompletion:
        route = route or _route_for(self.settings)
        sizes = len(system_prompt.encode('utf-8')), len(user_content.encode('utf-8'))
        started = perf_counter()
        code, http_status, state, run_id = 'error', '-', '-', ''
        cost_token: int | None = None
        cost_ms: int | None = None

        thinking = route.thinking if route.thinking in ('enabled', 'disabled') else 'disabled'
        input_data = json.dumps(
            {
                'system_prompt': system_prompt,
                'user_content': user_content,
                'capability': route.capability or '',
                'thinking': thinking,
            },
            ensure_ascii=False,
        )
        payload = {
            'UserID': self.settings.hiagent_user_id,
            'NoDebug': bool(self.settings.hiagent_no_debug),
            'InputData': input_data,
        }

        stopped = False
        is_async = route.transport_mode != 'sync'

        def stop_once() -> None:
            nonlocal stopped
            if run_id and not stopped:
                stopped = True
                try:
                    self._stop_run(run_id, route)
                except Exception:
                    safe = run_id if _SAFE_ID.match(run_id) else '-'
                    log.warning('hiagent_stop_failed run=%s', safe)

        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CallCancelled

            if route.transport_mode == 'sync':
                response = self._send('/sync_run_app_workflow', budget, payload, route=route)
                http_status = response.status_code
                body = self._json(response)
                run_id = body.get('runId') if isinstance(body.get('runId'), str) else ''
                state = body.get('status') if isinstance(body.get('status'), str) else '-'
                cost_token = _extract_cost_token(body)
                cost_ms = _extract_cost_ms(body)
                if cancel_event is not None and cancel_event.is_set():
                    stop_once()
                    raise CallCancelled
                completion = self._handle_terminal(body, run_id, budget)
            else:
                response = self._send('/run_app_workflow', budget, payload, route=route)
                http_status = response.status_code
                submit_body = self._json(response)
                submitted_id = submit_body.get('runId')
                if not isinstance(submitted_id, str) or not submitted_id:
                    error_code = _detect_error_code(submit_body)
                    if error_code:
                        _raise_for_hiagent_error(error_code, http_status=http_status)
                    raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
                run_id = submitted_id
                poll_interval = float(self.settings.hiagent_poll_interval_seconds)
                transient_backoff = 0.5
                poll_body = {'RunID': run_id, 'UserID': self.settings.hiagent_user_id}

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        stop_once()
                        raise CallCancelled
                    try:
                        poll_response = self._send('/query_run_app_process', budget, poll_body, route=route)
                        http_status = poll_response.status_code
                        body = self._json(poll_response)
                    except TransportError as exc:
                        rem = budget.deadline - monotonic()
                        if rem <= 0:
                            raise exc from None
                        retry_after = getattr(exc, 'retry_after', None)
                        wait_s = min(transient_backoff, 4.0)
                        if retry_after is not None:
                            wait_s = min(max(wait_s, retry_after), 4.0)
                        delay = min(wait_s, rem)
                        if cancel_event is not None:
                            if cancel_event.wait(delay):
                                stop_once()
                                raise CallCancelled
                        else:
                            sleep(delay)
                        if budget.deadline - monotonic() <= 0:
                            raise exc from None
                        transient_backoff = min(transient_backoff * 2.0, 4.0)
                        continue
                    transient_backoff = 0.5
                    state = body.get('status') if isinstance(body.get('status'), str) else '-'
                    cost_token = _extract_cost_token(body)
                    cost_ms = _extract_cost_ms(body)
                    if state in _TERMINAL_STATUSES:
                        completion = self._handle_terminal(body, run_id, budget)
                        break
                    if state not in _PENDING_STATUSES:
                        error_code = _detect_error_code(body)
                        if error_code:
                            _raise_for_hiagent_error(error_code, http_status=http_status)
                        raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
                    if cancel_event is not None and cancel_event.is_set():
                        stop_once()
                        raise CallCancelled
                    delay = min(poll_interval, budget.remaining())
                    if cancel_event is not None:
                        if cancel_event.wait(delay):
                            stop_once()
                            raise CallCancelled
                    else:
                        sleep(delay)
                    poll_interval = min(poll_interval * 1.5, 3.0)

            code = 'ok'
            return completion
        except CallCancelled:
            code = 'CANCELLED'
            stop_once()
            raise
        except ExecutionError as exc:
            code = exc.code
            if is_async:
                stop_once()
            raise
        except BaseException:
            if is_async:
                stop_once()
            raise
        finally:
            elapsed_ms = round((perf_counter() - started) * 1000, 1)
            safe_run = run_id if _SAFE_ID.match(run_id) else '-'
            self._emit_telemetry(
                {
                    'backend': 'hiagent_workflow',
                    'task_id': model_task.get(),
                    'capability': route.capability,
                    'mode': route.transport_mode,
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
                route.transport_mode,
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


class HiAgentStructuredModel:
    def __init__(self, settings, *, http_client=None, observer=None):
        self.settings = settings
        self.observer = observer
        self.client = HiAgentWorkflowClient(settings, http_client=http_client, observer=observer)
        self.method = None
        self.probed_routes: set[tuple[str, str]] = set()
        self.lock = Lock()

    def close(self):
        self.client.close()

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

    def _invoke(self, prompt, payload, schema, budget: _Budget, output_tokens: int, *, route=None, cancel_event=None):
        (_, system), (_, human) = StructuredModel.messages(prompt, payload, schema, 'json_mode')
        completion = self.client._run(system, human, budget, output_tokens, route=route, cancel_event=cancel_event)
        result = _validate_output(completion.output, schema)
        budget.remaining()
        return result

    def probe(self, timeout: float, *, capability: str | None = None):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        return self._probe(budget, route=route)

    def _probe(self, budget: _Budget, *, route=None):
        route = route or _route_for(self.settings)
        route_key = self._route_key(route)
        budget.remaining()
        if self._is_probed(route):
            return PROBE_METHOD
        with _take(self.lock, budget):
            if not self._is_probed(route):
                self._invoke(
                    '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                    {'sample': '合成'},
                    ProbeResult,
                    budget,
                    512,
                    route=route,
                )
                self.probed_routes.add(route_key)
                self.method = PROBE_METHOD
            return PROBE_METHOD

    def __call__(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        route = _route_for(self.settings, capability)
        budget = _Budget(self.client._effective_timeout(timeout, route))
        if not self._is_probed(route):
            self._probe(budget, route=route)
        return self._invoke(prompt, payload, schema, budget, output_tokens, route=route, cancel_event=cancel_event)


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
