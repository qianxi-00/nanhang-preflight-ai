"""A missed positive after sealing must reach adjudication before minutes are published."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from preflight_ai.app.v07_worker import Worker
from preflight_ai.platform.sop_v07_model import ExecutionError
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v07_runtime import BASE, TOKEN, ingest, replay_model, source
from test_sop_v08_runtime import api, open_meeting


def test_final_worker_rejects_unsealed_stage_before_spending_any_calls():
    from preflight_ai.app.v07_worker import review_coverage
    from preflight_ai.modules.sop_review.v07_review import ReviewError
    from test_sop_v07_review import ModelDouble, answer_each, judgment, rule, segment

    runtime = ModelDouble(lambda p: answer_each(p, lambda name: judgment()))
    with pytest.raises(ReviewError, match='sealed'):
        review_coverage(runtime=runtime, rules=[rule('r', ['核对'])], segments=[segment(1, '准备。')],
                        phase='final', through_seq=1, phase_seal=True, main_baseline={'phase_final': False})
    assert not runtime.calls


@pytest.mark.parametrize('phase', ['main', 'supplement'])
@pytest.mark.parametrize('budget_exhausted', [False, True])
def test_minutes_resolves_a_lost_stage_positive_before_publication(tmp_path, phase, budget_exhausted):
    app = api(tmp_path)
    meeting = 'evidence-review'
    line = '已经核对岗位，由甲组负责。'

    def model(key, prompt, payload, schema, **limits):
        operation = payload.get('operation')
        if operation == 'scan' and payload['phase'] == 'final':
            code = payload['rules'][0]['recognitionPoints'][0]['point_code']
            return schema.model_validate({'points': [dict(point_code=code, status='uncovered',
                                                        explanation='未召回相关段落。', evidence=[], counterevidence=[])]})
        if operation == 'final_main_search':
            return replay_model(key, prompt, {**payload, 'operation': 'scan'}, schema, **limits)
        if operation == 'final_evidence_reread':
            if budget_exhausted:
                raise ExecutionError('TASK_BUDGET_EXHAUSTED')
            candidate, = payload['prior_candidates']
            assert (candidate['phase'], candidate['segment_id'], candidate['seq'], candidate['quote']) == (
                phase, f'{phase}-1', 1, line,
            )
            return schema.model_validate({
                'status': 'covered', 'explanation': '原文明确了核对岗位和负责组。',
                'old_checks': [dict(
                    group_id=candidate['candidate_id'], disposition='supports', reason='负责组明确。', counterevidence=[],
                )],
                'additional_evidence': [],
            })
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, meeting).status_code == 201
        def seal(source_phase, text):
            response = ingest(client, meeting, [], phase=source_phase, final=True,
                              segments=[source(1, text, source_phase)])
            assert response.status_code == 200 and worker.run_one()
            return client.get(f"{BASE}/tasks/{response.json()['review_task_id']}").json()

        sealed = seal('main', line if phase == 'main' else '现在开始。')
        if phase == 'supplement':
            assert sealed['result']['omitted_rule_ids'] == ['r1']
            sealed = seal('supplement', line)
        assert sealed['result']['coverage_rate'] == 1
        assert worker.run_one()
        task = client.get(f"{BASE}/tasks/{sealed['next_minutes_task_id']}").json()
        if budget_exhausted:
            assert (task['status'], task.get('error_code')) == ('failed', 'TASK_BUDGET_EXHAUSTED'), task
            assert 'result' not in task
        else:
            assert task['status'] == 'succeeded', task
            final = task['result']['final_sop_coverage']
            assert final['coverage_rate'] == 1, final
            assert final['rules'][0]['covered_by'] == phase
            sections = 'supplement_sections' if phase == 'supplement' else 'sections'
            anchors = [ref for section in task['result']['minutes'][sections] for topic in section['topics']
                       for block in topic['blocks'] for ref in block['evidence']]
            assert any((ref['phase'], ref['quote']) == (phase, line) for ref in anchors)
        assert client.get(f"{BASE}/tasks/{sealed['task_id']}").json() == sealed
        assert not worker.run_one()
        with worker.store.engine.connect() as conn:
            events = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task['task_id'])).all()
        assert len(events) == 1 and events[0]['task'] == task
