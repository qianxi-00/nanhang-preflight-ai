from collections import Counter
from contextlib import contextmanager
import json
import sys

import httpx
import pytest

from evals.qa import live_smoke
from preflight_ai.app import qa_worker
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.sop_v07_model import create_structured_model
from test_qa_knowledge import Provider
from test_qa_model_services import service
from test_qa_turns import SESSION


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    request = httpx.HTTPTransport.handle_request

    def loopback_only(transport, message):
        assert message.url.host in ('127.0.0.1', '::1'), 'A protocol test attempted an external request'
        return request(transport, message)

    async def no_external_async(*args, **kwargs):
        pytest.fail('Text requests must use the synthetic protocol transport')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', loopback_only)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', no_external_async)


def worker_settings(tmp_path, **overrides):
    defaults = {
        '_env_file': None,
        'database_url': 'sqlite:///' + (tmp_path / 'sop.db').as_posix(),
        'qa_database_url': 'sqlite:///' + (tmp_path / 'qa.db').as_posix(),
        'qa_provider_base_url': 'https://business.example.test',
        'qa_provider_token': 'provider-token',
        'qa_file_origin': 'https://files.example.test',
        'model_backend': 'hiagent_workflow',
        'hiagent_base_url': 'https://hiagent.example.test/api/proxy/api/v1',
        'hiagent_api_key': 'hi-test-key',
        'hiagent_transport_mode': 'sync',
        'model_name': 'synthetic-model',
    }
    return Settings(**(defaults | overrides))


def retrieval_settings(tmp_path, service, backend, embedding, rerank):
    base, _ = service
    return worker_settings(
        tmp_path,
        model_backend=backend,
        model_base_url='https://openai.example.test/v1' if backend == 'openai' else '',
        v07_model_structure='json_mode',
        model_timeout_seconds=5,
        qa_embedding_base_url=base if embedding else '',
        qa_embedding_name='embed-model' if embedding else '',
        qa_embedding_api_key='e-key' if embedding else '',
        qa_embedding_dimensions=4,
        qa_rerank_base_url=base if rerank else '',
        qa_rerank_name='rerank-model' if rerank else '',
        qa_rerank_api_key='r-key' if rerank else '',
    )


def ask(turns, request_id, question, session_id=SESSION):
    turns.submit({'session_id': session_id, 'request_id': request_id, 'question': question})
    assert turns.once() is True
    return turns.events(session_id, request_id)


def ask_replay(turns, request_id, question, session_id=SESSION):
    turns.submit({'session_id': session_id, 'request_id': request_id, 'question': question})
    return turns.events(session_id, request_id)


def prepare_worker(monkeypatch, settings):
    monkeypatch.setattr(qa_worker, 'Settings', lambda: settings)
    monkeypatch.setattr(qa_worker.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    qa_worker.main()
    monkeypatch.setattr(sys, 'argv', ['qa_worker'])


@contextmanager
def text_protocol(settings):
    sent = []
    async_clients = []
    models = []

    def handler(request):
        sent.append(request)
        if settings.model_backend == 'hiagent_workflow':
            assert request.url.path.endswith('/sync_run_app_workflow')
            assert request.headers['apikey'] == settings.hiagent_api_key.get_secret_value()
            req_body = json.loads(request.content)
            input_data = json.loads(req_body['InputData'])
            payload = json.loads(input_data['user_content'])
        else:
            assert str(request.url) == 'https://openai.example.test/v1/chat/completions'
            assert 'authorization' not in request.headers
            body = json.loads(request.content)
            assert body['model'] == settings.model_name
            payload = json.loads(body['messages'][1]['content'])
        if 'sample' in payload:
            reply = {'items': [{'status': 'ok', 'quote': '合成'}]}
        elif 'candidates' in payload:
            reply = {'faq_id': None}
        elif 'evidence' not in payload:
            reply = {'query': payload['question']}
        elif '火星' in payload['question']:
            reply = {'paragraphs': [], 'uncovered': []}
        else:
            evidence = payload['evidence'][0]
            for label, _, _ in live_smoke.TOPICS:
                if label in payload['question']:
                    evidence = next(chunk for chunk in payload['evidence'] if label in chunk['quote'])
                    break
            raw_quote = evidence['quote'].split('\n', 1)[1] if evidence['quote'].startswith('[文档:') and '\n' in evidence['quote'] else evidence['quote']
            reply = {'paragraphs': [{'text': raw_quote, 'citations': [{'chunk_id': evidence['chunk_id'], 'quote': raw_quote}]}], 'uncovered': []}
        text = json.dumps(reply, ensure_ascii=False)
        if settings.model_backend == 'hiagent_workflow':
            return httpx.Response(200, json={'runId': f'sync-{len(sent)}', 'status': 'success', 'output': text, 'costMs': 5})
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'synthetic-model',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': text}}],
        })

    def async_client():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        async_clients.append(client)
        return client

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        def factory(config):
            if config.model_backend == 'hiagent_workflow':
                model = create_structured_model(config, http_client=client)
            else:
                model = create_structured_model(config, http_client_factory=async_client)
            models.append(model)
            return model

        yield factory, sent, client, async_client
        assert models
        assert all(c.is_closed for c in async_clients)
        if settings.model_backend == 'openai':
            assert all(model.closed for model in models)


