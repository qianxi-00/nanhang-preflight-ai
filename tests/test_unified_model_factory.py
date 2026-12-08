import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import HiAgentStructuredModel
from preflight_ai.platform.sop_v07_model import ProbeResult, StructuredModel, create_structured_model


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
def test_factory_rejects_injections_for_the_other_backend(backend):
    settings = Settings(_env_file=None, model_backend=backend)
    injection = {'http_client': object()} if backend == 'openai' else {'http_client_factory': lambda: None}
    with pytest.raises(ValueError, match='http_client'):
        create_structured_model(settings, **injection)


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
def test_factory_rejects_mutually_exclusive_clients(backend):
    with pytest.raises(ValueError, match='http_client'):
        create_structured_model(
            Settings(_env_file=None, model_backend=backend),
            http_client=object(),
            http_client_factory=lambda: None,
        )


def test_openai_factory_uses_the_async_client_and_closes_each_request():
    clients, sent = [], []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'synthetic',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                'role': 'assistant', 'content': '{"items":[]}',
            }}],
        })

    def factory():
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    settings = Settings(
        _env_file=None,
        model_backend='openai',
        model_base_url='https://model.test/v1',
        model_name='synthetic',
        model_api_key='',
        v07_model_structure='json_mode',
    )
    model = create_structured_model(settings, http_client_factory=factory)
    try:
        assert isinstance(model, StructuredModel)
        assert model('synthetic', 'Return JSON', {}, ProbeResult, timeout=3, output_tokens=256).items == []
    finally:
        model.close()
    assert len(sent) == len(clients) == 2
    assert all(client.is_closed for client in clients)
    assert all(request.url == httpx.URL('https://model.test/v1/chat/completions') for request in sent)


def test_hiagent_factory_preserves_the_sync_client_protocol():
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={
            'runId': 'r-1', 'status': 'success', 'output': '{"items":[]}', 'costToken': 5, 'costMs': 2,
        })

    client = httpx.Client(transport=httpx.MockTransport(respond))
    settings = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_base_url='https://hiagent.test',
        hiagent_api_key='hi-key',
        hiagent_transport_mode='sync',
    )
    model = create_structured_model(settings, http_client=client)
    try:
        assert isinstance(model, HiAgentStructuredModel)
        assert model('synthetic', 'Return JSON', {}, ProbeResult, timeout=3, output_tokens=256).items == []
    finally:
        model.close()
    assert client.is_closed and len(sent) == 1
