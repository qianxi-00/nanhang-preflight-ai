from contextlib import contextmanager

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult
from preflight_ai.platform.sop_v07_runtime import TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost
from test_sop_v08_runtime import TOKEN, api, ingest, open_meeting, replay_model


def test_remaining_uses_monotonic_time_without_opening_database_transactions(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_queue.monotonic', lambda: now[0], raising=False)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: now[0], raising=False)
    app = api(tmp_path, v08_main_final_deadline_seconds=10)
    store = app.state.service.store
    store.clock = lambda: 1000.0
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'deadline')
        ingest(client, 'deadline', [1], final=True)
    claim = worker.queue.claim('deadline')
    runtime = TaskRuntime(store, claim, worker.slots, replay_model)
    queries = []
    event.listen(store.engine, 'before_cursor_execute', lambda *args: queries.append(True))
    assert runtime.remaining() == 10
    now[0] += 3
    assert runtime.remaining() == 7
    store.clock = lambda: -100_000.0
    now[0] += 7
    with pytest.raises(ExecutionError) as error:
        runtime.remaining()
    assert error.value.code == 'TASK_DEADLINE'
    assert not queries


def test_losing_a_lease_while_waiting_for_a_slot_prevents_the_model_call(tmp_path):
    app = api(tmp_path, v07_lease_seconds=20)
    worker = Worker(app.state.service, replay_model)
    store = worker.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'fencing')
        ingest(client, 'fencing', [1], final=True)
    claim = worker.queue.claim('fencing')

    class DelayedSlot:
        @contextmanager
        def take(self, meeting, remaining):
            clock[0] = claim['lease_until']
            replacement = worker.queue.claim('fencing')
            assert replacement['lease'] != claim['lease']
            yield

    def forbidden(*args, **kwargs):
        pytest.fail('lost lease must fence the model request')

    runtime = TaskRuntime(store, claim, DelayedSlot(), forbidden)
    with pytest.raises(LeaseLost):
        runtime.call('probe', 'Return JSON', {}, ProbeResult)
