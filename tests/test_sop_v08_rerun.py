"""Sealed V0.8 tasks get one internal rerun before a failure is published."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import attempts, outbox, tasks
from test_sop_v07_runtime import end, start
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model, source


COVERED = [source(1, '已核对岗位', 'supplement')]


def seal_supplement(client, worker, meeting, *, segments=None, seqs=()):
    assert open_meeting(client, meeting).status_code == 201
    assert ingest(client, meeting, [1], final=True).is_success
    assert worker.run_one()
    return ingest(client, meeting, seqs, phase='supplement', final=True, segments=segments).json()['review_task_id']


def harness(tmp_path, **settings):
    app = api(tmp_path, **settings)
    clock = [1000.0]
    app.state.service.store.clock = lambda: clock[0]
    return app, Worker(app.state.service, replay_model), clock


def events(store, *, task_id=None):
    with store.engine.connect() as conn:
        stmt = select(outbox).order_by(outbox.c.event_seq)
        if task_id is not None:
            stmt = stmt.where(outbox.c.task_id == task_id)
        return [row.body for row in conn.execute(stmt)]


def task_row(store, task_id):
    with store.engine.connect() as conn:
        return store.task(conn, task_id)


def outcomes(store, task_id):
    with store.engine.connect() as conn:
        return conn.scalars(select(attempts.c.outcome).where(attempts.c.task_id == task_id)
                            .order_by(attempts.c.started_at)).all()


@pytest.mark.parametrize('protocol', ['0.8.0'])
def test_main_final_plans_with_120s_deadline_while_supplement_and_minutes_keep_theirs(tmp_path, protocol):
    app = create_app(
        Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "deadlines.db"}',
                 service_token='integration-token'),
        protocol=protocol,
    )
    worker = Worker(app.state.service, replay_model)
    queue = worker.queue
    with TestClient(app, headers=TOKEN) as client:
        opened = open_meeting(client, 'deadlines') if protocol == '0.8.0' else start(client, 'deadlines')
        assert opened.status_code == 201
        if protocol == '0.8.0':
            main_task_id = ingest(client, 'deadlines', [1], final=True).json()['review_task_id']
        else:
            assert ingest(client, 'deadlines', [1]).status_code == 200
            main_task_id = end(client, 'deadlines', 1).json()['task_id']
        main_claim = queue.claim('deadlines')
        assert main_claim['id'] == main_task_id
        assert main_claim['plan']['deadline_seconds'] == 120
        queue.complete(main_claim, worker.build_result(main_claim))

        sup_task_id = ingest(client, 'deadlines', [], phase='supplement', final=True, segments=COVERED).json()['review_task_id']
        sup_claim = queue.claim('deadlines')
        assert sup_claim['id'] == sup_task_id
        assert sup_claim['plan']['deadline_seconds'] == 300
        queue.complete(sup_claim, worker.build_result(sup_claim))

        if protocol == '0.7.0':
            minutes_req = client.post(f'{BASE}/meetings/deadlines/minutes/generate', json={
                'meeting_info': {'flight_no': 'SYN01', 'flight_date': '2026-11-26', 'supplement_used': True},
            })
            assert minutes_req.status_code == 202
        minutes_claim = queue.claim('deadlines')
        assert minutes_claim['kind'] == 'minutes_generate'
        assert minutes_claim['plan']['deadline_seconds'] == 600


@pytest.mark.parametrize('mode', ['fail', 'claim_deadline', 'complete_deadline'])
def test_main_final_retryable_failure_publishes_failed_immediately_without_rerun(tmp_path, mode):
    app, worker, clock = harness(tmp_path, v08_main_final_reruns=0)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'main-no-rerun')
        task_id = ingest(client, 'main-no-rerun', [1], final=True).json()['review_task_id']
        claim = queue.claim('main-no-rerun')
        assert claim['plan']['deadline_seconds'] == 120
        if mode == 'fail':
            expected = 'MODEL_TIMEOUT'
            queue.fail(claim, expected, True)
        elif mode == 'claim_deadline':
            expected = 'TASK_DEADLINE'
            clock[0] += claim['plan']['deadline_seconds']
            assert queue.claim('main-no-rerun') is None
        else:
            expected = 'TASK_DEADLINE'
            clock[0] += claim['plan']['deadline_seconds']
            with store.transaction() as db:
                db.execute(update(tasks).where(tasks.c.task_code == task_id).values(lease_until=clock[0] + 1))
            queue.complete(claim, {})
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        [event] = events(store, task_id=task_id)
    assert (terminal['status'], terminal['error_code'], terminal['retryable']) == ('failed', expected, True)
    assert (event['event_seq'], event['event_type'], event['task']) == (1, 'main.final', terminal)
    assert 'reruns' not in task_row(store, task_id)['plan']
    assert not worker.run_one()


def test_sealed_failure_reruns_once_with_a_fresh_deadline_and_budget(tmp_path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        task_id = seal_supplement(client, worker, 'rerun', segments=COVERED)
        first = queue.claim('rerun')
        assert store.reserve_call(first, 1000, 10, None) is None
        clock[0] += 5
        queue.fail(first, 'MODEL_TIMEOUT', True)
        queued = task_row(store, task_id)
        assert (queued['status'], queued['started_at'], queued['lease'], queued['calls'], queued['tokens']) == (
            'queued', None, None, 0, 0)
        assert queued['plan']['reruns'] == [{'error_code': 'MODEL_TIMEOUT', 'started_at': 1000.0,
                                             'ended_at': 1005.0, 'calls': 1, 'tokens': 1000}]
        assert events(store, task_id=task_id) == []
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        clock[0] += 29
        assert queue.claim('rerun') is None
        clock[0] += 1
        second = queue.claim('rerun')
        assert (second['id'], second['started_at'], second['recoveries']) == (task_id, 1035.0, 0)
        assert second['lease_until'] == 1035.0 + app.state.settings.v07_lease_seconds
        worker.execute(second)
        [event] = events(store, task_id=task_id)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
    assert (event['event_seq'], event['event_type'], event['task']) == (2, 'supplement.final', terminal)
    assert terminal['status'] == 'succeeded' and terminal['next_minutes_task_id']
    assert outcomes(store, task_id) == ['MODEL_TIMEOUT', 'succeeded']


def test_a_failed_rerun_publishes_exactly_one_failed_event(tmp_path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        task_id = seal_supplement(client, worker, 'twice', seqs=[1])
        queue.fail(queue.claim('twice'), 'MODEL_TIMEOUT', True)
        clock[0] += 30
        queue.fail(queue.claim('twice'), 'MODEL_UNAVAILABLE', True)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        [event] = events(store, task_id=task_id)
    assert (terminal['status'], terminal['error_code'], terminal['retryable']) == ('failed', 'MODEL_UNAVAILABLE', True)
    assert event['task'] == terminal and event['event_type'] == 'supplement.final'
    assert [run['error_code'] for run in task_row(store, task_id)['plan']['reruns']] == ['MODEL_TIMEOUT']
    assert not worker.run_one()


@pytest.mark.parametrize('path', ['claim', 'complete'])
def test_deadline_failures_rerun_with_a_restarted_clock(tmp_path, path):
    app, worker, clock = harness(tmp_path)
    store, queue = app.state.service.store, worker.queue
    with TestClient(app, headers=TOKEN) as client:
        task_id = seal_supplement(client, worker, 'late', segments=COVERED)
        claim = queue.claim('late')
        clock[0] += claim['plan']['deadline_seconds']
        if path == 'claim':
            assert queue.claim('late') is None
        else:
            # New leases are capped at the deadline. Keep this one valid to reach the guard in complete().
            with store.transaction() as db:
                db.execute(update(tasks).where(tasks.c.task_code == task_id).values(lease_until=clock[0] + 1))
            queue.complete(claim, {})
        assert task_row(store, task_id)['status'] == 'queued' and events(store, task_id=task_id) == []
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
        task_id = seal_supplement(client, worker, 'final', seqs=[1])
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
        [event] = events(store, task_id=task_id)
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
