import json

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, StructuredModel, fit_input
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
    runtime = TaskRuntime(None, {'plan': {'limits': limits}}, None, None)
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
