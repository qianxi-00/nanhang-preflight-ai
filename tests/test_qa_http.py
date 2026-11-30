import json

from fastapi.testclient import TestClient

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings


class Turns:
    def submit(self, body):
        self.body = body

    def events(self, session_id, request_id):
        assert (session_id, request_id) == (self.body['session_id'], self.body['request_id'])
        return [('progress', {'stage': 'faq_match'}), ('delta', {'text': '演示'}), ('done', {
            'request_id': request_id, 'status': 'faq_answered', 'answer': '演示',
            'sources': [{'type': 'faq', 'faq_id': 'faq-demo', 'version': 'v1'}], 'uncovered': [],
        })]

    def suggest(self, query):
        return {'items': []}


def test_qa_endpoints_share_app_with_independent_auth_and_sse(tmp_path):
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "sop.db"}', service_token='sop', qa_enabled=True,
                        qa_service_token='qa', qa_provider_token='provider', qa_file_origin='https://files.example')
    turns, knowledge = Turns(), None
    with TestClient(create_app(settings, qa=(turns, knowledge))) as client:
        qa = {'Authorization': 'Bearer qa'}
        blocked = client.post('/api/v1/qa/suggestions', headers={'Authorization': 'Bearer sop'}, json={'query': '演示'})
        assert blocked.status_code == 401 and set(blocked.json()) == {'code', 'message'}
        assert client.post('/api/v1/qa/suggestions', headers={'Authorization': 'Bearer provider'}, json={}).status_code == 403
        ask = {'session_id': 'c2dabdf0-42fb-4e77-8edf-31100da5d800', 'request_id': 'ask-01', 'question': '演示'}
        stream = client.post('/api/v1/qa/ask', headers=qa, json=ask)
        assert stream.status_code == 200 and stream.headers['content-type'].startswith('text/event-stream')
        assert 'no-store' in stream.headers['cache-control']
        frames = [frame.splitlines() for frame in stream.text.strip().split('\n\n')]
        assert [frame[0] for frame in frames] == ['event: progress', 'event: delta', 'event: done']
        assert json.loads(frames[-1][1].removeprefix('data: '))['answer'] == '演示'
        assert client.post('/api/v1/qa/suggestions', headers=qa, json={'query': '演示'}).json() == {'items': []}
        version = '/api/v1/qa/documents/doc-demo/versions/v1'
        assert client.put(version, headers=qa, json={}).status_code == 404
        assert client.delete(version, headers=qa).status_code == 404
        for route in ('/sync/faqs', '/sync/documents'):
            sync = '/api/v1/qa' + route
            assert client.post(sync, json={}).status_code == 401
            assert client.post(sync, headers={'Authorization': 'Bearer provider'}, json={}).status_code == 403
            assert client.post(sync, headers=qa, json={'items': []}).status_code == 422
        assert client.post('/api/v1/qa/ask', headers=qa, json={'invalid': True}).status_code == 422
        assert client.post('/api/v1/qa/suggestions', headers=qa, content=b' ' * 40000).status_code == 422
        assert client.get('/api/v1/sop/tasks/missing', headers=qa).json()['code'] == 'UNAUTHORIZED'
        assert client.get('/healthz').json() == {'status': 'ok'}
        assert client.get('/api/v1/qa-provider/snapshot', headers=qa).status_code == 404


def test_shared_ingress_accepts_only_sop_token_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv('QA_SHARE_SOP_INGRESS_TOKEN', 'true')
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "sop.db"}',
                        service_token='sop', qa_enabled=True, qa_service_token='old-qa',
                        qa_provider_token='provider')
    with TestClient(create_app(settings, qa=(Turns(), None))) as client:
        shared = {'Authorization': 'Bearer sop'}
        assert client.get('/api/v1/sop/tasks/missing', headers=shared).json()['code'] == 'TASK_NOT_FOUND'
        path = '/api/v1/qa/suggestions'
        body = {'query': '演示'}
        assert client.post(path, headers=shared, json=body).status_code == 200
        assert client.post(path, headers={'Authorization': 'Bearer old-qa'}, json=body).status_code == 401
        assert client.post(path, headers={'Authorization': 'Bearer provider'}, json=body).status_code == 403
        assert client.post(path, headers=[*shared.items(), *shared.items()], json=body).status_code == 401
        assert client.post(path, json=body).status_code == 401
