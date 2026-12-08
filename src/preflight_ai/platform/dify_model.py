import json
import logging
import os
import re
import ssl
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from time import monotonic, perf_counter
from typing import Protocol

from preflight_ai.platform.retry import RetryPolicy, is_retryable_model_error, run_with_retry
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, ProbeResult, StructuredModel, TransportError
import httpx


log = logging.getLogger('preflight.dify')
CONTRACT_VERSION = 'nanhang-model-v1'
PROBE_METHOD = 'workflow_json'
_INPUTS = {'system_prompt': 'paragraph', 'user_content': 'paragraph', 'output_tokens': 'number'}
_STATUSES = ('scheduled', 'running', 'succeeded', 'failed', 'stopped', 'partial-succeeded', 'paused')
_TOKENS = ('prompt_tokens', 'completion_tokens', 'total_tokens')
_FENCE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.S)


@dataclass(frozen=True)
class WorkflowCompletion:
    text: str
    finish_reason: str
    usage: dict | None
    workflow_id: str
    workflow_run_id: str
    task_id: str


class WorkflowAdapter(Protocol):
    """Platform-agnostic workflow invocation interface for Dify or compatible orchestrators."""

    def close(self) -> None: ...

    def check_app(self, timeout: float, *, capability: str | None = None) -> None: ...

    def run(
        self,
        system_prompt: str,
        user_content: str,
        *,
        timeout: float,
        output_tokens: int,
        capability: str | None = None,
        cancel_event=None,
    ) -> WorkflowCompletion: ...


class _Budget:
    def __init__(self, timeout):
        self.deadline = monotonic() + timeout

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TransportError('MODEL_TIMEOUT')
        return remaining


@contextmanager
def _take(lock, budget):
    if not lock.acquire(timeout=budget.remaining()):
        raise TransportError('MODEL_TIMEOUT')
    try:
        budget.remaining()
        yield
    finally:
        lock.release()


def _base(value):
    # Paths are appended as text, so reject anything that could move them into a query, fragment or other host.
    try:
        url = httpx.URL(value)
        valid = (url.scheme in ('http', 'https') and url.host and (url.port is None or 0 < url.port < 65536)
                 and not re.search(r'[?#@\\\s]', value) and url.path.rstrip('/').endswith('/v1'))
    except (httpx.InvalidURL, ValueError):
        valid = False
    return value.rstrip('/') if valid else None


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _text(value):
    return value if isinstance(value, str) else ''


def _route_for(settings, capability=None):
    if hasattr(settings, 'capability_route'):
        return settings.capability_route(capability)
    from preflight_ai.platform.config import CapabilityRoute
    if capability == 'sop_final_review':
        workflow_id = getattr(settings, 'sop_final_review_workflow_id', '') or settings.dify_workflow_id
        secret = getattr(settings, 'sop_final_review_api_key', None)
        api_key = (secret.get_secret_value() if secret else '') or settings.dify_api_key.get_secret_value()
        profile_id = getattr(settings, 'sop_final_review_profile_id', '') or settings.dify_profile_id
        model_name = getattr(settings, 'sop_final_review_model_name', '') or settings.model_name
        thinking = getattr(settings, 'sop_final_review_thinking', None)
        if thinking is None:
            thinking = settings.v07_model_thinking
        return CapabilityRoute(
            capability=capability, backend='dify_workflow', model_name=model_name,
            thinking=thinking, workflow_id=workflow_id, api_key=api_key, profile_id=profile_id,
            transport_mode=getattr(settings, 'dify_transport_mode', 'blocking'),
        )
    return CapabilityRoute(
        capability=capability, backend='dify_workflow', model_name=settings.model_name,
        thinking=settings.v07_model_thinking, workflow_id=settings.dify_workflow_id,
        api_key=settings.dify_api_key.get_secret_value(), profile_id=settings.dify_profile_id,
        transport_mode=getattr(settings, 'dify_transport_mode', 'blocking'),
    )


