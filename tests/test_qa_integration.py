import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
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


def test_registered_qa_worker_and_sop_minute_worker_use_same_http_app(integration_db):
    settings = Settings(
        _env_file=None, database_url=integration_db,
        service_token=TOKEN['Authorization'].removeprefix('Bearer '), qa_enabled=True,
        qa_service_token='qa-demo', qa_provider_token='provider-demo', qa_poll_seconds=0.01,
        qa_turn_timeout_seconds=5, qa_provider_base_url='https://business.example',
        qa_file_origin='https://files.example',
    )
    calls = []

    def business(req):
        if req.url.host == 'files.example':
            assert 'authorization' not in req.headers
            return httpx.Response(200, content=FILE)
        assert req.headers['Authorization'] == 'Bearer provider-demo'
        calls.append((req.method, req.url.path, req.content))
        if req.method == 'GET':
            return httpx.Response(200, headers={'ETag': '"qa-one"'}, json={'faqs': [FAQ]})
        return httpx.Response(204)

    def model(operation, payload, schema):
        if operation == 'faq_match':
            return schema(faq_id=None)
        assert operation == 'answer'
        evidence, = payload['evidence']
        return schema(paragraphs=[{'text': 'Sign and retain the record.', 'citations': [
            {'chunk_id': evidence['chunk_id'], 'quote': 'sign and retain the verification record.'},
        ]}], uncovered=[])

    qa = {'Authorization': 'Bearer qa-demo'}
    app = create_app(settings)
    init_db(app.state.service.store)
    api_turns, api_knowledge = api_services(settings)
    api_turns.store.initialize()
    api_knowledge.store.initialize()
    worker_turns, worker_knowledge = api_services(settings)
    reader = DocReader('127.0.0.1:1')
    stop = Event()
    try:
        with httpx.Client(transport=httpx.MockTransport(business)) as business_client, \
                TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as runner:
            provider = QaProvider(settings, client=business_client)
            knowledge = Knowledge(worker_knowledge.store, provider=provider, parser=reader)
            turns = Turns(worker_turns.store, knowledge=knowledge, model=model, turn_timeout_seconds=5)
            turns.refresh_faq(provider)
            task = runner.submit(serve, stop, turns=turns, knowledge=knowledge, provider=provider,
                                 poll_seconds=0.01, faq_refresh_seconds=30)
            try:
                assert client.post(QA + '/suggestions', headers=qa, json={'query': '演示入口'}).json()['items'][0]['faq_id'] == 'location'
                def ask(request_id, question):
                    return client.post(QA + '/ask', headers=qa, json={
                        'session_id': SESSION, 'request_id': request_id, 'question': question,
                    })
                assert _events(ask('demo-1', FAQ['question']))[-1][1]['answer'] == FAQ['answer']

                doc = QA + '/documents/checklist/versions/v1'
                body = {'file_name': 'checklist.txt', 'file_url': 'https://files.example/v1.txt',
                        'sha256': sha256(FILE).hexdigest()}
                assert client.put(doc, headers=qa, json=body).status_code == 202
                deadline = monotonic() + 4
                while not any(method == 'POST' for method, _, _ in calls) and monotonic() < deadline:
                    sleep(0.01)
                callback = [json.loads(content) for method, _, content in calls if method == 'POST']
                assert callback == [{'document_id': 'checklist', 'version': 'v1', 'status': 'completed'}]
                assert client.put(doc, headers=qa, json=body).status_code == 200
                reply = _events(ask('demo-2', 'verification record'))
                assert reply[-1][1]['status'] == 'supported'
                citation, = reply[-1][1]['sources']
                assert (citation['version'], citation['start_line'], citation['end_line']) == ('v1', 1, 1)
                assert 'sign and retain the verification record.' in citation['quote']
                assert client.delete(doc, headers=qa).status_code == 204
                assert _events(ask('demo-2', 'verification record')) == reply
                assert _events(ask('demo-3', 'verification record'))[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'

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
