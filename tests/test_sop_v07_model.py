import json
from contextlib import contextmanager

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, StructuredModel, TransportError, fit_input
from preflight_ai.platform.sop_v07_runtime import TaskRuntime


@pytest.fixture(autouse=True)
def isolate_http_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def test_input_budget_is_independent_from_the_output_cap():
    settings = Settings(_env_file=None)
    assert settings.v07_model_context_tokens == 500_000
    assert settings.v07_model_output_tokens == 64_000
    limits = {'context': settings.v07_model_context_tokens, 'output': settings.v07_model_output_tokens}
    runtime = TaskRuntime(None, {'clock_monotonic': 0, 'claimed_at': 0, 'started_at': 0,
                                'plan': {'limits': limits, 'deadline_seconds': 100}}, None, None)
    overhead = fit_input('', {}, ProbeResult)
    prompt = 'x' * (limits['context'] - overhead)
    assert runtime.fits(prompt, {}, ProbeResult)
    with pytest.raises(ExecutionError) as error:
        runtime.call('test', prompt + 'x', {}, ProbeResult)
    assert error.value.code == 'INPUT_BUDGET_EXCEEDED'


def test_deepseek_json_probe_can_disable_thinking_without_changing_gateway_defaults():
    sent = []

    def transport(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'deepseek-flash',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}',
            }}],
        })

    for mode in ('disabled', None):
        settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='deepseek-flash',
                            model_api_key='synthetic', v07_model_structure='json_mode', v07_model_thinking=mode)
        model = StructuredModel(settings)
        model.http.close()
        model.http = httpx.Client(transport=httpx.MockTransport(transport))
        try:
            assert model.probe(3) == 'json_mode'
            model('test', 'Return JSON', {}, ProbeResult, timeout=3, output_tokens=settings.v07_model_output_tokens)
        finally:
            model.close()
    assert sent[0]['thinking'] == {'type': 'disabled'}
    assert 'thinking' not in sent[2]
    assert sent[1]['max_completion_tokens'] == 64_000
    assert all(request['response_format'] == {'type': 'json_object'} for request in sent)


@pytest.mark.parametrize('method', ['json_schema', 'json_mode'])
def test_output_limit_reports_a_retryable_model_failure(method):
    def transport(request):
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'test-model',
            'choices': [{'index': 0, 'finish_reason': 'length', 'message': {
                'role': 'assistant', 'content': '{"items":[]}',
            }}],
        })

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='test-model',
                        model_api_key='synthetic', v07_model_structure=method)
    model = StructuredModel(settings)
    model.http.close()
    model.http = httpx.Client(transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(ExecutionError) as error:
            model._invoke(method, 'Return JSON', {}, ProbeResult, 3, 256)
    finally:
        model.close()
    assert error.value.code == 'MODEL_OUTPUT_LIMIT'
    assert error.value.retryable


@pytest.mark.parametrize(('status', 'hint', 'expected'), [
    (429, '7', 7.0), (429, '120', 30.0), (503, 'Wed, 21 Oct 2026 07:28:00 GMT', None), (502, None, None),
])
def test_gateway_backpressure_keeps_its_status_and_a_bounded_retry_hint(status, hint, expected):
    def transport(request):
        return httpx.Response(status, headers={'retry-after': hint} if hint else {},
                              json={'error': {'message': 'synthetic'}})

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='test-model',
                        model_api_key='synthetic', v07_model_structure='json_mode')
    model = StructuredModel(settings)
    model.http.close()
    model.http = httpx.Client(transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(TransportError) as error:
            model._invoke('json_mode', 'Return JSON', {}, ProbeResult, 3, 256)
    finally:
        model.close()
    assert (error.value.code, error.value.status, error.value.retry_after) == ('MODEL_UNAVAILABLE', status, expected)


class _CallStore:
    def reserve_call(self, *args):
        return None


class _OpenSlots:
    per_meeting = 1

    @contextmanager
    def take(self, meeting_id, remaining):
        yield


def _runtime(deadline, failures):
    limits = {'context': 500_000, 'output': 256, 'calls': 10, 'tokens': None, 'retries': 4, 'timeout': 5}

    def model(key, prompt, payload, schema, **options):
        if failures:
            raise failures.pop(0)
        return ProbeResult(items=[])

    claim = {'id': 'task-backoff', 'meeting_id': 'backoff', 'clock_monotonic': 0, 'claimed_at': 0, 'started_at': 0,
             'plan': {'limits': limits, 'deadline_seconds': deadline}}
    return TaskRuntime(_CallStore(), claim, _OpenSlots(), model)


@pytest.mark.parametrize(('deadline', 'expected'), [(100, [3.0, 2.0, 4.0, 8.0]), (2.5, [2.5, 2.0, 2.5, 2.5])])
def test_transport_failures_back_off_within_the_task_deadline(monkeypatch, deadline, expected):
    slept = []
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: 0.0)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', slept.append)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.random.uniform', lambda low, high: high)
    failures = [TransportError('MODEL_UNAVAILABLE', status=429, retry_after=3.0), TransportError('MODEL_TIMEOUT'),
                TransportError('MODEL_UNAVAILABLE', status=503), TransportError('MODEL_UNAVAILABLE', status=502)]
    assert _runtime(deadline, failures).call('test', 'Return JSON', {}, ProbeResult) == ProbeResult(items=[])
    assert slept == expected


def test_transport_failures_surface_after_the_last_retry(monkeypatch):
    slept = []
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: 0.0)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', slept.append)
    failures = [TransportError('MODEL_TIMEOUT') for _ in range(5)]
    with pytest.raises(TransportError) as error:
        _runtime(100, failures).call('test', 'Return JSON', {}, ProbeResult)
    assert error.value.code == 'MODEL_TIMEOUT' and len(slept) == 4 and not failures
