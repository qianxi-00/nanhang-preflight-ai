"""Exercise the local HTTP/worker path with PostgreSQL and approved real models using synthetic data."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
from threading import Event, Lock, Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema
import uvicorn

from preflight_ai.app.qa_worker import _embeddings, _model_adapter, _reranker, api_services, serve
from preflight_ai.app.v07_api import create_app
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_provider import QaProvider
from preflight_ai.platform.sop_v07_model import create_structured_model


FAQ = {'faq_id': 'synthetic-manual', 'operation': 'create', 'version': 'v1',
       'question': '在哪里打开合成演示手册？', 'answer': '在合成训练台的资料页打开。'}
TOPICS = [('蓝签', 'QA-731', 17), ('绿签', 'QA-412', 23), ('紫签', 'QA-863', 31), ('橙签', 'QA-294', 41)]
ORIGINAL = '\n\n'.join(f'# {label}样本\n{label}样本的登记代码为 {code}。登记后由乙岗复核，回执保留 {days} 天。'
                       for label, code, days in TOPICS)
REPLACEMENT = ORIGINAL.replace('QA-731', 'QA-932').replace('17 天', '29 天')


def wait_for(predicate, seconds=90):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if predicate():
            return
        sleep(.05)
    raise AssertionError('The local workflow did not reach the expected state before its deadline')


@contextmanager
def database():
    from os import environ

    target = make_url(environ['QA_TEST_INDEX_DATABASE_URL'])
    if target.get_backend_name() != 'postgresql' or target.host not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('This synthetic check requires an explicitly configured local PostgreSQL test database')
    address = '127.0.0.1' if target.host == 'localhost' else target.host
    target = target.set(drivername='postgresql+psycopg', host=address, port=target.port or 5432).update_query_dict(
        {'hostaddr': address})
    schema = 'qa_live_test_' + uuid4().hex
    admin = create_engine(target.difference_update_query(['options']), hide_parameters=True)
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        yield target.update_query_dict({'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    finally:
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


@contextmanager
def business(token):
    notices = []
    calls = Counter()
    guard = Lock()
    files = {'/v1.md': ORIGINAL.encode(), '/v4.md': REPLACEMENT.encode()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            data = files.get(self.path)
            with guard:
                calls['downloads'] += 1
            self.send_response(200 if data is not None else 404)
            self.send_header('Content-Length', str(len(data or b'')))
            self.end_headers()
            self.wfile.write(data or b'')

        def do_POST(self):
            valid = (self.path == '/api/v1/qa-provider/document-status'
                     and self.headers.get('Authorization') == 'Bearer ' + token)
            payload = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            if valid:
                with guard:
                    notices.append(json.loads(payload))
            self.send_response(204 if valid else 403)
            self.send_header('Content-Length', '0')
            self.end_headers()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', notices, calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@contextmanager
def http_api(app):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
    thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    try:
        wait_for(lambda: server.started, seconds=10)
        yield f'http://127.0.0.1:{port}/api/v1/qa'
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive(), 'The local API did not stop'


def events(response):
    assert response.status_code == 200, f'Unexpected HTTP status: {response.status_code}'
    frames = []
    for block in response.text.replace('\r\n', '\n').split('\n\n'):
        lines = block.splitlines()
        kind = next((line[7:] for line in lines if line.startswith('event: ')), None)
        data = next((line[6:] for line in lines if line.startswith('data: ')), None)
        if kind is not None and data is not None:
            frames.append((kind, json.loads(data)))
    assert frames and frames[-1][0] == 'done'
    return frames


def validate(reply, *, original, version, title, code):
    done = reply[-1][1]
    assert done['status'] == 'supported', done.get('error', done['status'])
    assert done['sources'] and code in done['answer'], 'The expected synthetic code is missing'
    for source in done['sources']:
        assert (source['document_id'], source['version'], source['title']) == ('synthetic-guide', version, title)
        lines = original.splitlines()[source['start_line'] - 1:source['end_line']]
        assert ''.join(source['quote'].split()) in ''.join(''.join(lines).split())
        assert source['preview_url'].endswith('/' + version + '.md')


def exercise(settings, *, parallel=1):
    started = monotonic()
    settings = settings.model_copy(update={
        'qa_enabled': True, 'qa_service_token': SecretStr(secrets.token_urlsafe(24)),
        'qa_provider_token': SecretStr(secrets.token_urlsafe(24)), 'qa_share_sop_ingress_token': False,
        'qa_poll_seconds': .02, 'qa_turn_timeout_seconds': 90, 'qa_lease_seconds': 10,
        'qa_turn_concurrency': parallel,
    })
    with ExitStack() as cleanup:
        origin, notices, business_calls = cleanup.enter_context(business(settings.qa_provider_token.get_secret_value()))
        settings = settings.model_copy(update={'qa_provider_base_url': origin, 'qa_file_origin': origin})
        api_turns, api_knowledge = api_services(settings)
        worker_turns, worker_knowledge = api_services(settings)
        for store in (api_turns.store, api_knowledge.store, worker_turns.store, worker_knowledge.store):
            cleanup.callback(store.close)
        api_turns.store.initialize()
        api_knowledge.store.initialize()
        api_turns.store.complete_faq_sync()
        provider = QaProvider(settings)
        cleanup.callback(provider.close)
        reader = DocReader(None)
        cleanup.callback(reader.close)
        lexical = Knowledge(worker_knowledge.store, provider=provider, parser=reader)
        model = create_structured_model(settings)
        cleanup.callback(model.close)
        embed, embedding_id = _embeddings(settings)
        rerank = _reranker(settings)
        if rerank is not None:
            cleanup.callback(rerank.close)
        counts = Counter()
        active = Counter()
        peak = Counter()
        guard = Lock()

        def counted(operation, function):
            if function is None:
                return None

            def invoke(*args):
                with guard:
                    active[operation] += 1
                    peak[operation] = max(peak[operation], active[operation])
                try:
                    value = function(*args)
                    with guard:
                        counts[operation] += 1
                    return value
                finally:
                    with guard:
                        active[operation] -= 1
            return invoke

        knowledge = Knowledge(worker_knowledge.store, provider=provider, parser=reader,
                              embed=counted('embedding', embed), embedding_id=embedding_id,
                              rerank=counted('rerank', rerank), lease_seconds=settings.qa_lease_seconds)
        turns = Turns(worker_turns.store, knowledge=knowledge,
                      model=counted('chat', _model_adapter(model, settings)),
                      lease_seconds=settings.qa_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds)
        api_url = cleanup.enter_context(http_api(create_app(settings, qa=(api_turns, api_knowledge))))
        client = cleanup.enter_context(httpx.Client(base_url=api_url + '/', trust_env=False, timeout=110,
                                                   headers={'Authorization': 'Bearer ' + settings.qa_service_token.get_secret_value()}))

        def push(kind, *items):
            response = client.post('sync/' + kind, json={'items': list(items)})
            assert response.status_code == 200
            assert [item['result'] for item in response.json()['items']] == ['ok'] * len(items)

        def request(question):
            return {'session_id': str(uuid4()), 'request_id': 'live-' + uuid4().hex, 'question': question}

        def ask(body):
            return events(client.post('ask', json=body))

        push('faqs', FAQ, {'faq_id': FAQ['faq_id'], 'operation': 'enable', 'version': 'v2'})
        document = {'document_id': 'synthetic-guide', 'operation': 'create', 'version': 'v1',
                    'file_name': 'synthetic.md', 'file_url': origin + '/v1.md', 'category': '合成测试'}
        push('documents', document, {'document_id': document['document_id'], 'operation': 'enable', 'version': 'v2'})
        assert lexical.once()
        backfill = None
        if embed is not None:
            assert worker_knowledge.store.embedding_backlog_count(embedding_id) == 1
            backfill = knowledge.backfill_embeddings()
            assert backfill == {'embedded': 1, 'skipped': 0, 'failed': []}
            assert worker_knowledge.store.embedding_backlog_count(embedding_id) == 0
            assert knowledge.backfill_embeddings() == {'embedded': 0, 'skipped': 0, 'failed': []}
        stop = Event()
        runner = cleanup.enter_context(ThreadPoolExecutor(max_workers=1))
        worker = runner.submit(serve, stop, turns=turns, knowledge=knowledge, poll_seconds=.01, turn_threads=parallel)
        cleanup.callback(lambda: worker.result(20))
        cleanup.callback(stop.set)
        wait_for(lambda: {notice['status'] for notice in notices if notice['version'] == 'v1'} == {'processing', 'completed'})
        assert client.post('suggestions', json={'query': '合成演示手册'}).json()['items'][0]['faq_id'] == FAQ['faq_id']
        assert ask(request(FAQ['question']))[-1][1]['status'] == 'faq_answered'
        bodies = [request(f'{label}样本的登记代码是什么？') for label, _, _ in TOPICS]
        batch_started = monotonic()
        with ThreadPoolExecutor(max_workers=parallel) as requests:
            replies = list(requests.map(ask, bodies))
        batch_seconds = monotonic() - batch_started
        for reply, (_, code, _) in zip(replies, TOPICS):
            validate(reply, original=ORIGINAL, version='v1', title='synthetic.md', code=code)
        assert ask(request('合成火星航线的燃料补贴金额是多少？'))[-1][1]['status'] == 'unsupported'
        calls_before = counts.copy()
        push('documents', document | {'operation': 'update', 'version': 'v3', 'file_name': 'renamed.md'})
        assert business_calls['downloads'] == 1
        assert ask(bodies[0]) == replies[0] and counts == calls_before
        validate(ask(request('蓝签样本的登记代码是什么？')), original=ORIGINAL,
                 version='v1', title='renamed.md', code='QA-731')
        push('documents', document | {'operation': 'update', 'version': 'v4', 'file_url': origin + '/v4.md'})
        wait_for(lambda: any(notice['version'] == 'v4' and notice['status'] == 'completed' for notice in notices))
        validate(ask(request('蓝签样本的登记代码是什么？')), original=REPLACEMENT,
                 version='v4', title='synthetic.md', code='QA-932')
        push('documents', {'document_id': document['document_id'], 'operation': 'disable', 'version': 'v5'})
        assert ask(bodies[0]) == replies[0]
        assert ask(request('蓝签样本的登记代码是什么？'))[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'
        push('documents', {'document_id': document['document_id'], 'operation': 'delete', 'version': 'v6'})
        assert ask(bodies[0]) == replies[0]
        assert counts['chat'] > 0
        for operation, enabled in (('embedding', embed is not None), ('rerank', rerank is not None)):
            assert (counts[operation] > 0) is enabled
        return {'result': 'passed', 'kind': 'synthetic-real-model-http', 'model_backend': settings.model_backend,
                'retrieval': {'embedding': embed is not None, 'rerank': rerank is not None},
                'parallel_requests': len(bodies),
                'worker_turn_loops': parallel, 'parallel_seconds': round(batch_seconds, 2),
                'elapsed_seconds': round(monotonic() - started, 2), 'successful_calls': dict(counts),
                'peak_inflight_calls': dict(peak),
                'downloads': business_calls['downloads'], 'callbacks': len(notices), 'backfill': backfill,
                'checks': ['push', 'callback', 'FAQ', *(['backfill-idempotence'] if embed is not None else []),
                           'concurrent-answers' if parallel > 1 else 'serial-answers', 'verbatim-citations',
                           'unsupported', 'rename', 'replace', 'disable', 'delete', 'persisted-replay']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--parallel', type=int, default=1, choices=range(1, 9))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with database() as url:
        settings = Settings(qa_database_url=url, qa_embedding_dimensions=1024)
        result = exercise(settings, parallel=args.parallel)
    encoded = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(encoded + '\n', encoding='utf-8')
    print(encoded)


if __name__ == '__main__':
    main()
