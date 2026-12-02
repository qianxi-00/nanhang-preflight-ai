"""Sealed V0.8 tasks get one internal rerun before a failure is published."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.sop_v07_store import attempts, outbox, tasks
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model, source


COVERED = [source(1, '已核对岗位')]


def harness(tmp_path, **settings):
    app = api(tmp_path, **settings)
    clock = [1000.0]
    app.state.service.store.clock = lambda: clock[0]
    return app, Worker(app.state.service, replay_model), clock


def events(store):
    with store.engine.connect() as conn:
        return [row.body for row in conn.execute(select(outbox).order_by(outbox.c.event_seq))]


def task_row(store, task_id):
    with store.engine.connect() as conn:
        return store.task(conn, task_id)


def outcomes(store, task_id):
    with store.engine.connect() as conn:
        return conn.scalars(select(attempts.c.outcome).where(attempts.c.task_id == task_id)
                            .order_by(attempts.c.started_at)).all()


def test_sealed_failure_reruns_once_with_a_fresh_deadline_and_budget(tmp_path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'rerun').status_code == 201
        task_id = ingest(client, 'rerun', [], final=True, segments=COVERED).json()['review_task_id']
        first = queue.claim('rerun')
        assert store.reserve_call(first, 1000, 10, None) is None
        clock[0] += 5
        queue.fail(first, 'MODEL_TIMEOUT', True)
        queued = task_row(store, task_id)
        assert (queued['status'], queued['started_at'], queued['lease'], queued['calls'], queued['tokens']) == (
            'queued', None, None, 0, 0)
        assert queued['plan']['reruns'] == [{'error_code': 'MODEL_TIMEOUT', 'started_at': 1000.0,
                                             'ended_at': 1005.0, 'calls': 1, 'tokens': 1000}]
        assert events(store) == []
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        clock[0] += 29
        assert queue.claim('rerun') is None
        clock[0] += 1
        second = queue.claim('rerun')
        assert (second['id'], second['started_at'], second['recoveries']) == (task_id, 1035.0, 0)
        assert second['lease_until'] == 1035.0 + app.state.settings.v07_lease_seconds
        worker.execute(second)
        [event] = events(store)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
    assert (event['event_seq'], event['event_type'], event['task']) == (1, 'main.final', terminal)
    assert terminal['status'] == 'succeeded' and terminal['next_minutes_task_id']
    assert outcomes(store, task_id) == ['MODEL_TIMEOUT', 'succeeded']


def test_a_failed_rerun_publishes_exactly_one_failed_event(tmp_path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'twice')
        task_id = ingest(client, 'twice', [1], final=True).json()['review_task_id']
        queue.fail(queue.claim('twice'), 'MODEL_TIMEOUT', True)
        clock[0] += 30
        queue.fail(queue.claim('twice'), 'MODEL_UNAVAILABLE', True)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        [event] = events(store)
    assert (terminal['status'], terminal['error_code'], terminal['retryable']) == ('failed', 'MODEL_UNAVAILABLE', True)
    assert event['task'] == terminal and event['event_type'] == 'main.final'
    assert [run['error_code'] for run in task_row(store, task_id)['plan']['reruns']] == ['MODEL_TIMEOUT']
    assert not worker.run_one()


@pytest.mark.parametrize('path', ['claim', 'complete'])
def test_deadline_failures_rerun_with_a_restarted_clock(tmp_path, path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'late')
        task_id = ingest(client, 'late', [], final=True, segments=COVERED).json()['review_task_id']
        claim = queue.claim('late')
        clock[0] += claim['plan']['deadline_seconds']
        if path == 'claim':
            assert queue.claim('late') is None
        else:
            # New leases are capped at the deadline. Keep this one valid to reach the guard in complete().
            with store.transaction() as db:
                db.execute(update(tasks).where(tasks.c.id == task_id).values(lease_until=clock[0] + 1))
            queue.complete(claim, {})
        assert task_row(store, task_id)['status'] == 'queued' and events(store) == []
        clock[0] += 30
        rerun = queue.claim('late')
        assert rerun['started_at'] == clock[0]
        worker.execute(rerun)
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'succeeded'
    assert [run['error_code'] for run in task_row(store, task_id)['plan']['reruns']] == ['TASK_DEADLINE']


@pytest.mark.parametrize('case', ['not_retryable', 'disabled', 'lease_exhausted'])
def test_failures_publish_immediately_when_a_rerun_cannot_help(tmp_path, case):
    app, worker, clock = harness(tmp_path, **({'v08_final_reruns': 0} if case == 'disabled' else {}))
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'final')
        task_id = ingest(client, 'final', [1], final=True).json()['review_task_id']
        claim = queue.claim('final')
        if case == 'lease_exhausted':
            for _ in range(app.state.settings.v07_max_recoveries):
                clock[0] = claim['lease_until']
                claim = queue.claim('final')
            clock[0] = claim['lease_until']
            assert queue.claim('final') is None
            expected = 'TASK_LEASE_EXHAUSTED'
        else:
            expected, retryable = ('TASK_BUDGET_EXHAUSTED', False) if case == 'not_retryable' else ('MODEL_TIMEOUT', True)
            queue.fail(claim, expected, retryable)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        [event] = events(store)
    assert (terminal['status'], terminal['error_code']) == ('failed', expected) and event['task'] == terminal
    assert 'reruns' not in task_row(store, task_id)['plan']


def test_live_failures_are_published_without_a_rerun(tmp_path):
    app, worker, clock = harness(tmp_path, supplement_review_min_segments=2)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'live')
        ingest(client, 'live', [1], final=True)  # Nothing is covered, so a supplement is allowed.
        assert worker.run_one()
        receipt = ingest(client, 'live', [1, 2], phase='supplement').json()
        claim = queue.claim('live')
        assert (claim['id'], claim['phase_final']) == (receipt['review_task_id'], 0)
        queue.fail(claim, 'MODEL_TIMEOUT', True)
        terminal = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        published = [(event['event_type'], event['task']['status']) for event in events(store)]
    assert terminal['status'] == 'failed'
    assert published == [('main.final', 'succeeded'), ('supplement.live', 'failed')]


def test_minutes_failure_reruns_before_minutes_final(tmp_path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'notes')
        ingest(client, 'notes', [], final=True, segments=COVERED)
        assert worker.run_one()
        minutes = queue.claim('notes')
        assert minutes['kind'] == 'minutes_generate'
        queue.fail(minutes, 'MODEL_UNAVAILABLE', True)
        assert [event['event_type'] for event in events(store)] == ['main.final']
        clock[0] += 30
        assert worker.run_one()
        terminal = client.get(f"{BASE}/tasks/{minutes['id']}").json()
        published = events(store)
    assert terminal['status'] == 'succeeded'
    assert [(event['event_seq'], event['event_type']) for event in published] == [(1, 'main.final'), (2, 'minutes.final')]
    assert published[1]['task'] == terminal
