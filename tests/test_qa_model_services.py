import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from sqlalchemy import select

from preflight_ai.app.qa_worker import _embeddings, _reranker, main
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_embedding import EmbeddingError
from preflight_ai.platform.qa_index_store import IndexStore, versions
from preflight_ai.platform.qa_rerank import Reranker, RerankError
from test_qa_knowledge import Provider, parse


@pytest.fixture
def service(monkeypatch):
    """Loopback embedding and rerank API. A refusing proxy proves that clients ignore proxy variables."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, self.headers['Authorization'], body))
            if body['model'] == 'redirect':
                self.send_response(307)
                self.send_header('Location', '/moved' + self.path)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if self.path.endswith('/embeddings'):
                size = 3 if body['model'] == 'fixed-size' else body.get('dimensions', 3)
                reply = {'object': 'list', 'model': body['model'], 'usage': {'prompt_tokens': 1, 'total_tokens': 1},
                         'data': [{'object': 'embedding', 'index': i, 'embedding': [1.0] * size}
                                  for i in range(len(body['input']))]}
            else:
                reply = {'id': 'rerank-test', 'results': [{'index': i, 'relevance_score': 1 / (i + 1)}
                                                          for i in reversed(range(len(body['documents'])))]}
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        monkeypatch.setenv(name, 'http://127.0.0.1:9')
    monkeypatch.delenv('NO_PROXY', raising=False)
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1', requests
    finally:
        server.shutdown()
        server.server_close()


def settings(**values):
    return Settings(_env_file=None, **values)


def test_http_services_skip_proxies_and_bind_the_vector_size(service):
    base, requests = service
    configured = settings(qa_embedding_base_url=base, qa_embedding_name='embed-model', qa_embedding_api_key='e-key',
                          qa_embedding_dimensions=4, qa_rerank_base_url=base, qa_rerank_name='rerank-model',
                          qa_rerank_api_key='r-key')
    embed, embedding_id = _embeddings(configured)
    assert embedding_id == base + '|embed-model|4'
    assert embed(['甲', '乙']) == [[1.0] * 4] * 2
    reranker = _reranker(configured)
    try:
        assert reranker('问题', ['甲', '乙', '丙']) == [1.0, 0.5, 1 / 3]
    finally:
        reranker.close()
    (embed_path, embed_auth, embed_body), (rerank_path, rerank_auth, rerank_body) = requests
    assert (embed_path, embed_auth, embed_body['model'], embed_body['dimensions'], embed_body['input']) == (
        '/v1/embeddings', 'Bearer e-key', 'embed-model', 4, ['甲', '乙'])
    assert embed_body['encoding_format'] == 'float'
    assert (rerank_path, rerank_auth) == ('/v1/rerank', 'Bearer r-key')
    assert rerank_body == {'model': 'rerank-model', 'query': '问题', 'documents': ['甲', '乙', '丙'],
                           'top_n': 3, 'return_documents': False}

    unsized, legacy_id = _embeddings(settings(qa_embedding_base_url=base, qa_embedding_name='fixed-size',
                                              qa_embedding_api_key='e-key'))
    assert legacy_id == base + '|fixed-size' and unsized(['甲']) == [[1.0] * 3]
    oversized, _ = _embeddings(settings(qa_embedding_base_url=base, qa_embedding_name='fixed-size',
                                        qa_embedding_api_key='e-key', qa_embedding_dimensions=4))
    with pytest.raises(ValueError, match='QA_EMBEDDING_DIMENSIONS'):
        oversized(['甲'])


def test_model_services_do_not_follow_redirects(service):
    base, requests = service
    embed, _ = _embeddings(settings(qa_embedding_base_url=base, qa_embedding_name='redirect',
                                    qa_embedding_api_key='e-key'))
    with pytest.raises(EmbeddingError):
        embed(['甲'])
    reranker = Reranker(base, 'redirect', 'r-key', timeout=5)
    try:
        with pytest.raises(RerankError):
            reranker('问题', ['甲', '乙'])
    finally:
        reranker.close()
    assert [path for path, _, _ in requests] == ['/v1/embeddings', '/v1/rerank']


@pytest.mark.parametrize('values', [{'qa_rerank_base_url': 'http://rerank.test'}, {'qa_rerank_api_key': 'key'},
                                    {'qa_rerank_base_url': 'http://rerank.test', 'qa_rerank_name': 'model'}])
def test_partial_rerank_settings_are_rejected(values):
    assert _reranker(settings()) is None
    with pytest.raises(ValueError, match='QA_RERANK_'):
        _reranker(settings(**values))


@pytest.mark.parametrize('status, results', [
    (500, []),
    (200, []),
    (200, [{'index': 0, 'relevance_score': 0.5}, {'index': 0, 'relevance_score': 0.4}]),
    (200, [{'index': 0, 'relevance_score': 0.5}, {'index': 2, 'relevance_score': 0.4}]),
    (200, [{'index': 0, 'relevance_score': 0.5}, {'index': True, 'relevance_score': 0.4}]),
    (200, [{'index': 0, 'relevance_score': 0.5}, {'index': 1, 'relevance_score': float('nan')}]),
    (200, [{'index': 0, 'relevance_score': 0.5}, {'index': 1}]),
])
def test_reranker_rejects_failed_incomplete_or_ambiguous_scores(status, results):
    def handler(request):
        return httpx.Response(status, content=json.dumps({'results': results}).encode())

    reranker = Reranker('http://rerank.test/v1', 'model', 'key', timeout=5, transport=httpx.MockTransport(handler))
    with pytest.raises(RerankError):
        reranker('query', ['a', 'b'])
    reranker.close()


def test_reranker_pads_missing_items_with_zero_for_partial_provider_results():
    def handler(request):
        return httpx.Response(200, content=json.dumps({'results': [{'index': 0, 'relevance_score': 0.5}]}).encode())

    reranker = Reranker('http://rerank.test/v1', 'model', 'key', timeout=5, transport=httpx.MockTransport(handler))
    try:
        assert reranker('query', ['a', 'b']) == [0.5, 0.0]
    finally:
        reranker.close()


def test_backfill_command_adds_vectors_through_the_configured_service(service, tmp_path, monkeypatch, capsys):
    base, requests = service
    database = 'sqlite:///' + (tmp_path / 'qa.db').as_posix()
    monkeypatch.chdir(tmp_path)
    for name, value in [('QA_DATABASE_URL', database), ('QA_EMBEDDING_BASE_URL', base),
                        ('QA_EMBEDDING_NAME', 'embed-model'), ('QA_EMBEDDING_API_KEY', 'e-key'),
                        ('QA_EMBEDDING_DIMENSIONS', '4')]:
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    main()
    store = IndexStore(database)
    provider = Provider()
    lexical = Knowledge(store, provider=provider, parser=parse)
    lexical.submit('guide', 'v1', provider.publish('alpha\nbeta'))
    assert lexical.once()
    store.close()

    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--backfill-embeddings'])
    main()
    assert json.loads(capsys.readouterr().out) == {'embedded': 1, 'skipped': 0, 'failed': []}
    assert [body['input'] for path, _, body in requests] == [['[文档: guide.txt]\nalpha', '[文档: guide.txt]\nbeta']]
    store = IndexStore(database)
    with store.engine.connect() as conn:
        assert tuple(conn.execute(select(versions.c.embedding_id, versions.c.dimensions)).one()) == (
            base + '|embed-model|4', 4)
    store.close()