def _unconfigured(settings, route=None):
    route = route or _route_for(settings)
    profile, ca = route.profile_id, settings.dify_ca_file
    checks = (
        ('dify_base_url', _base(settings.dify_base_url) is None),
        ('dify_api_key', not re.fullmatch(r'[\x21-\x7e]+', route.api_key)),
        ('dify_workflow_id', not _canonical_uuid(route.workflow_id)),
        ('dify_profile_id', not profile or profile.startswith('__')),
        ('dify_ca_file', bool(ca) and not os.path.isfile(ca)),
        ('v07_model_structure', settings.v07_model_structure in ('json_schema', 'function_calling')),
    )
    return next((name for name, failed in checks if failed), None)


def _loads(content):
    try:
        return json.loads(content)
    except (ValueError, RecursionError):
        return None


def _form_fits(form, context):
    if not isinstance(form, list):
        return False
    seen = set()
    for item in form:
        if not isinstance(item, dict) or len(item) != 1 or not isinstance(next(iter(item.values())), dict):
            return False
        (control, field), = item.items()
        name, limit = field.get('variable'), field.get('max_length')
        if not isinstance(name, str):
            return False
        if name not in _INPUTS:
            if field.get('required'):
                return False
            continue
        if name in seen or control != _INPUTS[name] or field.get('required') is not True:
            return False
        if control == 'paragraph' and limit and not (type(limit) is int and limit >= context):
            return False
        seen.add(name)
    return len(seen) == len(_INPUTS)


