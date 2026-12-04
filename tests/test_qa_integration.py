import json
from concurrent.futures import ThreadPoolExecutor
from os import getenv
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from preflight_ai.app.qa_worker import api_services, serve
from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker, init_db
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_provider import QaProvider
from test_qa_weknora_pdf import make_pdf
from test_sop_v07_runtime import BASE, TOKEN, end, ingest, minutes, replay_model, source, start


QA = '/api/v1/qa'
SESSION = 'c2dabdf0-42fb-4e77-8edf-31100da5d800'
FAQ = {'faq_id': 'location', 'version': 'v1', 'question': '从哪里进入演示入口？',
       'answer': '从测试首页进入。', 'keywords': ['演示入口']}
FILE = b'Checklist: sign and retain the verification record.'


def _events(response):
    assert response.status_code == 200, response.text
    frames = []
    for block in response.text.strip().split('\n\n'):
        name, text = block.splitlines()
        frames.append((name.removeprefix('event: '), json.loads(text.removeprefix('data: '))))
    return frames


@pytest.fixture
def integration_db(tmp_path):
    url = getenv('QA_TEST_INDEX_DATABASE_URL')
    if not url:
        yield f'sqlite:///{(tmp_path / "integrated.db").as_posix()}'
        return
    schema = f'qa_http_test_{uuid4().hex}'
    admin = create_engine(url, hide_parameters=True)
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        yield make_url(url).update_query_dict({'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    finally:
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


@pytest.mark.parametrize(('fmt', 'scheme'), [
    ('txt', 'https'),
    ('txt', 'http'),
    pytest.param('pdf', 'http', marks=pytest.mark.skipif(
        not getenv('QA_TEST_DOCREADER_ADDRESS'), reason='QA_TEST_DOCREADER_ADDRESS selects real PDF integration')),
])
def test_registered_qa_worker_and_sop_minute_worker_use_same_http_app(integration_db, fmt, scheme):
    is_pdf = fmt == 'pdf'
    quote = '• Record the voltage.\n• Retain the signed receipt.' if is_pdf else 'sign and retain the verification record.'
    question = 'Record the voltage' if is_pdf else 'verification record'
    original = make_pdf(('Checklist:', *quote.splitlines())) if is_pdf else FILE
    settings = Settings(
        _env_file=None, database_url=integration_db,
        service_token=TOKEN['Authorization'].removeprefix('Bearer '), qa_enabled=True,
        qa_service_token='qa-demo', qa_provider_token='provider-demo', qa_poll_seconds=0.01,
        qa_turn_timeout_seconds=5, qa_provider_base_url=f'{scheme}://business.example:8081',
        qa_file_origin=f'{scheme}://files.example:8080',
    )
    calls = []

    def business(req):
        calls.append((req.method, req.url.path, req.content))
        assert req.url.scheme == scheme
        if req.url.host == 'files.example':
            assert req.url.port == 8080 and 'authorization' not in req.headers
            return httpx.Response(200, content=original)
        assert (req.url.host, req.url.port) == ('business.example', 8081)
        assert req.headers['Authorization'] == 'Bearer provider-demo'
        assert req.method == 'POST' and req.url.path == '/api/v1/qa-provider/document-status'
        return httpx.Response(204)

    def model(operation, payload, schema):
        if operation == 'faq_match':
            return schema(faq_id=None)
        assert operation == 'answer'
        evidence = next(chunk for chunk in payload['evidence'] if quote in chunk['quote'])
        return schema(paragraphs=[{'text': 'Sign and retain the record.', 'citations': [
            {'chunk_id': evidence['chunk_id'], 'quote': quote},
        ]}], uncovered=[])

    qa = {'Authorization': 'Bearer qa-demo'}
    app = create_app(settings)
    init_db(app.state.service.store)
    api_turns, api_knowledge = api_services(settings)
    api_turns.store.initialize()
    api_knowledge.store.initialize()
    worker_turns, worker_knowledge = api_services(settings)
    reader = DocReader(getenv('QA_TEST_DOCREADER_ADDRESS') if is_pdf else '127.0.0.1:1', engine='opendataloader', timeout=30)
    stop = Event()
    try:
        with httpx.Client(transport=httpx.MockTransport(business)) as business_client, \
                TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as runner:
            provider = QaProvider(settings, client=business_client)
            knowledge = Knowledge(worker_knowledge.store, provider=provider, parser=reader)
            turns = Turns(worker_turns.store, knowledge=knowledge, model=model, turn_timeout_seconds=5)
            def push(kind, *items):
                response = client.post(f'{QA}/sync/{kind}', headers=qa, json={'items': items})
                assert response.status_code == 200, response.text
                assert [row['result'] for row in response.json()['items']] == ['ok'] * len(items)

            push('faqs', FAQ | {'operation': 'create'}, {'faq_id': 'location', 'version': 'v2', 'operation': 'enable'})
            turns.store.complete_faq_sync()
            task = runner.submit(serve, stop, turns=turns, knowledge=knowledge, poll_seconds=0.01)
            try:
                assert client.post(QA + '/suggestions', headers=qa, json={'query': '演示入口'}).json()['items'][0]['faq_id'] == 'location'
                def ask(request_id, question):
                    return client.post(QA + '/ask', headers=qa, json={
                        'session_id': SESSION, 'request_id': request_id, 'question': question,
                    })
                assert _events(ask('demo-1', FAQ['question']))[-1][1]['answer'] == FAQ['answer']

                doc = {'document_id': 'checklist'}
                body = doc | {'version': 'v1', 'operation': 'create', 'file_name': f'checklist.{fmt}',
                              'file_url': f'{scheme}://files.example:8080/v1.{fmt}', 'category': '资料'}
                if scheme == 'http':
                    wrong_origin = ['https://files.example:8080', 'http://other.example:8080', 'http://files.example:8081']
                    rejected = client.post(f'{QA}/sync/documents', headers=qa, json={'items': [
                        body | {'file_url': origin + f'/v1.{fmt}'} for origin in wrong_origin
                    ]})
                    assert rejected.status_code == 200
                    assert [row['result'] for row in rejected.json()['items']] == ['error'] * len(wrong_origin)
                    assert calls == []
                push('documents', body, doc | {'operation': 'enable', 'version': 'v2'})
                deadline = monotonic() + (40 if is_pdf else 8)
                while len([m for m, _, _ in calls if m == 'POST']) < 2 and monotonic() < deadline:
                    sleep(0.01)
                callback = [json.loads(content) for method, _, content in calls if method == 'POST']
                assert {notice['status'] for notice in callback} == {'processing', 'completed'}
                assert all(notice['version'] == 'v1' and notice['document_id'] == 'checklist' for notice in callback)
                push('documents', body)
                reply = _events(ask('demo-2', question))
                assert reply[-1][1]['status'] == 'supported'
                citation, = reply[-1][1]['sources']
                expected_quote = quote if is_pdf else FILE.decode()
                assert (citation['version'], citation['title'], citation['quote']) == ('v1', body['file_name'], expected_quote)
                assert citation['preview_url'] == body['file_url']
                if is_pdf:
                    assert citation['page'] == 2
                else:
                    assert (citation['start_line'], citation['end_line']) == (1, 1)
                push('documents', body | {'version': 'v3', 'operation': 'update', 'file_name': f'new-title.{fmt}', 'category': '新分类'})
                renamed, = _events(ask('demo-renamed', question))[-1][1]['sources']
                assert renamed == citation | {'title': f'new-title.{fmt}'}
                assert [path for method, path, _ in calls if method == 'GET'] == [f'/v1.{fmt}']
                push('documents', doc | {'operation': 'disable', 'version': 'v4'})
                assert _events(ask('demo-2', question)) == reply
                assert _events(ask('demo-3', question))[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'

                client.headers.update(TOKEN)
                meeting = 'integrated-sop-demo'
                worker = Worker(client.app.state.service, replay_model)
                assert start(client, meeting).status_code == 201
                assert ingest(client, meeting, [], segments=[source(1, '已确认核对岗位。')]).status_code == 200
                closed = end(client, meeting, 1).json()['task_id']
                assert worker.run_one()
                main = client.get(BASE + '/tasks/' + closed).json()
                assert main['status'] == 'succeeded' and main['result']['coverage_rate'] == 1, main
                generated = minutes(client, meeting, False).json()['task_id']
                assert worker.run_one()
                result = client.get(BASE + '/tasks/' + generated).json()
                assert result['status'] == 'succeeded' and result['result']['minutes']['sections']
            finally:
                stop.set()
                task.result(timeout=5)
    finally:
        reader.close()
        for store in (api_turns.store, api_knowledge.store, worker_turns.store, worker_knowledge.store):
            store.close()
