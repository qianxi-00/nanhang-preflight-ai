import ast
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from preflight_ai.app.v07_api import problem_response
from preflight_ai.app.v07_worker import Worker
from preflight_ai.modules.sop_review.v07_service import MESSAGES, Problem
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model, source


@pytest.mark.parametrize('mismatch', ['snapshot', 'previous', 'seal', 'minutes'])
def test_inconsistent_completion_fails_once_without_advancing_state(tmp_path, mismatch):
    app = api(tmp_path)
    store = app.state.service.store
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'inconsistent')
        receipt = ingest(client, 'inconsistent', [], final=True, segments=[source(1, '尚未开始。')]).json()
        task_id = receipt['review_task_id']
        if mismatch == 'minutes':
            assert worker.run_one()
            task_id = client.post(f'{BASE}/meetings/inconsistent/minutes/generate',
                                  json={'supplement_used': False}).json()['task_id']
        claim = worker.queue.claim('inconsistent')
        result = worker.build_result(claim)
        with store.transaction() as conn:
            meeting = store.meeting(conn, 'inconsistent')
            state = meeting['state']
            if mismatch == 'snapshot':
                store.save_task(conn, task_id, plan={**claim['plan'], 'snapshot_id': 'different'})
            elif mismatch == 'previous':
                state['main']['latest'] = 'different'
            elif mismatch == 'seal':
                state['main']['sealed'] = 2
            else:
                state['operations']['minutes_generate']['task_id'] = 'different'
            store.save_state(conn, 'inconsistent', state)
        worker.queue.complete(claim, result)
        failed = client.get(f'{BASE}/tasks/{task_id}').json()
        assert (failed['status'], failed['error_code'], failed['retryable']) == ('failed', 'INTERNAL_ERROR', False)
        with store.engine.connect() as conn:
            after = store.meeting(conn, 'inconsistent')['state']
            assert after['main'] == state['main'] and after['effective'] == state['effective']
            events = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all()
        assert len(events) == 1 and events[0]['task'] == failed


def test_unknown_problem_code_still_has_a_generic_response():
    reply = problem_response('req-synthetic', Problem(503, 'FUTURE_CODE'))
    assert reply.status_code == 503
    assert '服务暂不可用' in reply.body.decode()


def test_every_literal_problem_code_has_a_public_message():
    root = Path(__file__).resolve().parents[1] / 'src/preflight_ai'
    codes = set()
    for path in root.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'Problem':
                if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    codes.add(node.args[1].value)
    assert codes <= MESSAGES.keys()
