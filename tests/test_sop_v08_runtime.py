from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
from test_sop_v07_runtime import BASE, RULE, TOKEN, ingest, source, replay_model


INFO = {'flight_no': 'SYN01', 'flight_date': '2026-11-26'}


def api(tmp_path, **settings):
    return create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "v08.db"}',
                               service_token='integration-token', **settings), protocol='0.8.0')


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
    from preflight_ai.platform.sop_v07_store import outbox, tasks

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
            # Obsolete queued supplement.live is superseded on supplement final seal via OpenAPI TaskFailed.
            live_task = get(live['review_task_id'])
            assert live_task['status'] == 'failed'
            assert live_task['error_code'] == 'SUPERSEDED_BY_FINAL'
            assert live_task['retryable'] is False
            assert get(final['review_task_id'])['status'] == 'queued'
            assert worker.run_one()
            assert len(seen) == 1 and 'MAIN_PRIVATE' not in json.dumps(seen, ensure_ascii=False)
            with service.store.engine.connect() as conn:
                usage = dict(conn.execute(select(tasks.c.task_code, tasks.c.calls).where(
                    tasks.c.task_code.in_([live['review_task_id'], final['review_task_id']]))).all())
            assert usage == {live['review_task_id']: 0, final['review_task_id']: 1}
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
        if route == 'supplement':
            assert events[1]['task']['task_id'] == live['review_task_id']
            assert events[1]['task']['status'] == 'failed'
            assert events[1]['task']['error_code'] == 'SUPERSEDED_BY_FINAL'
            assert events[1]['task']['retryable'] is False
        for seq, event in enumerate(events, 1):
            assert event['event_seq'] == seq and event['schema_version'] == '1'
            assert event['task'] == get(event['task']['task_id'])


@pytest.mark.parametrize('target', ['main', 'minutes'])
def test_failed_v08_operation_replay_keeps_original_terminal_task(tmp_path, target):
    from sqlalchemy import select
    from preflight_ai.app.v07_worker import Worker
    from preflight_ai.platform.sop_v07_store import outbox, tasks

    app = api(tmp_path, v08_final_reruns=0, v08_main_final_reruns=0)
    service = app.state.service
    worker = Worker(service, replay_model)
    seal = dict(seqs=[1], final=True, batch='seal')
    skip_path = f'{BASE}/meetings/failed/minutes/generate'
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'failed').status_code == 201
        receipt = ingest(client, 'failed', **seal).json()
        task_id = receipt['review_task_id']
        if target == 'minutes':
            assert worker.run_one()
            reply = client.post(skip_path, json={'supplement_used': False})
            assert reply.status_code == 202
            task_id = reply.json()['task_id']
        claim = worker.queue.claim('failed')
        assert claim['id'] == task_id
        # Non-retryable main failure stays duplicate on replay (retryable main failures auto-recover per Q-A).
        err_code, is_retryable = ('MODEL_CONTEXT_LIMIT', False) if target == 'main' else ('MODEL_TIMEOUT', True)
        worker.queue.fail(claim, err_code, is_retryable)
        lookup = f'{BASE}/tasks/{task_id}'
        terminal = client.get(lookup).json()
        assert (terminal['status'], terminal['error_code'], terminal['retryable']) == ('failed', err_code, is_retryable)
        if target == 'main':
            assert ingest(client, 'failed', **seal).json() == {**receipt, 'ack': 'duplicate'}
        else:
            reply = client.post(skip_path, json={'supplement_used': False})
            assert reply.status_code == 200 and reply.json() == terminal
        assert not worker.run_one()
        assert client.get(lookup).json() == terminal
        with service.store.engine.connect() as conn:
            assert len(conn.scalars(select(tasks.c.task_code)).all()) == (1 if target == 'main' else 2)
            event = conn.scalar(select(outbox.c.body).where(outbox.c.task_id == task_id))
            assert event['task'] == terminal