class DifyWorkflowClient:
    def __init__(self, settings, *, http_client=None):
        self.settings = settings
        self.http = http_client
        self.lock = Lock()

    def close(self):
        if self.http is not None:
            self.http.close()

    def _http(self, budget=None):
        # Built lazily so that a missing CA file is reported as configuration, not raised by the constructor.
        if self.http is not None:
            return self.http
        budget = budget or _Budget(self.settings.model_timeout_seconds)
        with _take(self.lock, budget):
            if self.http is None:
                ca = self.settings.dify_ca_file
                try:
                    verify = ssl.create_default_context(cafile=ca) if ca else True
                except OSError:
                    log.warning('dify_not_configured field=dify_ca_file')
                    raise ExecutionError('MODEL_NOT_CONFIGURED') from None
                self.http = httpx.Client(verify=verify, trust_env=False, follow_redirects=False)
            return self.http

    def _send(self, method, path, budget, body=None, *, route=None):
        budget.remaining()
        route = route or _route_for(self.settings)
        field = _unconfigured(self.settings, route)
        if field:
            log.warning('dify_not_configured field=%s', field)
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        headers = {'Authorization': 'Bearer ' + route.api_key}
        try:
            http = self._http(budget)
            return http.request(method, _base(self.settings.dify_base_url) + path, json=body, headers=headers,
                                timeout=httpx.Timeout(budget.remaining()), follow_redirects=False)
        except httpx.TimeoutException:
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

    def _send_stream(self, path, budget, body, *, route, cancel_event=None):
        budget.remaining()
        field = _unconfigured(self.settings, route)
        if field:
            log.warning('dify_not_configured field=%s', field)
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        headers = {'Authorization': 'Bearer ' + route.api_key}
        try:
            http = self._http(budget)
            with http.stream('POST', _base(self.settings.dify_base_url) + path, json=body, headers=headers,
                             timeout=httpx.Timeout(budget.remaining()), follow_redirects=False) as response:
                status = response.status_code
                ctype = (response.headers.get('content-type') or '').lower()
                if not 200 <= status < 300 or 'text/event-stream' not in ctype:
                    response.read()
                    return status, self._json(response)
                finished = None
                for raw_line in response.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        raise CallCancelled
                    budget.remaining()
                    line = raw_line.strip()
                    if not line or not line.startswith('data:'):
                        continue
                    payload = _loads(line[5:].strip())
                    if not isinstance(payload, dict):
                        continue
                    event = payload.get('event')
                    if event == 'error':
                        raise ExecutionError('MODEL_REQUEST_REJECTED')
                    if event == 'workflow_finished':
                        finished = payload
                        break
                if finished is None:
                    raise TransportError('MODEL_UNAVAILABLE')
                return status, finished
        except httpx.TimeoutException:
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

    @staticmethod
    def _json(response):
        status = response.status_code
        if status in (408, 429) or status >= 500:
            try:
                seconds = float(response.headers.get('Retry-After', ''))
                retry_after = min(seconds, 30) if isfinite(seconds) and seconds >= 0 else None
            except ValueError:
                retry_after = None
            raise TransportError('MODEL_UNAVAILABLE', status=status, retry_after=retry_after)
        error = _loads(response.content) if status == 400 else None
        if status in (415, 422) or (isinstance(error, dict) and error.get('code') == 'invalid_param'):
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        if not 200 <= status < 300:
            raise ExecutionError('MODEL_REQUEST_REJECTED')
        body = _loads(response.content)
        if not isinstance(body, dict):
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        return body

    def check_app(self, timeout, *, capability=None):
        return self._check_app(_Budget(timeout), route=_route_for(self.settings, capability))

    def _check_app(self, budget, *, route=None):
        route = route or _route_for(self.settings)
        if self._json(self._send('GET', '/info', budget, route=route)).get('mode') != 'workflow':
            log.warning('dify_app_incompatible check=mode')
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        form = self._json(self._send('GET', '/parameters', budget, route=route)).get('user_input_form')
        if not _form_fits(form, self.settings.v07_model_context_tokens):
            log.warning('dify_app_incompatible check=user_input_form')
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        budget.remaining()

    def run(self, system_prompt, user_content, *, timeout, output_tokens, capability=None, cancel_event=None):
        route = _route_for(self.settings, capability)
        return self._run(system_prompt, user_content, _Budget(timeout), output_tokens,
                         route=route, cancel_event=cancel_event)

    def _run(self, system_prompt, user_content, budget, output_tokens, *, route=None, cancel_event=None):
        route = route or _route_for(self.settings)
        sizes = len(system_prompt.encode('utf-8')), len(user_content.encode('utf-8'))
        started, code, http_status, state, run_id, usage = perf_counter(), 'error', '-', '-', None, None
        payload = {
            'inputs': {'system_prompt': system_prompt, 'user_content': user_content, 'output_tokens': int(output_tokens)},
            'response_mode': route.transport_mode,
            'user': self.settings.dify_user,
        }
        path = f'/workflows/{route.workflow_id}/run'
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CallCancelled
            if route.transport_mode == 'streaming':
                http_status, body = self._send_stream(path, budget, payload, route=route, cancel_event=cancel_event)
            else:
                response = self._send('POST', path, budget, payload, route=route)
                http_status = response.status_code
                body = self._json(response)
            run_id, data = body.get('workflow_run_id'), body.get('data')
            if not isinstance(data, dict):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            state = data.get('status')
            if state in ('failed', 'stopped', 'partial-succeeded', 'paused'):
                raise ExecutionError('MODEL_REQUEST_REJECTED')
            if state != 'succeeded':
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            if not (isinstance(data.get('workflow_id'), str) and isinstance(data.get('outputs'), dict)):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            outputs = data['outputs']
            if (data['workflow_id'] != route.workflow_id
                    or outputs.get('contract_version') != CONTRACT_VERSION
                    or outputs.get('profile_id') != route.profile_id):
                raise ExecutionError('MODEL_CONFIGURATION_CHANGED', retryable=True)
            usage = outputs.get('usage') if isinstance(outputs.get('usage'), dict) else None
            actual = usage.get('completion_tokens') if usage else None
            if type(actual) is int and actual > output_tokens:
                log.warning('dify_output_cap_exceeded requested=%d actual=%d', output_tokens, actual)
            reason = outputs.get('finish_reason')
            if reason == 'length':
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
            if reason == 'content_filter':
                raise ExecutionError('MODEL_REQUEST_REJECTED')
            if reason != 'stop' or not isinstance(outputs.get('text'), str):
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            budget.remaining()
            code = 'ok'
            return WorkflowCompletion(outputs['text'], 'stop', usage, data['workflow_id'],
                                      _text(run_id), _text(body.get('task_id')))
        except CallCancelled:
            code = 'CANCELLED'
            raise
        except ExecutionError as exc:
            code = exc.code
            raise
        finally:
            # Only fixed vocabularies and counts: run status, prompts, outputs and data.error stay out of logs.
            tokens = '/'.join(str(usage[k]) if type(usage.get(k)) is int else '-' for k in _TOKENS) if usage else '-'
            log.info(
                'dify_run capability=%s mode=%s code=%s http=%s run=%s status=%s elapsed=%.2f '
                'input_bytes=%d+%d output_cap=%s tokens=%s',
                route.capability or '-', route.transport_mode, code, http_status,
                run_id if _canonical_uuid(run_id) else '-', state if state in _STATUSES else '-',
                perf_counter() - started, *sizes, output_tokens, tokens,
            )


