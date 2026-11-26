from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
from test_sop_v07_runtime import BASE, RULE, TOKEN, ingest, source, replay_model


INFO = {'flight_no': 'SYN01', 'flight_date': '2026-11-26'}


def api(tmp_path):
    return create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "v08.db"}',
                               service_token='integration-token'), protocol='0.8.0')


def open_meeting(client, meeting, rules=None, info=None):
    return client.post(BASE + '/meetings/start', json={'meeting_id': meeting, 'rules': rules or [RULE],
                                                       'meeting_info': INFO if info is None else info})


def test_main_seal_receipt_survives_restart(tmp_path):
    name = 'receipt'
    with TestClient(api(tmp_path), headers=TOKEN) as client:
        assert open_meeting(client, name).status_code == 201
        assert open_meeting(client, name).status_code == 200
        assert open_meeting(client, name, info={**INFO, 'flight_no': 'OTHER'}).status_code == 409
        assert client.post(f'{BASE}/meetings/{name}/main/end', json={'last_seq': 0}).status_code == 404
        assert ingest(client, name, [], final=True).status_code == 422
        assert ingest(client, name, [1, 3], final=True, batch='last').status_code == 409
        sealed = ingest(client, name, [1, 2], final=True, batch='last')
        assert sealed.status_code == 200
        receipt = sealed.json()
        assert receipt['is_final'] and receipt['through_seq'] == 2
        assert ingest(client, name, [3]).status_code == 409
    with TestClient(api(tmp_path), headers=TOKEN) as restarted:
        assert ingest(restarted, name, [1, 2], final=True, batch='last').json() == {**receipt, 'ack': 'duplicate'}
        state = restarted.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        assert state['kind'] == 'main_final_review' and state['status'] == 'queued'


@pytest.mark.parametrize('route', ['all', 'skip', 'supplement'])
def test_callbacks_drive_minutes_and_match_get(tmp_path, route):
    import json
    from sqlalchemy import select
    from preflight_ai.app.v07_worker import Worker
    from preflight_ai.platform.sop_v07_store import outbox

    app = api(tmp_path)
    service = app.state.service
    seen = []

    def record(key, prompt, payload, schema, **limits):
        seen.append((key, payload))
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(service, record)
    rule = deepcopy(RULE)
    rule.update(coverageMode='all', recognitionPoints=rule['recognitionPoints'] + [{'name': '清点', 'description': '清点'}])
    meeting = f'flow-{route}'
    path = f'{BASE}/meetings/{meeting}/minutes/generate'
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, meeting, [rule])
        tail = '清点' if route == 'all' else ''
        r = ingest(client, meeting, [], final=True, segments=[source(1, f'MAIN_PRIVATE核对岗位{tail}')]).json()
        assert worker.run_one()
        get = lambda tid: client.get(f'{BASE}/tasks/{tid}').json()
        main = get(r['review_task_id'])
        assert main['status'] == 'succeeded', main
        if route == 'supplement':
            seen.clear()
            live = ingest(client, meeting, [], phase='supplement', segments=[source(1, '已清点', 'supplement')]).json()
            assert client.post(path, json={'supplement_used': False}).status_code == 409
            final = ingest(client, meeting, [], phase='supplement', final=True).json()
            assert worker.run_one()
            assert seen and 'MAIN_PRIVATE' not in json.dumps(seen, ensure_ascii=False)
            seen.clear()
            assert worker.run_one() and seen == []
            intermediate = get(live['review_task_id'])
            assert 'coverage_rate' not in intermediate['result']
            sealed = get(final['review_task_id'])
            assert sealed['result']['coverage_rate'] == 1
            assert {ref['phase'] for ref in sealed['result']['rules'][0]['evidence']} == {'main', 'supplement'}
            minutes_id = sealed['next_minutes_task_id']
        elif route == 'skip':
            assert 'next_minutes_task_id' not in main
            reply = client.post(path, json={'supplement_used': False})
            assert reply.status_code == 202
            minutes_id = reply.json()['task_id']
            assert ingest(client, meeting, [1], phase='supplement').status_code == 409
        else:
            assert client.post(path, json={'supplement_used': False}).status_code == 409
            minutes_id = main['next_minutes_task_id']
        assert worker.run_one()
        minutes = get(minutes_id)
        assert minutes['status'] == 'succeeded', minutes
        if route == 'skip':
            assert client.post(path, json={'supplement_used': False}).json() == minutes
        assert not worker.run_one()
        with service.store.engine.connect() as conn:
            events = list(conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)))
        kinds = ['main.final'] + (['supplement.live', 'supplement.final'] if route == 'supplement' else []) + ['minutes.final']
        assert [event['event_type'] for event in events] == kinds
        for seq, event in enumerate(events, 1):
            assert event['event_seq'] == seq and event['schema_version'] == '1'
            assert event['task'] == get(event['task']['task_id'])
