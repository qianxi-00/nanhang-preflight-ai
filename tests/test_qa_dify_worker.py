import json
import socket
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from preflight_ai.app import qa_worker
from preflight_ai.app.v07_api import create_app
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_turn_store import TurnStore
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, create_structured_model
from test_dify_model import configured, envelope, gateway, posts
from test_qa_turns import EVIDENCE, Knowledge, snapshot


SESSION = 'c2dabdf0-42fb-4e77-8edf-31100da5d800'
FAQ = {'faq_id': 'faq-demo', 'version': 'v1', 'question': '在哪里查看合成演示手册？',
       'answer': '请在资料页打开合成演示手册。'}


@pytest.fixture(autouse=True)
def isolate_worker(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)

    def unexpected_network(*args, **kwargs):
        pytest.fail('QA tests must use MockTransport instead of a real service.')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', unexpected_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', unexpected_network)
    monkeypatch.setattr(socket, 'create_connection', unexpected_network)
    monkeypatch.setattr(socket, 'getaddrinfo', unexpected_network)


def worker_settings(tmp_path, **overrides):
    values = {
        'qa_database_url': 'sqlite:///' + (tmp_path / 'qa.db').as_posix(),
        'qa_provider_base_url': 'http://business.example.test:8081',
        'qa_provider_token': 'synthetic-provider',
        'qa_file_origin': 'http://files.example.test:8080',
        'qa_docreader_address': 'docreader.example.test:50051',
        'qa_docreader_engine': 'synthetic',
        'model_base_url': '', 'model_api_key': '',
    }
    return configured(**{**values, **overrides})


def prepare_worker(monkeypatch, settings, http, *, http_client_factory=None):
    monkeypatch.setattr(qa_worker, 'Settings', lambda: settings)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    qa_worker.main()
    monkeypatch.setattr(sys, 'argv', ['qa_worker'])

    def model_factory(settings):
        if settings.model_backend == 'dify_workflow':
            return create_structured_model(settings, http_client=http)
        return create_structured_model(settings, http_client_factory=http_client_factory)

    monkeypatch.setattr(qa_worker, 'create_structured_model', model_factory)
    closed = []
    monkeypatch.setattr(qa_worker, 'DocReader', lambda *args, **kwargs: SimpleNamespace(
        close=lambda: closed.append('reader')))
    monkeypatch.setattr(qa_worker.signal, 'signal', lambda *args: None)
    return closed


def publish_faq(turns):
    turns.sync_item(FAQ | {'operation': 'create'})
    turns.sync_item({'faq_id': FAQ['faq_id'], 'version': 'v2', 'operation': 'enable'})
    turns.store.complete_faq_sync()


def ask(turns, request_id, question):
    turns.submit({'session_id': SESSION, 'request_id': request_id, 'question': question})
    assert turns.once() is True
    return turns.events(SESSION, request_id)


def test_worker_selects_dify_without_openai_base_or_key(tmp_path, monkeypatch):
    settings = worker_settings(tmp_path)
    sent, http = gateway(envelope(), envelope(text='{"faq_id":"faq-demo"}'))
    closed = prepare_worker(monkeypatch, settings, http)

    def serve(stop, *, turns, knowledge, poll_seconds, turn_threads):
        assert sent == []
        assert turn_threads == settings.qa_turn_concurrency
        publish_faq(turns)
        assert ask(turns, 'exact-faq', FAQ['question'])[-1][1]['status'] == 'faq_answered'
        assert sent == []
        frames = ask(turns, 'synthetic-faq', '合成演示手册怎么查看？')
        assert frames == [
            ('progress', {'stage': 'faq_match'}),
            ('delta', {'text': FAQ['answer']}),
            ('done', {'request_id': 'synthetic-faq', 'status': 'faq_answered', 'answer': FAQ['answer'],
                      'sources': [{'type': 'faq', 'faq_id': 'faq-demo', 'version': 'v1'}], 'uncovered': []}),
        ]

    monkeypatch.setattr(qa_worker, 'serve', serve)
    try:
        qa_worker.main()
    finally:
        was_closed = http.is_closed
        http.close()
    assert was_closed
    assert closed == ['reader']
    assert [body['inputs']['output_tokens'] for body in posts(sent)] == [512, settings.v07_model_output_tokens]


def test_worker_rejects_incomplete_dify_embeddings_without_contacting_a_service(tmp_path, monkeypatch):
    settings = worker_settings(tmp_path, qa_embedding_name='synthetic-embedding')
    sent, http = gateway()
    prepare_worker(monkeypatch, settings, http)
    monkeypatch.setattr(qa_worker, 'serve', lambda *args, **kwargs: pytest.fail('Unsupported worker started.'))
    try:
        with pytest.raises(ValueError, match='QA_EMBEDDING_API_KEY is required'):
            qa_worker.main()
        assert sent == []
        assert settings.qa_embedding_name == 'synthetic-embedding'
    finally:
        http.close()