class DifyStructuredModel:
    def __init__(self, settings, *, http_client=None):
        self.settings = settings
        self.client = DifyWorkflowClient(settings, http_client=http_client)
        self.method = None
        self.probed_routes: set[tuple[str, str]] = set()
        self.lock = Lock()

    def close(self):
        self.client.close()

    def _invoke(self, prompt, payload, schema, budget, output_tokens, *, route=None, cancel_event=None):
        (_, system), (_, human) = StructuredModel.messages(prompt, payload, schema, 'json_mode')
        text = self.client._run(system, human, budget, output_tokens, route=route, cancel_event=cancel_event).text.strip()
        fenced = _FENCE.fullmatch(text)
        try:
            value = json.loads(fenced.group(1) if fenced else text, strict=False)
            if not isinstance(value, dict):
                raise TypeError
            result = schema.model_validate(value)
        except (TypeError, ValueError, RecursionError):
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True) from None
        budget.remaining()
        return result

    def _probe_retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            max_retries=min(3, max(0, int(getattr(self.settings, 'v07_model_retries', 3)))),
            base_delay=0.3,
            max_delay=4.0,
            min_remaining_seconds=0.5,
        )

    def probe(self, timeout, *, capability=None, cancel_event=None):
        route = _route_for(self.settings, capability)
        budget = _Budget(timeout)
        return run_with_retry(
            lambda: self._probe(budget, route=route, cancel_event=cancel_event),
            policy=self._probe_retry_policy(),
            is_retryable=lambda exc: (
                is_retryable_model_error(exc, include_invalid_output=True)
                and getattr(exc, 'code', None) != 'MODEL_CONFIGURATION_CHANGED'
            ),
            remaining_fn=lambda: max(0.0, budget.deadline - monotonic()),
            cancel_event=cancel_event,
            on_retry=lambda attempt, delay, exc: log.warning(
                'dify_probe_retry capability=%s attempt=%d delay=%.2f code=%s',
                route.capability or '-',
                attempt,
                delay,
                getattr(exc, 'code', type(exc).__name__),
            ),
        )

    def _is_probed(self, route):
        route_key = (route.workflow_id, route.profile_id)
        if route_key in self.probed_routes:
            return True
        default_route = _route_for(self.settings)
        return self.method is not None and route_key == (default_route.workflow_id, default_route.profile_id)

    def _probe(self, budget, *, route=None, cancel_event=None):
        route = route or _route_for(self.settings)
        route_key = (route.workflow_id, route.profile_id)
        if cancel_event is not None and cancel_event.is_set():
            raise CallCancelled
        budget.remaining()
        if self._is_probed(route):
            return PROBE_METHOD
        with _take(self.lock, budget):
            if not self._is_probed(route):
                if cancel_event is not None and cancel_event.is_set():
                    raise CallCancelled
                self.client._check_app(budget, route=route)
                self._invoke('结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                             {'sample': '合成'}, ProbeResult, budget, 512, route=route, cancel_event=cancel_event)
                self.probed_routes.add(route_key)
                self.method = PROBE_METHOD
            return PROBE_METHOD

    def __call__(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        budget = _Budget(timeout)
        route = _route_for(self.settings, capability)
        if not self._is_probed(route):
            self._probe(budget, route=route, cancel_event=cancel_event)
        return self._invoke(prompt, payload, schema, budget, output_tokens, route=route, cancel_event=cancel_event)


def binding(settings):
    # _base() returns None for a URL that fails the configuration check, so userinfo or a query never gets frozen.
    result = {
        'backend': 'dify_workflow',
        'base': _base(settings.dify_base_url),
        'workflow_id': settings.dify_workflow_id,
        'profile_id': settings.dify_profile_id,
        'contract': CONTRACT_VERSION,
    }
    routes = settings.configured_workflow_routes() if hasattr(settings, 'configured_workflow_routes') else {}
    if routes:
        result['routes'] = routes
    return result
