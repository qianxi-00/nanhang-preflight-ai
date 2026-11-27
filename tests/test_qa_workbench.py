import json
from contextlib import contextmanager
from socket import socket
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import uvicorn

from tools.qa_workbench.server import create_app


BROWSER = {'X-QA-Workbench': '1'}
QA = '/api/v1/qa'


@contextmanager
def workbench(app):
    with socket() as sock:
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level='warning', ws='none'))
        thread = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(.01)
            assert server.started, 'workbench startup failed'
            with httpx.Client(base_url=f'http://127.0.0.1:{sock.getsockname()[1]}', trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def frames(response):
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/event-stream')
    return [(event.removeprefix('event: '), json.loads(data.removeprefix('data: ')))
            for event, data in (block.splitlines() for block in response.text.strip().split('\n\n'))]


def test_local_demo_uses_qa_contract_and_retains_cited_old_turn():
    with workbench(create_app()) as client:
        assert '智能问答调试台' in client.get('/').text
        def state():
            return client.get('/workbench/state', headers=BROWSER).json()

        def chunks(version, page=1):
            response = client.get('/workbench/chunks', headers=BROWSER, params={'version': version, 'page': page})
            assert response.status_code == 200
            return response.json()

        initial = state()
        assert initial['mode'] == 'demo' and initial['faq']['count'] == 1
        faq, = initial['faq']['items']
        assert faq['question'] == initial['examples']['faq'] and faq['answer'] == '请在资料页打开演示手册。'
        faq_enable = {'faq_id': faq['faq_id'], 'operation': 'enable', 'version': 'v2'}
        faq_receipt = client.post(QA + '/sync/faqs', headers=BROWSER, json={'items': [faq_enable]})
        assert faq_receipt.status_code == 200
        assert faq_receipt.json()['items'] == [initial['faq']['receipt']]
        assert initial['faq']['receipt'] == {'faq_id': faq['faq_id'], 'version': 'v2', 'result': 'ok'}
        faq_body = {'session_id': str(uuid4()), 'request_id': 'qa-faq', 'question': faq['question']}
        faq_done = frames(client.post(QA + '/ask', headers=BROWSER, json=faq_body))[-1][1]
        assert (faq_done['status'], faq_done['answer']) == ('faq_answered', faq['answer'])
        doc = initial['document']
        v1, = doc['versions']
        assert doc['active_version'] == v1['version'] == 'v1'
        assert v1['status'] == 'completed' and v1['availability'] == 'searchable'
        assert v1['callback'] == 'delivered' and v1['chunk_count'] == 1
        path = QA + '/sync/documents'
        identity = {'document_id': doc['document_id']}
        rename = {**identity, 'operation': 'update', 'version': 'v3', 'file_name': '培训资料.txt',
                  'file_url': doc['submission']['file_url'], 'category': '培训'}

        def push(item):
            response = client.post(path, headers=BROWSER, json={'items': [item]})
            assert response.status_code == 200, response.text
            assert response.json() == {'items': [{**identity, 'version': item['version'], 'result': 'ok'}]}

        push({**identity, 'operation': 'enable', 'version': 'v2'})  # Replay the startup receipt.
        assert client.post(path, json={'items': [rename]}).status_code == 403
        assert doc['operation_version'] == 'v2' and doc['enabled']
        assert set(doc['submission']) == {'category', 'file_name', 'file_url'}
        assert doc['submission']['file_url'].endswith('/v1.txt')
        assert client.put(QA + '/documents/demo-handbook/versions/v3', headers=BROWSER).status_code == 404
        old_page = chunks('v1')
        old_chunk, = old_page['items']
        assert old_page['total'] == 1 and chunks('v1', page=2)['items'] == []
        assert old_chunk['chunk_id'] == 'demo-handbook/v1/1' and old_chunk['has_embedding'] is False
        assert old_chunk['locator'] == {'format': 'txt', 'start_line': 1, 'end_line': 3}
        assert client.get('/workbench/chunks', params={'version': 'v1'}).status_code == 403
        assert client.get('/workbench/chunks', headers=BROWSER, params={'version': 'v99'}).status_code == 404

        suggestions = client.post(QA + '/suggestions', headers=BROWSER, json={'query': '演示手册'})
        assert suggestions.status_code == 200 and len(suggestions.json()['items']) == 1
        session = str(uuid4())
        body = {'session_id': session, 'request_id': 'qa-demo-1', 'question': initial['examples']['document']}
        original = frames(client.post(QA + '/ask', headers=BROWSER, json=body))
        assert [payload['stage'] for event, payload in original if event == 'progress'] == [
            'faq_match', 'document_search', 'answer_generation']
        done = original[-1][1]
        assert done['status'] == 'partially_supported' and done['uncovered']
        assert done['answer'] == ''.join(payload['text'] for event, payload in original if event == 'delta')
        source, = done['sources']
        assert (source['format'], source['start_line'], source['end_line']) == ('txt', 1, 3)
        preview = client.get('/workbench/preview.txt')
        assert preview.text.splitlines()[2] == source['quote']
        assert old_chunk['quote'].splitlines()[2] == source['quote']
        assert source['title'] == doc['submission']['file_name']
        push(rename)
        current = state()['document']
        assert current['operation_version'] == 'v3' and current['active_version'] == 'v1'
        assert current['submission'] == {key: rename[key] for key in ('file_url', 'category', 'file_name')}
        renamed = frames(client.post(QA + '/ask', headers=BROWSER, json=dict(body, request_id='qa-renamed')))
        assert renamed[-1][1]['sources'] == [dict(source, title='培训资料.txt')]
        assert frames(client.post(QA + '/ask', headers=BROWSER, json=body)) == original

        push({**identity, 'operation': 'disable', 'version': 'v4'})
        stopped = state()['document']
        assert not stopped['enabled'] and stopped['active_version'] is None
        assert stopped['versions'][0]['availability'] == 'disabled'
        next_turn = dict(body, request_id='qa-disabled')
        assert frames(client.post(QA + '/ask', headers=BROWSER, json=next_turn))[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'
        assert frames(client.post(QA + '/ask', headers=BROWSER, json=body)) == original

        push({**identity, 'operation': 'enable', 'version': 'v5'})
        restored = state()['document']
        assert restored['enabled'] and restored['operation_version'] == 'v5' and restored['active_version'] == 'v1'
        assert [(v['version'], v['availability'], v['callback']) for v in restored['versions']] == [
            ('v1', 'searchable', 'delivered')]
        assert chunks('v1') == old_page
        resumed = frames(client.post(QA + '/ask', headers=BROWSER, json=dict(body, request_id='qa-enabled')))
        assert resumed[-1][1]['sources'] == [dict(source, title='培训资料.txt')]
        assert frames(client.post(QA + '/ask', headers=BROWSER, json=body)) == original


def test_live_relay_forwards_only_qa_calls_and_does_not_expose_service_token():
    checked = []
    raw = b': heartbeat\n\nevent: done\ndata: {"request_id":"case-1"}\n\n'

    def target(request):
        checked.append(request)
        assert request.headers['authorization'] == 'Bearer synthetic-service'
        assert request.url.host == 'qa.test'
        if request.url.path == QA + '/ask':
            assert request.headers['accept'] == 'text/event-stream'
            assert json.loads(request.content) == body
            return httpx.Response(200, content=raw, headers={'Content-Type': 'text/event-stream'})
        assert request.url.path == QA + '/suggestions'
        return httpx.Response(503, json={'code': 'SERVICE_UNAVAILABLE', 'message': '测试暂不可用'})

    body = {'session_id': str(uuid4()), 'request_id': 'case-1', 'question': '合成的问题'}
    app = create_app('https://qa.test', 'synthetic-service', transport=httpx.MockTransport(target))
    with workbench(app) as client:
        live_state = client.get('/workbench/state', headers=BROWSER).json()
        assert live_state == {'mode': 'live', 'target': 'https://qa.test'}
        assert client.get('/workbench/chunks', headers=BROWSER, params={'version': 'v1'}).status_code == 404
        assert client.post(QA + '/ask', headers=BROWSER | {'Origin': 'http://foreign.test'}, json=body).status_code == 403
        assert client.post(QA + '/ask', headers=BROWSER | {'Host': 'foreign.test'}, json=body).status_code == 400
        for resource in ('faqs', 'documents'):
            assert client.post(f'{QA}/sync/{resource}', headers=BROWSER, json={'items': []}).status_code == 404
        assert client.delete(QA + '/documents/example/versions/v1', headers=BROWSER).status_code == 404
        assert not checked
        streamed = client.post(QA + '/ask', headers=BROWSER | {'Authorization': 'Bearer ignored'}, json=body)
        assert streamed.content == raw
        failed = client.post(QA + '/suggestions', headers=BROWSER, json={'query': '测试'})
        assert failed.status_code == 503 and failed.json()['code'] == 'SERVICE_UNAVAILABLE'
        assert len(checked) == 2