@pytest.mark.parametrize(('phase', 'mode'), [('main', 'all'), ('supplement', 'all')])
def test_same_cursor_seal_rechecks_pending_points(tmp_path, phase, mode):
    assert_same_cursor_seal(api(tmp_path, main_review_min_segments=2, supplement_review_min_segments=2), phase, mode)


def test_same_cursor_seal_skips_already_covered_any_rule(tmp_path):
    from preflight_ai.app.v07_worker import Worker
    app = api(tmp_path, main_review_min_segments=2)
    rule = {**RULE, 'coverageMode': 'any', 'recognitionPoints': [
        *RULE['recognitionPoints'], {'name': '清点', 'description': '确认已清点'},
    ]}
    scans = []

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'scan':
            scans.append(payload)
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'skip-any', [rule]).status_code == 201
        assert ingest(client, 'skip-any', [], phase='main',
                      segments=[source(1, '已确认核对岗位。'), source(2, '进入下一项。')]).status_code == 200
        assert worker.run_one()
        assert len(scans) == 1
        scans.clear()
        seal = ingest(client, 'skip-any', [], phase='main', final=True, batch='seal').json()
        assert worker.run_one()
        assert scans == []
        task = client.get(f"{BASE}/tasks/{seal['review_task_id']}").json()
        assert task['status'] == 'succeeded' and task['result']['coverage_rate'] == 1


def assert_same_cursor_seal(app, phase, mode):
    import json
    import httpx
    from preflight_ai.app.v07_worker import Worker
    from preflight_ai.app.v08_sender import Sender

    meeting = f'same-cursor-{phase}-{mode}'
    rule = {**RULE, 'coverageMode': mode, 'recognitionPoints': [
        *RULE['recognitionPoints'], {'name': '清点', 'description': '确认已清点'},
    ]}
    scans = []
    running_live = False

    def model(key, prompt, payload, schema, **limits):
        result = replay_model(key, prompt, payload, schema, **limits)
        if payload.get('operation') != 'scan':
            return result
        scans.append(payload)
        if running_live:
            # Simulate the live model missing a point whose evidence is already present.
            code_for_check = next(
                p['point_code'] for r in payload['rules'] for p in r['recognitionPoints'] if p['name'] == '清点'
            )
            response = result.model_dump()
            for row in response['points']:
                if row['point_code'] == code_for_check:
                    row.update(status='uncovered', evidence=[])
            return schema.model_validate(response)
        return result

    worker = Worker(app.state.service, model)
    first = '已确认核对岗位。已清点。' if phase == 'main' else '补录确认已清点。'
    sources = [source(1, first, phase), source(2, '进入下一项。', phase)]
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, meeting, [rule]).status_code == 201
        if phase == 'supplement':
            main = ingest(client, meeting, [], final=True, segments=[source(1, '主会已确认核对岗位。')])
            assert main.status_code == 200 and worker.run_one()
            initial = client.get(f"{BASE}/tasks/{main.json()['review_task_id']}").json()
            assert initial['result']['omitted_rule_ids'] == ['r1']
            assert 'next_minutes_task_id' not in initial
        scans.clear()
        running_live = True
        response = ingest(client, meeting, [], phase=phase, segments=sources)
        assert response.status_code == 200 and worker.run_one()
        live = response.json()
        assert len(scans) == 1 and scans[0]['phase'] == phase
        if phase == 'supplement':
            live_task = client.get(f"{BASE}/tasks/{live['review_task_id']}").json()
            assert live_task['result']['rules'][0]['missing_points'] == ['清点']
            assert 'coverage_rate' not in live_task['result']
        scans.clear()
        running_live = False
        response = ingest(client, meeting, [], phase=phase, final=True, batch='seal')
        assert response.status_code == 200 and worker.run_one()
        seal = response.json()
        assert seal['received_count'] == 0 and seal['through_seq'] == live['through_seq'] == 2
        task_url = f"{BASE}/tasks/{seal['review_task_id']}"
        task = client.get(task_url).json()
        assert task['status'] == 'succeeded', task
        row = task['result']['rules'][0]
        assert row['missing_points'] == [], row
        assert task['result']['coverage_rate'] == 1
        assert len(scans) == 1
        assert [[point['name'] for point in rule['recognitionPoints']] for rule in scans[0]['rules']] == [['清点']]
        assert [(part['phase'], part['seq'], part['text']) for part in scans[0]['segments']] == [
            (phase, part['seq'], part['text']) for part in sources
        ]
        assert {ref['phase'] for ref in row['evidence']} == ({'main', 'supplement'} if phase == 'supplement' else {'main'})
        assert ingest(client, meeting, [], phase=phase, final=True, batch='seal').json() == {**seal, 'ack': 'duplicate'}
        assert client.get(task_url).json() == task
        assert worker.run_one()
        minutes = client.get(f"{BASE}/tasks/{task['next_minutes_task_id']}").json()
        assert minutes['status'] == 'succeeded', minutes
        assert not worker.run_one()

        events = []

        def receive(request):
            assert request.method == 'POST'
            events.append(json.loads(request.content))
            return httpx.Response(204)

        with httpx.Client(transport=httpx.MockTransport(receive)) as receiver:
            sender = Sender(app.state.service.store, receiver, 'https://127.0.0.1/sop-results', 'synthetic-callback')
            kinds = ['main.final']
            if phase == 'supplement':
                kinds.extend(['supplement.live', 'supplement.final'])
            kinds.append('minutes.final')
            for kind in kinds:
                assert sender.once()
                assert events[-1]['event_type'] == kind
            assert not sender.once()
        for seq, event in enumerate(events, 1):
            assert event['event_seq'] == seq
            assert event['task'] == client.get(f"{BASE}/tasks/{event['task']['task_id']}").json()