@pytest.mark.parametrize('missing', ['dify_base_url', 'dify_api_key', 'dify_workflow_id', 'dify_profile_id'])
def test_worker_requires_dify_configuration_before_serving(tmp_path, monkeypatch, capsys, missing):
    settings = worker_settings(tmp_path, **{missing: ''})
    sent, http = gateway()
    prepare_worker(monkeypatch, settings, http)
    started = []
    monkeypatch.setattr(qa_worker, 'serve', lambda *args, **kwargs: started.append(True))
    try:
        with pytest.raises(SystemExit) as caught:
            qa_worker.main()
        assert caught.value.code == 2
        assert missing.upper() in capsys.readouterr().err
        assert started == []
        assert sent == []
    finally:
        http.close()


@pytest.mark.parametrize(('backend', 'missing'), [
    ('dify_workflow', 'model_name'), ('dify_workflow', 'qa_provider_token'),
    ('openai', 'model_name'), ('openai', 'model_base_url'), ('openai', 'qa_provider_token'),
])
def test_worker_keeps_required_model_identity_and_provider_credential(tmp_path, monkeypatch, backend, missing):
    values = {'model_backend': backend, 'model_base_url': 'https://openai.example.test/v1', missing: ''}
    settings = worker_settings(tmp_path, **values)
    sent, http = gateway()
    prepare_worker(monkeypatch, settings, http)
    started = []
    monkeypatch.setattr(qa_worker, 'serve', lambda *args, **kwargs: started.append(True))
    try:
        with pytest.raises(SystemExit) as caught:
            qa_worker.main()
        assert caught.value.code == 2
        assert started == []
        assert sent == []
    finally:
        http.close()


@pytest.mark.parametrize('serve_failure', [False, True], ids=['normal-stop', 'serve-error'])
def test_dify_worker_closes_resources_on_stop_or_error(tmp_path, monkeypatch, serve_failure):
    settings = worker_settings(tmp_path)
    sent, http = gateway()
    closed = prepare_worker(monkeypatch, settings, http)
    provider_close = qa_worker.QaProvider.close
    index_close = qa_worker.IndexStore.close
    turn_close = qa_worker.TurnStore.close

    def close_provider(provider):
        provider_close(provider)
        assert provider.client.is_closed
        closed.append('provider')

    def close_index(store):
        index_close(store)
        closed.append('index')

    def close_turn(store):
        turn_close(store)
        closed.append('turn')

    def serve(*args, **kwargs):
        if serve_failure:
            raise RuntimeError('synthetic serve failure')

    monkeypatch.setattr(qa_worker.QaProvider, 'close', close_provider)
    monkeypatch.setattr(qa_worker.IndexStore, 'close', close_index)
    monkeypatch.setattr(qa_worker.TurnStore, 'close', close_turn)
    monkeypatch.setattr(qa_worker, 'serve', serve)
    try:
        if serve_failure:
            with pytest.raises(RuntimeError, match='synthetic serve failure'):
                qa_worker.main()
        else:
            qa_worker.main()
        assert http.is_closed
        assert closed == ['reader', 'provider', 'index', 'turn']
        assert sent == []
    finally:
        http.close()


@pytest.fixture
def turn_store(tmp_path):
    store = TurnStore('sqlite:///' + (tmp_path / 'turns.db').as_posix(), initialize=True)
    try:
        yield store
    finally:
        store.close()


