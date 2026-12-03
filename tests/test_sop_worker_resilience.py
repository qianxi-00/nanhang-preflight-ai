import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.sop_v07_store import tasks
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model, source


def prepared(tmp_path, meetings):
    app = api(tmp_path)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        for meeting in meetings:
            assert open_meeting(client, meeting).status_code == 201
            assert ingest(client, meeting, [], final=True, segments=[source(1, '尚未开始。')]).status_code == 200
    return app, worker


def test_bad_meeting_is_cooled_down_while_other_meetings_finish(tmp_path, monkeypatch, caplog):
    app, worker = prepared(tmp_path, ['broken', 'healthy'])
    claim = worker.queue.claim
    called = []

    def fail_one(meeting):
        called.append(meeting)
        if meeting == 'broken':
            raise ValueError('PRIVATE_TRANSCRIPT')
        return claim(meeting)

    monkeypatch.setattr(worker.queue, 'claim', fail_one)
    assert worker.run_one()
    assert not worker.run_one()
    assert called == ['broken', 'healthy']
    with app.state.service.store.engine.connect() as conn:
        states = dict(conn.execute(select(tasks.c.meeting_id, tasks.c.status)).all())
    assert states == {'broken': 'queued', 'healthy': 'succeeded'}
    assert 'ValueError' in caplog.text and 'PRIVATE_TRANSCRIPT' not in caplog.text


def test_failed_future_does_not_stop_the_worker_loop(tmp_path, monkeypatch, caplog):
    from time import sleep

    app, worker = prepared(tmp_path, ['broken', 'healthy'])
    execute = worker.execute
    ticks = [0]

    class Finished(BaseException):
        pass

    def execute_one(claim):
        if claim['meeting_id'] == 'broken':
            raise ValueError('PRIVATE_FUTURE')
        execute(claim)

    def tick(delay):
        ticks[0] += 1
        with app.state.service.store.engine.connect() as conn:
            healthy = conn.scalar(select(tasks.c.status).where(tasks.c.meeting_id == 'healthy'))
        if healthy == 'succeeded' and 'worker_future_error' in caplog.text:
            raise Finished
        assert ticks[0] < 300, 'worker did not finish the healthy meeting'
        sleep(0.01)

    monkeypatch.setattr(worker, 'execute', execute_one)
    monkeypatch.setattr('preflight_ai.app.v07_worker.sleep', tick)
    with pytest.raises(Finished):
        worker.run()
    assert 'PRIVATE_FUTURE' not in caplog.text


def test_database_failure_backs_off_then_recovers(tmp_path, monkeypatch):
    _, worker = prepared(tmp_path, ['healthy'])
    candidates = worker.queue.candidates
    now = [100.0]
    calls = []

    def transient_failure(*args, **kwargs):
        calls.append(now[0])
        if len(calls) == 1:
            raise OperationalError('private sql', {}, ValueError('PRIVATE'))
        return candidates(*args, **kwargs)

    monkeypatch.setattr('preflight_ai.app.v07_worker.monotonic', lambda: now[0])
    monkeypatch.setattr(worker.queue, 'candidates', transient_failure)
    assert not worker.run_one()
    now[0] += 0.5
    assert not worker.run_one()
    assert calls == [100.0]
    now[0] += 0.5
    assert worker.run_one()


@pytest.mark.parametrize('settle', ['complete', 'fail'])
def test_settlement_failure_is_contained_without_logging_business_text(tmp_path, monkeypatch, caplog, settle):
    _, worker = prepared(tmp_path, ['broken'])

    def fail_settlement(*args):
        raise ValueError('PRIVATE_TRANSCRIPT')

    if settle == 'fail':
        from preflight_ai.platform.sop_v07_model import ExecutionError

        def fail_result(claim):
            raise ExecutionError('MODEL_TIMEOUT', retryable=True)

        monkeypatch.setattr(worker, 'build_result', fail_result)
    monkeypatch.setattr(worker.queue, settle, fail_settlement)
    assert worker.run_one()
    assert 'task_settle_error' in caplog.text
    assert 'ValueError' in caplog.text and 'PRIVATE_TRANSCRIPT' not in caplog.text


def test_heartbeat_unexpected_exception_sets_cancel_event(tmp_path, monkeypatch, caplog):
    from threading import Event

    _, worker = prepared(tmp_path, ['healthy'])
    worker.settings.v07_lease_seconds = 0.03
    claim = worker.queue.claim('healthy')
    cancel_event = Event()

    def boom(*args):
        raise RuntimeError('PRIVATE_RENEW_CRASH')

    monkeypatch.setattr(worker.store, 'renew', boom)
    with worker.heartbeat(claim, cancel_event=cancel_event):
        assert cancel_event.wait(timeout=2)
    assert 'lease_renew_error' in caplog.text
    assert 'PRIVATE_RENEW_CRASH' not in caplog.text