def test_running_main_live_is_absorbed_and_cooperatively_cancelled_on_main_final(tmp_path):
    from threading import Event, Thread
    from preflight_ai.app.v07_worker import Worker
    from preflight_ai.platform.sop_v07_model import CallCancelled
    from preflight_ai.platform.sop_v07_store import attempts
    from sqlalchemy import select

    app = api(tmp_path, main_review_min_segments=1, sop_v07_lease_seconds=3)
    entered, released, sealed_sent = Event(), Event(), Event()

    def model(key, prompt, payload, schema, **limits):
        cancel_event = limits.get('cancel_event')
        if payload.get('operation') == 'scan' and not sealed_sent.is_set() and cancel_event is not None:
            entered.set()
            if cancel_event.wait(4):
                raise CallCancelled('aborted by main final preemption')
            released.set()
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'preempt', [RULE]).status_code == 201
        resp = ingest(client, 'preempt', [], segments=[source(1, '已确认核对岗位。')])
        assert resp.status_code == 200, resp.text
        claimed = worker.queue.claim('preempt')
        assert claimed and claimed['kind'] == 'main_live_review'
        live_task_id = claimed['id']
        runner = Thread(target=lambda: worker.execute(claimed))
        runner.start()
        assert entered.wait(2)
        sealed_sent.set()
        seal = ingest(client, 'preempt', [], final=True, batch='seal')
        assert seal.status_code == 200
        runner.join(timeout=3)
        assert not runner.is_alive() and not released.is_set()
        with app.state.service.store.engine.connect() as conn:
            live_row = app.state.service.store.task(conn, live_task_id)
            outcomes = conn.scalars(
                select(attempts.c.outcome).where(attempts.c.task_id == live_task_id)
            ).all()
        assert live_row['status'] == 'absorbed' and outcomes == ['ABSORBED']
        assert worker.run_one()
        final_row = client.get(f"{BASE}/tasks/{seal.json()['review_task_id']}").json()
        assert final_row['status'] == 'succeeded'
