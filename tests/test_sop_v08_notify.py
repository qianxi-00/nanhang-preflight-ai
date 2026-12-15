import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker
from preflight_ai.app.v08_sender import Sender
from preflight_ai.platform.sop_v07_store import meetings, outbox, tasks
from test_sop_v07_postgres import postgres_store
from test_sop_v08_runtime import BASE, TOKEN, ingest, open_meeting, replay_model, source


@pytest.mark.parametrize(('settle', 'error_code'), [
    ('complete', None), ('complete_deadline', 'TASK_DEADLINE'),
    ('fail', 'MODEL_TIMEOUT'), ('claim_exhausted', 'TASK_LEASE_EXHAUSTED'),
])
def test_postgres_notify_failure_preserves_settlement_and_scan_delivery(postgres_store, settle, error_code):
    settings, store = postgres_store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    # These cases check the published failure itself, so the internal rerun is switched off.
    app = create_app(
        settings.model_copy(update={'v08_final_reruns': 0, 'v08_main_final_reruns': 0}),
        store=store,
        protocol='0.8.0',
    )
    worker = Worker(app.state.service, replay_model)
    queue = worker.queue
    meeting = 'lost-notify'
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, meeting).status_code == 201
        receipt = ingest(client, meeting, [], final=True, segments=[source(1, '已核对岗位')])
        assert receipt.is_success
        task_id = receipt.json()['review_task_id']
        claim = queue.claim(meeting)
        assert claim['id'] == task_id
        if settle == 'complete':
            result = worker.build_result(claim)
            assert result['omitted_rule_ids'] == []
        elif settle == 'complete_deadline':
            # New leases are capped at the deadline. Keep a lease valid to exercise the defensive guard.
            clock[0] += claim['plan']['deadline_seconds']
            with store.transaction() as db:
                db.execute(update(tasks).where(tasks.c.task_code == task_id).values(lease_until=clock[0] + 1))
        elif settle == 'claim_exhausted':
            for recovery in range(1, settings.v07_max_recoveries + 1):
                clock[0] = claim['lease_until']
                claim = queue.claim(meeting)
                assert claim['recoveries'] == recovery
            clock[0] = claim['lease_until']

        visible_at_notify = []

        def fail_notify(conn, cursor, statement, parameters, context, executemany):
            if 'pg_notify(' not in statement.lower():
                return statement, parameters
            with store.engine.connect() as db:
                state = db.scalar(select(meetings.c.state).where(meetings.c.meeting_code == meeting))
                body = db.scalar(select(outbox.c.body).where(outbox.c.task_id == task_id))
                successor = store.task(db, body['task']['next_minutes_task_id']) if body and not error_code else None
                visible_at_notify.append((store.task(db, task_id)['status'], state['main'], body, successor))
            # A real PostgreSQL error aborts the transaction that tried to send the wakeup.
            return 'SELECT 1 / 0', parameters

        event.listen(store.engine, 'before_cursor_execute', fail_notify, retval=True)
        try:
            if settle == 'complete':
                queue.complete(claim, result)
            elif settle == 'complete_deadline':
                queue.complete(claim, {})
            elif settle == 'fail':
                queue.fail(claim, error_code, True)
            else:
                assert queue.claim(meeting) is None
        finally:
            event.remove(store.engine, 'before_cursor_execute', fail_notify)

        [(status, phase, body, successor)] = visible_at_notify
        response = client.get(f'{BASE}/tasks/{task_id}')
        assert response.status_code == 200
        terminal = response.json()
        assert status == terminal['status'] == ('failed' if error_code else 'succeeded')
        assert (phase['reviewed'], phase['latest']) == ((0, None) if error_code else (1, task_id))
        assert body['event_type'] == 'main.final' and body['event_seq'] == 1 and body['task'] == terminal
        if error_code:
            assert terminal['error_code'] == error_code and terminal['retryable'] is True
            assert 'next_minutes_task_id' not in terminal and queue.claim(meeting) is None
        else:
            assert successor['id'] == terminal['next_minutes_task_id']
            assert (successor['kind'], successor['status']) == ('minutes_generate', 'queued')

        received = []

        def receive(request):
            received.append(json.loads(request.content))
            return httpx.Response(204)

        with httpx.Client(transport=httpx.MockTransport(receive)) as http:
            sender = Sender(store, http, 'https://receiver.test/results', 'outbound-test')
            assert sender.once()
            assert not sender.once()
        assert received == [body]
        with store.engine.connect() as db:
            assert db.execute(select(outbox.c.status, outbox.c.attempt_count)).one() == ('confirmed', 1)
