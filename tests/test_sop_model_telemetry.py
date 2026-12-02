import logging

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, StructuredModel
from test_sop_v07_model import isolate_http_environment


@pytest.mark.parametrize('content', ['{"items":[]}', 'PRIVATE_INVALID_OUTPUT'])
def test_model_call_logs_real_usage_even_when_parsing_fails(caplog, content):
    def receive(request):
        return httpx.Response(200, json=dict(
            id='synthetic', model='synthetic',
            usage=dict(prompt_tokens=11, completion_tokens=5, total_tokens=16),
            choices=[dict(index=0, finish_reason='stop', message=dict(role='assistant', content=content))],
        ))

    settings = Settings(_env_file=None, model_base_url='https://model.test/v1', model_name='synthetic',
                        v07_model_structure='json_mode')
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(receive)))
    try:
        model.method = 'json_mode'
        with caplog.at_level(logging.INFO, logger='sop.v07.model'):
            if content.startswith('{'):
                assert model('test', 'PRIVATE_PROMPT', {}, ProbeResult, timeout=3, output_tokens=256).items == []
            else:
                with pytest.raises(ExecutionError):
                    model('test', 'PRIVATE_PROMPT', {}, ProbeResult, timeout=3, output_tokens=256)
    finally:
        model.close()
    assert 'input_tokens=11' in caplog.text and 'output_tokens=5' in caplog.text
    assert 'status=200' in caplog.text and 'duration_ms=' in caplog.text
    assert 'PRIVATE_PROMPT' not in caplog.text and 'PRIVATE_INVALID_OUTPUT' not in caplog.text


def test_gateway_400_logs_diagnostic_fields_without_error_message(caplog):
    def receive(request):
        return httpx.Response(400, json={'error': dict(type='invalid_request_error', code='context_length_exceeded',
                                                     param='messages', message='PRIVATE_TRANSCRIPT')})

    settings = Settings(_env_file=None, model_base_url='https://model.test/v1', model_name='synthetic',
                        v07_model_structure='json_mode')
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(receive)))
    try:
        model.method = 'json_mode'
        with pytest.raises(ExecutionError) as error:
            model('test', 'PRIVATE_PROMPT', {}, ProbeResult, timeout=3, output_tokens=256)
    finally:
        model.close()
    assert error.value.code == 'MODEL_STRUCTURE_UNSUPPORTED'
    assert 'context_length_exceeded' in caplog.text and 'messages' in caplog.text
    assert 'PRIVATE_TRANSCRIPT' not in caplog.text and 'PRIVATE_PROMPT' not in caplog.text


@pytest.mark.parametrize('method', ['json_mode', 'json_schema'])
def test_output_limit_keeps_the_completion_usage(caplog, method):
    def receive(request):
        return httpx.Response(200, json=dict(
            id='synthetic', model='synthetic', usage=dict(prompt_tokens=11, completion_tokens=5, total_tokens=16),
            choices=[dict(index=0, finish_reason='length', message=dict(role='assistant', content='{"items":[]}-PRIVATE'))],
        ))

    settings = Settings(_env_file=None, model_base_url='https://model.test/v1', model_name='synthetic',
                        v07_model_structure=method)
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(receive)))
    try:
        model.method = method
        with caplog.at_level(logging.INFO, logger='sop.v07.model'), pytest.raises(ExecutionError) as error:
            model('test', 'PRIVATE_PROMPT', {}, ProbeResult, timeout=3, output_tokens=256)
    finally:
        model.close()
    assert error.value.code == 'MODEL_OUTPUT_LIMIT'
    assert 'status=200' in caplog.text and 'input_tokens=11' in caplog.text and 'output_tokens=5' in caplog.text
    assert 'PRIVATE' not in caplog.text