def test_dify_preserves_document_answers_followup_rewrite_and_http_sse_replay(tmp_path, turn_store):
    settings = worker_settings(tmp_path, database_url='sqlite:///' + (tmp_path / 'sop.db').as_posix(),
                               qa_enabled=True, qa_service_token='synthetic-ingress',
                               model_timeout_seconds=3, v07_model_output_tokens=1024)
    answer = {'paragraphs': [{'text': '进入演示记录页即可查看。', 'citations': [
        {'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'},
    ]}], 'uncovered': []}
    sent, http = gateway(envelope(), envelope(text=json.dumps(answer, ensure_ascii=False)),
                         envelope(text='{"query":"演示记录查看方法"}'),
                         envelope(text=json.dumps(answer, ensure_ascii=False)))
    model = create_structured_model(settings, http_client=http)
    knowledge = Knowledge(scope='synthetic-scope', evidence=[EVIDENCE])
    turns = Turns(turn_store, knowledge=knowledge, model=qa_worker._model_adapter(model, settings))
    try:
        turns.refresh_faq(snapshot())
        first = ask(turns, 'document-1', '怎么查看演示记录？')
        followup = ask(turns, 'document-2', '这份记录怎么查看？')
        expected = {
            'status': 'supported', 'answer': '进入演示记录页即可查看。[1]', 'uncovered': [],
            'sources': [{'type': 'document', 'document_id': 'doc-demo', 'version': 'v1',
                         'title': '演示手册.pdf', 'format': 'pdf', 'quote': EVIDENCE['quote'],
                         'preview_url': 'https://files.example.com/qa/v1.pdf?signature=synthetic-test',
                         'page': 2, 'section': '演示记录'}],
        }
        assert first[-1] == ('done', expected | {'request_id': 'document-1'})
        assert followup[-1] == ('done', expected | {'request_id': 'document-2'})
        assert [name for name, _ in followup] == ['progress', 'progress', 'progress', 'delta', 'done']
        with TestClient(create_app(settings, qa=(turns, knowledge))) as client:
            body = {'session_id': SESSION, 'request_id': 'document-1', 'question': '怎么查看演示记录？'}
            reply = client.post('/api/v1/qa/ask', headers={'Authorization': 'Bearer synthetic-ingress'}, json=body)
            assert reply.status_code == 200
            assert reply.headers['content-type'].startswith('text/event-stream')
            assert reply.headers['cache-control'] == 'no-store'
            frames = []
            for block in reply.text.strip().split('\n\n'):
                name, data = block.splitlines()
                frames.append((name.removeprefix('event: '), json.loads(data.removeprefix('data: '))))
            assert frames == first
        bodies = posts(sent)
        assert [json.loads(body['inputs']['user_content']) for body in bodies] == [
            {'sample': '合成'},
            {'question': '怎么查看演示记录？', 'history': [],
             'evidence': [{'chunk_id': 'chunk-01', 'quote': '进入演示\n记录页即可查看。其余是其他内容。'}]},
            {'question': '这份记录怎么查看？', 'history': [
                {'question': '怎么查看演示记录？', 'answer': '进入演示记录页即可查看。'}]},
            {'question': '这份记录怎么查看？', 'history': [
                {'question': '怎么查看演示记录？', 'answer': '进入演示记录页即可查看。'}],
             'evidence': [{'chunk_id': 'chunk-01', 'quote': '进入演示\n记录页即可查看。其余是其他内容。'}]},
        ]
        assert [body['inputs']['output_tokens'] for body in bodies] == [512, 1024, 1024, 1024]
        for request in sent:
            phases = request.extensions['timeout']
            assert set(phases) == {'connect', 'read', 'write', 'pool'}
            assert len(set(phases.values())) == 1 and 0 < phases['read'] <= 3
        assert [(request.method, request.url.path) for request in sent[:2]] == [
            ('GET', '/v1/info'), ('GET', '/v1/parameters'),
        ]
        assert len(sent) == 6
    finally:
        model.close()
    assert http.is_closed


@pytest.mark.parametrize(('operation', 'error'), [
    ('faq_match', 'FAQ_MATCH_FAILED'), ('rewrite', 'RETRIEVAL_FAILED'), ('answer', 'GENERATION_FAILED'),
])
@pytest.mark.parametrize('phase', ['probe', 'business'])
@pytest.mark.parametrize('failure', [
    httpx.ReadTimeout('synthetic timeout'), httpx.Response(403), httpx.Response(503),
    envelope(text='not JSON'), envelope(text='{"unexpected":true}'), envelope(finish_reason='length'),
], ids=['timeout', 'rejected', 'unavailable', 'invalid-json', 'invalid-schema', 'output-limit'])
def test_dify_qa_failures_finish_once_without_retry_or_backend_fallback(
        tmp_path, turn_store, operation, error, phase, failure):
    settings = worker_settings(
        tmp_path,
        model_base_url='https://unused-openai.example.test/v1',
        model_api_key='synthetic-unused',
        v07_model_retries=0 if phase == 'probe' else 5,
        qa_model_retries=0,
    )
    outcomes = [failure] if phase == 'probe' else [envelope(), failure]
    sent, http = gateway(*outcomes)
    model = create_structured_model(settings, http_client=http)
    turns = Turns(turn_store, knowledge=Knowledge(scope='synthetic-scope', evidence=[EVIDENCE]),
                  model=qa_worker._model_adapter(model, settings), model_retries=0)
    try:
        turns.refresh_faq(snapshot(FAQ) if operation in ('faq_match', 'rewrite') else snapshot())
        if operation == 'rewrite':
            assert ask(turns, 'seed-history', FAQ['question'])[-1][1]['status'] == 'faq_answered'
            assert sent == []
            turns.refresh_faq(snapshot(etag='"synthetic-empty"'))
        question = '这份记录怎么查看？' if operation == 'rewrite' else '合成演示手册怎么查看？'
        frames = ask(turns, 'synthetic-failure', question)
        assert frames[-1] == ('done', {
            'request_id': 'synthetic-failure', 'status': 'failed', 'answer': '知识问答暂不可用，请稍后重试。',
            'sources': [], 'uncovered': [],
            'error': {'code': error, 'message': {
                'FAQ_MATCH_FAILED': '标准问答匹配失败，请稍后重试。',
                'RETRIEVAL_FAILED': '文档检索失败，请稍后重试。',
                'GENERATION_FAILED': '答案生成失败，请稍后重试。',
            }[error]},
        })
        assert not any(name == 'delta' for name, _ in frames)
        assert turns.once() is False
        assert ask_replay(turns, 'synthetic-failure', question) == frames
        assert len(posts(sent)) == (1 if phase == 'probe' else 2)
        assert len(sent) == (3 if phase == 'probe' else 4)
    finally:
        model.close()
    assert http.is_closed