def exercise_worker(monkeypatch, settings, protocol):
    factory, sent, _client, _async_client = protocol
    prepare_worker(monkeypatch, settings)
    monkeypatch.setattr(qa_worker, 'create_structured_model', factory)
    provider = Provider()
    monkeypatch.setattr(provider, 'close', lambda: None, raising=False)
    monkeypatch.setattr(qa_worker, 'QaProvider', lambda settings: provider)
    monkeypatch.setattr(qa_worker, 'DocReader', lambda *args, **kwargs: DocReader(None))
    result = {}

    def serve(stop, *, turns, knowledge, poll_seconds, turn_threads):
        assert sent == []
        assert turn_threads == settings.qa_turn_concurrency
        turns.store.complete_faq_sync()
        knowledge.submit('guide', 'v1', provider.publish(
            '# Alpha\nchecklist alpha\n\n# Beta\nchecklist beta', name='guide.md'))
        assert knowledge.once()
        result['backlog'] = knowledge.store.embedding_backlog_count(knowledge.embedding_id)
        result['frames'] = ask(turns, 'protocol-answer', 'checklist')
        assert result['frames'][-1][1]['status'] == 'supported'
        assert result['frames'][-1][1]['sources'][0]['document_id'] == 'guide'
        assert 'checklist' in result['frames'][-1][1]['sources'][0]['quote']
        before = len(sent)
        assert ask_replay(turns, 'protocol-answer', 'checklist') == result['frames']
        assert len(sent) == before

    monkeypatch.setattr(qa_worker, 'serve', serve)
    qa_worker.main()
    # OpenAI runs 1 lazy probe + 1 answer POST (2 POSTs); HiAgent v2.0.0 skips lazy probe (1 POST).
    expected_posts = 1 if settings.model_backend == 'hiagent_workflow' else 2
    assert len([request for request in sent if request.method == 'POST']) == expected_posts
    return result


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
@pytest.mark.parametrize(('embedding', 'rerank'), [(False, False), (True, False), (False, True), (True, True)],
                         ids=['lexical', 'embedding', 'rerank', 'embedding-rerank'])
