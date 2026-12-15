from fastapi.testclient import TestClient
from sqlalchemy import select

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.sop_v07_model import ExecutionError
from preflight_ai.platform.sop_v07_store import attempts, outbox
from test_sop_v07_postgres import postgres_store
from test_sop_v08_runtime import BASE, TOKEN, ingest, open_meeting, replay_model, source


def test_minutes_internal_rerun_resumes_postgres_checkpoint_and_publishes_once(postgres_store):
    settings, store = postgres_store
    settings = settings.model_copy(update={'v08_final_rerun_delay_seconds': 0})
    app = create_app(settings, store=store, protocol='0.8.0')
    drafts = []
    scans = []

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'scan':
            scans.append(payload['phase'])
        if 'coverage_evidence' in payload:
            drafts.append(True)
            if len(drafts) == 1:
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'checkpoint-rerun')
        receipt = ingest(client, 'checkpoint-rerun', [], final=True, segments=[source(1, '已核对岗位。')]).json()
        assert worker.run_one()
        main = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        minutes_id = main['next_minutes_task_id']
        assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{minutes_id}').json()['status'] == 'queued'
        scans_before = list(scans)
        with store.engine.connect() as conn:
            assert len(conn.scalars(select(outbox.c.event_code)).all()) == 1
            assert store.task(conn, minutes_id)['plan']['reruns'][0]['error_code'] == 'MODEL_OUTPUT_LIMIT'
        assert Worker(app.state.service, model).run_one()
        result = client.get(f'{BASE}/tasks/{minutes_id}').json()
        assert result['status'] == 'succeeded' and scans == scans_before
        with store.engine.connect() as conn:
            published = conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all()
            outcomes = conn.scalars(select(attempts.c.outcome).where(attempts.c.task_id == minutes_id)
                                    .order_by(attempts.c.started_at)).all()
            assert store.task(conn, minutes_id)['calls'] > 0
        assert [row['event_seq'] for row in published] == [1, 2]
        assert published[-1]['task'] == result
        assert outcomes == ['MODEL_OUTPUT_LIMIT', 'succeeded'] and len(drafts) == 2
