import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func

from evals.sop_review.v08_receiver import create_app as receiver
from preflight_ai.app.v07_worker import Worker
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.platform.sop_v07_store import outbox, tasks
from test_sop_v08_isolated_receiver import EXAMPLES
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model


@pytest.mark.parametrize('phase,threshold,wait', [('main', 50, 300), ('supplement', 5, 30)])
def test_scheduler_count_and_original_receipt_deadline(tmp_path, phase, threshold, wait):
    app = api(tmp_path)
    service = app.state.service
    clock = [5000.0]
    service.store.clock = lambda: clock[0]
    with TestClient(app, headers=TOKEN) as c:
        for name in ('count', 'timer'):
            assert open_meeting(c, name).status_code == 201
            if phase == 'supplement':
                assert ingest(c, name, [1], final=True).is_success
                assert Worker(service, replay_model).run_one()
            for start in range(1, threshold, 20):
                r = ingest(c, name, range(start, min(start + 20, threshold)), phase=phase, batch=f'{phase}-{start}').json()
            assert (r['review_task_id'] is None) == (phase == 'main')
        q = Queue(service)
        clock[0] += wait - 1
        assert not q.candidates()
        assert ingest(c, 'count', [threshold], phase=phase).is_success
        assert q.candidates() == ['count']
        clock[0] += 1
        assert set(q.candidates()) == {'count', 'timer'}


def test_racing_supplement_and_skip_choose_one_path(tmp_path):
    app = api(tmp_path)
    with TestClient(app, headers=TOKEN) as c:
        open_meeting(c, 'race')
        ingest(c, 'race', [1], final=True)
        assert Worker(app.state.service, replay_model).run_one()
    start = Barrier(2)
    def choose(skip):
        with TestClient(app, headers=TOKEN) as c:
            start.wait(timeout=5)
            if skip:
                return c.post(BASE+'/meetings/race/minutes/generate', json={'supplement_used': False}).status_code
            return ingest(c, 'race', [1], phase='supplement').status_code
    with ThreadPoolExecutor(2) as pool:
        result = sorted(pool.map(choose, [True, False]))
    assert result in ([200, 409], [202, 409])


def test_rollback_retries_final_settlement_without_duplicate_successor(tmp_path, monkeypatch):
    app = api(tmp_path)
    service = app.state.service
    worker = Worker(service, replay_model)
    with TestClient(app, headers=TOKEN) as c:
        open_meeting(c, 'rollback')
        from test_sop_v07_runtime import source
        ingest(c, 'rollback', [], segments=[source(1, '已核对岗位')], final=True)
    claim = worker.queue.claim('rollback')
    result = worker.build_result(claim)
    original = worker.queue._publish
    def crash(*args):
        original(*args)
        raise RuntimeError('interrupt before commit')
    monkeypatch.setattr(worker.queue, '_publish', crash)
    with pytest.raises(RuntimeError):
        worker.queue.complete(claim, result)
    with service.store.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(outbox)) == 0
        assert db.scalar(select(func.count()).select_from(tasks)) == 1
    monkeypatch.setattr(worker.queue, '_publish', original)
    worker.queue.complete(claim, result)
    assert len(worker.queue.candidates()) == 1


def test_receiver_persists_before_ack_and_preserves_formal_result(tmp_path):
    path = tmp_path / 'inbox.db'
    bodies = []
    for seq, name in enumerate(('mainResultWithOmissions', 'supplementLiveResult', 'supplementResult',
                                'minutesWithSupplement', 'supplementResult', 'supplementLiveResult',
                                'minutesFailed'), 1):
        body = json.loads(json.dumps(EXAMPLES[name]['value']))
        body.update(event_id=f'e-{seq}', event_seq=seq)
        body['task'].update(task_id=f't-{seq}', meeting_id='m')
        bodies.append(body)
    for _ in range(2):
        with TestClient(receiver(path, 'receiver-key'), headers={'Authorization':'Bearer receiver-key'}) as c:
            for body in bodies:
                response = c.post('/api/v1/sop-provider/task-results', json=body)
                assert response.status_code == 204 and response.content == b''
                with sqlite3.connect(path) as db:
                    expected = f'e-{min(body["event_seq"], 4)}' if _ == 0 else 'e-4'
                    assert db.execute('SELECT event FROM projection').fetchone() == (expected,)
            conflict = {**bodies[1], 'task': {**bodies[1]['task'], 'processing_duration_ms': 999}}
            assert c.post('/api/v1/sop-provider/task-results', json=conflict).status_code == 409
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM events').fetchone() == (7,)
        assert db.execute('SELECT event FROM projection').fetchone() == ('e-4',)