def ask_replay(turns, request_id, question):
    turns.submit({'session_id': SESSION, 'request_id': request_id, 'question': question})
    assert turns.once() is False
    return turns.events(SESSION, request_id)


@pytest.mark.parametrize('operation', ['faq_match', 'rewrite', 'answer'])
def test_qa_input_budget_prevents_even_the_first_dify_probe(tmp_path, operation):
    settings = worker_settings(tmp_path, v07_model_context_tokens=2048)
    sent, http = gateway()
    model = create_structured_model(settings, http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            qa_worker._model_adapter(model, settings)(operation, {'question': '合成' * 2000}, ProbeResult)
        assert caught.value.code == 'INPUT_BUDGET_EXCEEDED'
        assert sent == []
    finally:
        model.close()


@pytest.mark.parametrize('embedding_enabled', [False, True], ids=['lexical', 'embedding'])
def test_openai_worker_preserves_unauthenticated_model_and_optional_embeddings(tmp_path, monkeypatch, embedding_enabled):
    settings = worker_settings(
        tmp_path, model_backend='openai', model_base_url='https://openai.example.test/v1',
        v07_model_structure='json_mode', dify_base_url='', dify_api_key='', dify_workflow_id='', dify_profile_id='',
        qa_embedding_name='synthetic-embedding' if embedding_enabled else '',
        qa_embedding_base_url='https://embedding.example.test/v1' if embedding_enabled else '',
        qa_embedding_api_key='synthetic-embedding-key' if embedding_enabled else '',
    )
    sent = []

    def handler(request):
        sent.append(request)
        body = json.loads(request.content)
        if request.url.host == 'embedding.example.test':
            assert request.url.path == '/v1/embeddings'
            assert body['model'] == 'synthetic-embedding'
            assert body['input'] == ['合成检索问题']
            return httpx.Response(200, json={'object': 'list', 'model': 'synthetic-embedding',
                                           'data': [{'object': 'embedding', 'index': 0, 'embedding': [0.6, 0.8]}],
                                           'usage': {'prompt_tokens': 4, 'total_tokens': 4}})
        assert str(request.url) == 'https://openai.example.test/v1/chat/completions'
        assert 'authorization' not in request.headers
        payload = json.loads(body['messages'][1]['content'])
        text = '{"items":[{"status":"ok","quote":"合成"}]}' if 'sample' in payload else '{"faq_id":"faq-demo"}'
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'synthetic-model',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': text}}],
        })

    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, trust_env=False)
    async_clients = []

    def http_client_factory():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        async_clients.append(client)
        return client

    embeddings = qa_worker.OpenAIEmbeddings

    def configured_embeddings(**kwargs):
        kwargs.pop('http_client').close()
        return embeddings(**kwargs, http_client=http)

    monkeypatch.setattr(qa_worker, 'OpenAIEmbeddings', configured_embeddings)
    prepare_worker(monkeypatch, settings, http, http_client_factory=http_client_factory)

    def serve(stop, *, turns, knowledge, poll_seconds, turn_threads):
        assert sent == []
        assert turn_threads == settings.qa_turn_concurrency
        if embedding_enabled:
            assert knowledge.embed(['合成检索问题']) == [[0.6, 0.8]]
            assert knowledge.embedding_id == 'https://embedding.example.test/v1|synthetic-embedding'
        else:
            assert knowledge.embed is None
            assert knowledge.embedding_id == 'lexical'
        publish_faq(turns)
        assert ask(turns, 'synthetic-openai', '合成演示手册怎么查看？')[-1][1]['answer'] == FAQ['answer']

    monkeypatch.setattr(qa_worker, 'serve', serve)
    try:
        qa_worker.main()
        assert len(async_clients) == 2 and all(client.is_closed for client in async_clients)
        assert len(sent) == (3 if embedding_enabled else 2)
    finally:
        http.close()
