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
        if operation == 'final_conflict_recheck':
            if budget_exhausted:
                raise ExecutionError('TASK_BUDGET_EXHAUSTED')
            assert limits.get('capability') == 'sop_final_review'
            assert payload['conflict_kind'] == 'revoked'
            baseline_ev, = payload['baseline_judgment']['evidence']
            assert (baseline_ev['phase'], baseline_ev['segment_id'], baseline_ev['seq'], baseline_ev['quote']) == (
                phase, f'{phase}-1', 1, line,
            )
            return schema.model_validate({
                'status': 'covered', 'explanation': '原文明确了核对岗位和负责组。',
                'evidence': [baseline_ev], 'counterevidence': [],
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


def test_worker_uses_smaller_final_group_max_points_and_threads_asr_glossary(tmp_path):
    rules = [{
        'id': f'r{i}', 'name': f'规则{i}', 'sopStage': f'阶段{i % 4}', 'itemCategory': f'类{i % 4}',
        'ruleType': 'base', 'slot': '强制必讲', 'riskLevel': '中', 'coverageMode': 'any',
        'recognitionPoints': [{'name': f'点{i}', 'description': f'描述{i}'}],
        'recognitionPrompt': '核对', 'source': '合成', 'schemaVersion': 'sop-v3', 'enabled': True,
    } for i in range(1, 14)]

    app = api(
        tmp_path,
        model_name='synthetic-replay-v1',
        v07_model_provider='openai',
        sop_group_max_points=15,
        sop_final_group_max_points=8,
        asr_glossary={'自定热词': '标准热词'},
    )
    scan_calls = []

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'scan':
            scan_calls.append((payload['phase'], sum(len(r['recognitionPoints']) for r in payload['rules']), prompt))
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        meeting = 'worker-final-batch'
        res = client.post(f'{BASE}/meetings/start', json={
            'meeting_id': meeting,
            'meeting_info': {'flight_no': 'CZ3001', 'flight_date': '2026-12-04'},
            'rules': rules,
        })
        assert res.status_code == 201
        line = ' '.join(f'点{i}' for i in range(1, 14))
        resp = ingest(client, meeting, [], phase='main', final=True, segments=[source(1, line, 'main')])
        assert resp.status_code == 200
        assert worker.run_one()  # main_final
        assert worker.run_one()  # minutes (runs phase='final' independent review)

    main_scans = [c for c in scan_calls if c[0] == 'main']
    final_scans = [c for c in scan_calls if c[0] == 'final']
    assert [pts for _, pts, _ in main_scans] == [13]
    assert len(final_scans) == 2 and all(pts <= 8 for _, pts, _ in final_scans)
    assert sum(pts for _, pts, _ in final_scans) == 13
    assert all('「九测」→「酒测」' in prompt and '「自定热词」→「标准热词」' in prompt for _, _, prompt in scan_calls)
