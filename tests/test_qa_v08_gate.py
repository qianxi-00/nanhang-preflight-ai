import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from preflight_ai.app import qa_worker
from preflight_ai.app.qa_api import create_qa_app
from preflight_ai.app.qa_worker import api_services
from preflight_ai.platform.config import Settings


ASK = {'session_id': 'c2dabdf0-42fb-4e77-8edf-31100da5d800', 'request_id': 'history-1', 'question': 'Where?'}
FRAMES = [('delta', {'text': 'Gate A'}), ('done', {'request_id': 'history-1', 'status': 'faq_answered',
                                                   'answer': 'Gate A', 'sources': [], 'uncovered': []})]
PUSHES = {
    'faqs': {'faq_id': 'new-faq', 'version': 'v1', 'operation': 'create', 'question': 'When?', 'answer': 'Today'},
    'documents': {'document_id': 'new-doc', 'version': 'v1', 'operation': 'create', 'file_name': 'notes.txt',
                  'file_url': 'https://files.example/v1', 'category': 'brief'},
}


@pytest.mark.parametrize('schema', ['legacy', 'only-faq-upgraded', 'missing-index-table'])
def test_incomplete_schema_rejects_new_work_and_history_still_replays(tmp_path, schema):
    path = tmp_path / 'cutover.db'
    settings = Settings(_env_file=None, qa_database_url='sqlite:///' + path.as_posix(),
                        qa_service_token='gate-api', qa_file_origin='https://files.example',
                        qa_turn_timeout_seconds=0.05, qa_poll_seconds=0.01)
    turns, knowledge = api_services(settings)
    try:
        turns.store.initialize()
        knowledge.store.initialize()
        with closing(sqlite3.connect(path)) as db:
            db.execute('INSERT INTO icc_ai_qa_faq_snapshot(etag,items) VALUES (?,?)', ('"old"', '[]'))
            db.execute('UPDATE icc_ai_qa_faq_head SET etag=? WHERE head_slot=1', ('"old"',))
            db.execute('INSERT INTO icc_ai_qa_session (session_code,position) VALUES (?,1)', (ASK['session_id'],))
            db.execute('INSERT INTO icc_ai_qa_turn (session_id,request_id,question,position,status,created_at,deadline,events) '
                       'VALUES (?,?,?,1,\'faq_answered\',1,2,?)',
                       (ASK['session_id'], ASK['request_id'], json.dumps(ASK['question']), json.dumps(FRAMES)))
            if schema == 'legacy':
                db.executescript('DROP TABLE icc_ai_qa_sync_head; DROP TABLE icc_ai_qa_sync_receipt; DROP TABLE icc_ai_qa_faq_current;')
            if schema in ('legacy', 'only-faq-upgraded'):
                db.executescript('''
                    ALTER TABLE icc_ai_qa_document DROP COLUMN enabled;
                    ALTER TABLE icc_ai_qa_document DROP COLUMN deleted;
                    ALTER TABLE icc_ai_qa_version DROP COLUMN category;
                    ALTER TABLE icc_ai_qa_version DROP COLUMN display_name;
                    ALTER TABLE icc_ai_qa_version DROP COLUMN actual_format;
                    DROP TABLE icc_ai_qa_outbox;
                    CREATE TABLE icc_ai_qa_outbox (document_id VARCHAR, version INTEGER, payload JSON NOT NULL,
                        ready_at FLOAT, attempts INTEGER NOT NULL, lease VARCHAR, lease_until FLOAT,
                        PRIMARY KEY (document_id, version));
                ''')
            else:
                db.execute('DROP TABLE icc_ai_qa_chunk')
            db.commit()
            before = list(db.iterdump())
            with TestClient(create_qa_app(settings, turns, knowledge), headers={'Authorization': 'Bearer gate-api'}) as api:
                for kind, item in PUSHES.items():
                    assert api.post('/sync/' + kind, json={'items': []}).status_code == 422
                    response = api.post('/sync/' + kind, json={'items': [item]})
                    assert response.status_code == 503, response.text
                    assert response.json()['code'] == 'SERVICE_UNAVAILABLE'
                assert api.post('/suggestions', json={'query': ' '}).status_code == 422
                assert api.post('/ask', json=ASK | {'request_id': '???'}).status_code == 422
                conflict = api.post('/ask', json=ASK | {'question': 'Different question'})
                assert conflict.status_code == 409 and conflict.json()['code'] == 'REQUEST_ID_CONFLICT'
                fresh = api.post('/ask', json=ASK | {'request_id': 'new-1'})
                suggestions = api.post('/suggestions', json={'query': 'Gate'})
                assert (fresh.status_code, suggestions.status_code) == (503, 503)
                assert {response.json()['code'] for response in (fresh, suggestions)} == {'SERVICE_UNAVAILABLE'}
                replay = api.post('/ask', json=ASK)
                assert replay.status_code == 200
                assert replay.text == ''.join(f'event: {kind}\ndata: {json.dumps(data, separators=(",", ":"))}\n\n'
                                              for kind, data in FRAMES)
            assert list(db.iterdump()) == before
    finally:
        knowledge.store.close()
        turns.store.close()


def test_readiness_check_reuses_a_pass_briefly_and_never_a_failure(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(qa_worker, 'monotonic', lambda: now[0])
    calls = []

    def check():
        calls.append(now[0])
        if len(calls) == 2:
            raise ValueError('QA migration 003 required')

    recheck = qa_worker._recent_check(check, 10)
    recheck()
    now[0] += 9
    recheck()
    assert calls == [100.0]
    now[0] += 1
    with pytest.raises(ValueError):
        recheck()
    recheck()
    assert calls == [100.0, 110.0, 110.0]


def test_suggestions_and_both_sync_routes_share_one_passed_schema_check(tmp_path, monkeypatch):
    from preflight_ai.app import qa_api

    checks = []
    original = qa_worker.check_runtime_schema

    def check(*args, **kwargs):
        checks.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(qa_worker, 'check_runtime_schema', check)
    monkeypatch.setattr(qa_api, 'check_runtime_schema', check)
    settings = Settings(_env_file=None, qa_database_url=f'sqlite:///{tmp_path / "gate.db"}',
                        qa_service_token='gate-api', qa_file_origin='https://files.example')
    turns, knowledge = api_services(settings)
    try:
        turns.store.initialize()
        knowledge.store.initialize()
        turns.store.complete_faq_sync()
        with TestClient(create_qa_app(settings, turns, knowledge),
                        headers={'Authorization': 'Bearer gate-api'}) as api:
            assert api.post('/suggestions', json={'query': 'Where'}).status_code == 200
            for kind, item in PUSHES.items():
                response = api.post('/sync/' + kind, json={'items': [item]})
                assert response.status_code == 200 and response.json()['items'][0]['result'] == 'ok'
        assert checks == [True]
    finally:
        knowledge.store.close()
        turns.store.close()