def test_worker_routes_independent_text_embedding_and_rerank_protocols(tmp_path, monkeypatch, service,
                                                                     backend, embedding, rerank):
    settings = retrieval_settings(tmp_path, service, backend, embedding, rerank)
    with text_protocol(settings) as protocol:
        result = exercise_worker(monkeypatch, settings, protocol)
    _, requests = service
    counts = Counter(path for path, _, _ in requests)
    assert counts == Counter({'/v1/embeddings': 2 if embedding else 0, '/v1/rerank': 1 if rerank else 0})
    assert result['backlog'] == (0 if embedding else 1)
    for path, authorization, body in requests:
        if path.endswith('/embeddings'):
            assert authorization == 'Bearer e-key' and body['model'] == 'embed-model'
            assert body['dimensions'] == 4
            assert body['encoding_format'] == 'float'
        else:
            assert authorization == 'Bearer r-key' and body['model'] == 'rerank-model'
            assert len(body['documents']) == 2 and body['top_n'] == 2 and body['return_documents'] is False


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
@pytest.mark.parametrize('fault', ['dimensions', 'embedding-redirect', 'rerank-redirect'])
def test_worker_optional_service_failures_preserve_lexical_answers_without_retry(
        tmp_path, monkeypatch, service, backend, fault):
    settings = retrieval_settings(tmp_path, service, backend, True, True)
    updates = {'qa_embedding_name': 'fixed-size'} if fault == 'dimensions' else {
        'qa_embedding_name' if fault == 'embedding-redirect' else 'qa_rerank_name': 'redirect',
    }
    settings = settings.model_copy(update=updates)
    with text_protocol(settings) as protocol:
        result = exercise_worker(monkeypatch, settings, protocol)
    counts = Counter(path for path, _, _ in service[1])
    assert counts == {'/v1/embeddings': 2 if fault == 'rerank-redirect' else 1, '/v1/rerank': 1}
    assert result['backlog'] == (0 if fault == 'rerank-redirect' else 1)


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
def test_live_smoke_defaults_to_one_turn_loop(tmp_path, monkeypatch, capsys, backend):
    settings = worker_settings(tmp_path, model_backend=backend)
    observed = []

    @contextmanager
    def database():
        yield settings.qa_database_url

    def exercise(config, *, parallel):
        observed.append((config.model_backend, parallel))
        return {'result': 'passed'}

    monkeypatch.setattr(sys, 'argv', ['live_smoke'])
    monkeypatch.setattr(live_smoke, 'Settings', lambda **kwargs: settings)
    monkeypatch.setattr(live_smoke, 'database', database)
    monkeypatch.setattr(live_smoke, 'exercise', exercise)
    live_smoke.main()
    assert observed == [(backend, 1)]
    assert json.loads(capsys.readouterr().out) == {'result': 'passed'}


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
@pytest.mark.parametrize(('embedding', 'rerank'), [(False, False), (True, False), (False, True), (True, True)],
                         ids=['lexical', 'embedding', 'rerank', 'embedding-rerank'])
def test_live_smoke_retains_checks_for_each_configured_optional_service(tmp_path, monkeypatch, service,
                                                                     backend, embedding, rerank):
    settings = retrieval_settings(tmp_path, service, backend, embedding, rerank)
    with text_protocol(settings) as protocol:
        monkeypatch.setattr(live_smoke, 'create_structured_model', protocol[0], raising=False)
        result = live_smoke.exercise(settings, parallel=1)
    assert result['result'] == 'passed' and result['worker_turn_loops'] == 1
    assert result['downloads'] == 2 and result['callbacks'] == 4
    assert result['successful_calls']['chat'] > 0
    assert (result['successful_calls'].get('embedding', 0) > 0) is embedding
    assert (result['successful_calls'].get('rerank', 0) > 0) is rerank
    assert ('backfill-idempotence' in result['checks']) is embedding
    assert (result['backfill'] is not None) is embedding
    assert {'FAQ', 'verbatim-citations', 'unsupported', 'rename', 'replace', 'disable', 'delete',
            'persisted-replay'}.issubset(result['checks'])


@pytest.mark.parametrize('backend', ['openai', 'hiagent_workflow'])
@pytest.mark.parametrize('failed_service', ['embedding', 'rerank'])
def test_live_smoke_does_not_pass_when_a_configured_optional_service_fails(
        tmp_path, monkeypatch, service, backend, failed_service):
    settings = retrieval_settings(tmp_path, service, backend, failed_service == 'embedding',
                                  failed_service == 'rerank')
    updates = {'qa_embedding_name': 'fixed-size'} if failed_service == 'embedding' else {'qa_rerank_name': 'redirect'}
    settings = settings.model_copy(update=updates)
    with text_protocol(settings) as protocol:
        monkeypatch.setattr(live_smoke, 'create_structured_model', protocol[0])
        with pytest.raises(AssertionError):
            live_smoke.exercise(settings)
