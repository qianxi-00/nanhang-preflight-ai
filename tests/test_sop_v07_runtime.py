from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings


BASE = '/api/v1/sop'
TOKEN = {'Authorization': 'Bearer integration-token'}
RULE = {
    'id': 'r1', 'name': '确认分工', 'sopStage': '协作确认', 'itemCategory': '协作确认',
    'ruleType': 'base', 'slot': '强制必讲', 'riskLevel': '中', 'coverageMode': 'any',
    'recognitionPoints': [{'name': '核对岗位', 'description': '明确负责核对的岗位'}],
    'recognitionPrompt': '确认核对岗位', 'source': '合成回放', 'schemaVersion': 'sop-v3', 'enabled': True,
}


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "test.db"}',
                               service_token='integration-token', main_review_min_segments=2,
                               supplement_review_min_segments=2))


@pytest.fixture
def client(app):
    with TestClient(app, headers=TOKEN) as client:
        yield client


def start(client, meeting, rules=None):
    return client.post(BASE + '/meetings/start', json={'meeting_id': meeting, 'rules': rules or [RULE]})


def ingest(client, meeting, seqs, phase='main', final=False, batch=None, segments=None):
    return client.post(BASE + '/transcripts', json={
        'meeting_id': meeting, 'phase': phase, 'batch_id': batch or str(uuid4()), 'is_final': final,
        'segments': segments if segments is not None else [
            {'segment_id': f'{phase}-{seq}', 'seq': seq, 'text': f'已确认第{seq}条。', 'speaker_id': None}
            for seq in seqs
        ],
    })


def end(client, meeting, last_seq):
    return client.post(f'{BASE}/meetings/{meeting}/main/end', json={'last_seq': last_seq})


def minutes(client, meeting, supplement_used):
    return client.post(f'{BASE}/meetings/{meeting}/minutes/generate', json={
        'meeting_info': {'flight_no': 'DEMO01', 'flight_date': '2026-11-24', 'supplement_used': supplement_used},
    })


def test_receipt_replay_is_durable_and_atomic(client, app):
    meeting = 'durable-receipt'
    opened = start(client, meeting)
    assert opened.status_code == 201
    replay = start(client, meeting)
    assert replay.status_code == 200 and replay.json() == opened.json()
    changed = {**RULE, 'coverageMode': 'all'}
    assert start(client, meeting, [changed]).json()['code'] == 'SNAPSHOT_CONFLICT'
    failure = ingest(client, meeting, [1, 3], batch='a')
    assert failure.status_code == 409
    assert failure.json()['next_expected_seq'] == 1
    accepted = ingest(client, meeting, [1, 2], batch='a')
    assert accepted.status_code == 200 and accepted.json()['through_seq'] == 2
    assert ingest(client, meeting, [3], batch='a').json()['code'] == 'BATCH_ID_CONFLICT'
    assert ingest(client, meeting, [3], batch='b').status_code == 200
    assert end(client, meeting, 4).json()['next_expected_seq'] == 4
    assert end(client, meeting, 2).json()['code'] == 'LAST_SEQ_MISMATCH'
    task = end(client, meeting, 3)
    assert task.status_code == 202
    assert end(client, meeting, 3).json() == task.json()
    assert end(client, meeting, 2).json()['code'] == 'OPERATION_INPUT_CONFLICT'
    assert ingest(client, meeting, [4]).json()['code'] == 'PHASE_FINALIZED'
    with TestClient(create_app(app.state.settings), headers=TOKEN) as restarted:
        assert ingest(restarted, meeting, [1, 2], batch='a').json() == {**accepted.json(), 'ack': 'duplicate'}
        queued = restarted.get(f'{BASE}/tasks/{task.json()["task_id"]}').json()
        assert queued == {key: value for key, value in task.json().items() if key != 'poll_after_ms'}


def test_requests_fail_without_echoing_raw_text(client):
    meeting = 'validation'
    item = {'segment_id': 'm-1', 'seq': 1, 'text': 'DO-NOT-ECHO-ME'}
    with TestClient(client.app) as unauthorized:
        ret = start(unauthorized, meeting)
        assert ret.status_code == 401 and set(ret.json()) == {
            'code', 'message', 'meeting_id', 'request_id', 'next_expected_seq',
        }
    assert start(client, meeting).status_code == 201
    for patch in ({}, {'speaker_id': '  '}, {'speaker_id': None, 'audio_start_ms': 5},
                  {'speaker_id': None, 'audio_start_ms': 5, 'audio_end_ms': 4}, {'speaker_id': None, 'seq': True}):
        bad = ingest(client, meeting, [], segments=[{**item, **patch}])
        assert bad.status_code == 422 and 'DO-NOT-ECHO-ME' not in bad.text
    assert ingest(client, meeting, list(range(1, 22))).status_code == 413
    assert end(client, meeting, 0).json()['code'] == 'EMPTY_MAIN_TRANSCRIPT'
    assert ingest(client, meeting, [1], phase='supplement').json()['code'] == 'MAIN_RESULT_NOT_READY'
    assert minutes(client, meeting, False).json()['code'] == 'MAIN_RESULT_NOT_READY'
    assert ingest(client, meeting, [], segments=[{**item, 'speaker_id': None}]).status_code == 200
    assert ingest(client, meeting, [1]).json()['code'] == 'SEGMENT_OVERLAP'


def test_rule_snapshot_validation_and_task_visibility(client):
    for rules in ([RULE, RULE], [{**RULE, 'enabled': False}], [{**RULE, 'ruleType': 'unknown'}]):
        assert start(client, 'rules', rules).status_code == 422
    rule = deepcopy(RULE)
    rule['recognitionPoints'] *= 2
    assert start(client, 'rules', [rule]).status_code == 422
    assert start(client, 'rules').status_code == 201
    assert start(client, 'rules-dynamic', [{**RULE, 'id': 'sop-dyn-01', 'ruleType': 'dynamic'}]).status_code == 201
    assert start(client, 'rules-dynamic-risk', [{
        **RULE, 'id': 'sop-dyn-02', 'ruleType': 'dynamic', 'associatedRiskPoint': '颠簸风险',
    }]).status_code == 201
    assert client.get(BASE + '/tasks/absent').status_code == 404


def test_schedule_wait_lease_takeover_and_manual_retry(tmp_path):
    from preflight_ai.modules.sop_review.v07_queue import Queue
    from preflight_ai.platform.sop_v07_store import LeaseLost, Store

    now = [1000.0]
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "lease.db"}',
                        service_token='integration-token', v07_lease_seconds=5, main_review_max_wait_seconds=180)
    store = Store(settings.database_url, clock=lambda: now[0])
    app = create_app(settings, store=store)
    queue = Queue(app.state.service)
    with TestClient(app, headers=TOKEN) as client:
        start(client, 'clock')
        ingest(client, 'clock', [1])
        now[0] += 179
        assert queue.candidates() == []
        now[0] += 1
        assert queue.candidates() == ['clock']
        live = queue.claim('clock')
        assert live['target'] == 1 and live['kind'] == 'main_live_review'
        assert client.get(f'{BASE}/tasks/{live["id"]}').status_code == 404
        ingest(client, 'clock', [2])
        assert queue.claim('clock') is None
        now[0] += 6
        assert queue.candidates() == ['clock']
        recovered = queue.claim('clock')
        assert recovered['id'] == live['id'] and recovered['lease'] != live['lease']
        with pytest.raises(LeaseLost):
            queue.fail(live, 'MODEL_TIMEOUT', True)
        queue.fail(recovered, 'MODEL_TIMEOUT', True)
        final = end(client, 'clock', 2).json()
        claimed = queue.claim('clock')
        assert claimed['id'] == final['task_id'] and claimed['plan']['previous'] is None
        queue.fail(claimed, 'MODEL_TIMEOUT', True)
        failed = client.get(f'{BASE}/tasks/{final["task_id"]}').json()
        assert failed['error_code'] == 'MODEL_TIMEOUT' and failed['retryable']
        retry = end(client, 'clock', 2)
        assert retry.status_code == 202 and retry.json()['task_id'] != final['task_id']
        assert client.get(f'{BASE}/tasks/{final["task_id"]}').json() == failed


@pytest.mark.parametrize('optional_cap', [None, 1_200_000])
def test_model_request_limits_and_optional_task_budget(tmp_path, optional_cap):
    from preflight_ai.modules.sop_review.v07_queue import Queue

    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "budget.db"}',
                        service_token='integration-token', v07_model_max_calls=22)
    app = create_app(settings)
    queue = Queue(app.state.service)
    with TestClient(app, headers=TOKEN) as client:
        assert start(client, 'budget').status_code == 201
        assert ingest(client, 'budget', [1]).status_code == 200
        assert end(client, 'budget', 1).status_code == 202
    claim = queue.claim('budget')
    limits = claim['plan']['limits']
    assert (limits['context'], limits['output'], limits['tokens']) == (112_000, 32_768, None)
    accepted = 15 if optional_cap is not None else 22
    for _ in range(accepted):
        assert queue.store.reserve_call(claim, 80_000, limits['calls'], optional_cap) is None
    assert queue.store.reserve_call(claim, 80_000, limits['calls'], optional_cap) == 'TASK_BUDGET_EXHAUSTED'


def source(seq, text, phase='main'):
    return {'segment_id': f'{phase}-{seq}', 'seq': seq, 'text': text, 'speaker_id': 'test-role'}


def replay_model(key, prompt, payload, schema, **limits):
    def citation(segment):
        return {k: segment[k] for k in ('phase', 'seq', 'segment_id')} | {'quote': segment['text']}

    if payload.get('operation') in ('scan', 'reread'):
        matches = []
        for rule in payload['rules']:
            for point in rule['recognitionPoints']:
                scope = next((row for row in payload.get('point_context', [])
                              if (row['rule_id'], row['point_name']) == (rule['id'], point['name'])), None)
                if scope and 'segments' in scope:
                    parts = scope['segments']
                elif scope:
                    parts = [payload['segments'][i] for i in scope['segment_indexes']]
                else:
                    parts = payload['segments']
                evidence = [citation(seg) for seg in parts if point['name'] in seg['text']]
                matches.append({'point_code': point.get('point_code', point['name']),
                                'status': 'covered' if evidence else 'uncovered', 'explanation': '合成示例判定。',
                                'evidence': evidence, 'counterevidence': []})
        return schema.model_validate({'points': matches})
    if payload.get('operation') == 'final_conflict_recheck':
        point = payload['rules'][0]['recognitionPoints'][0]
        evidence = [citation(seg) for seg in payload['segments'] if point['name'] in seg['text']]
        return schema.model_validate({
            'status': 'covered' if evidence else 'uncovered', 'explanation': '合成冲突复核判定。',
            'evidence': evidence, 'counterevidence': [],
        })
    if payload.get('operation') == 'minutes_route':
        return schema.model_validate({'routes': []})
    if 'include_other' in payload:
        return schema.model_validate({'candidates': []})
    if 'coverage_evidence' in payload:
        return schema.model_validate({'blocks': [
            {'phase': ref['phase'], 'kind': 'paragraph', 'text': ref['quote'],
             'evidence': [{k: ref[k] for k in ('phase', 'seq', 'segment_id')}]}
            for ref in payload['coverage_evidence']
        ]})
    raise AssertionError('Unexpected model request')


@pytest.mark.parametrize('use_supplement', [False, True])
def test_worker_publishes_coverage_and_minutes_via_http(app, client, use_supplement):
    from preflight_ai.app.v07_worker import Worker

    meeting = 'with-supplement' if use_supplement else 'main-only'
    other = deepcopy(RULE)
    other.update(id='r2', name='清单签字', sopStage='安全必讲', coverageMode='all', recognitionPoints=[
        {'name': '复核清单', 'description': '确认复核清单'}, {'name': '签字确认', 'description': '确认已签字'},
    ])
    rules = [RULE, other] if use_supplement else [RULE]
    worker = Worker(app.state.service, replay_model)
    assert start(client, meeting, rules).status_code == 201
    main_sources = [source(1, '已确认核对岗位。'), source(2, '已完成复核清单。')]
    assert ingest(client, meeting, [], segments=main_sources).status_code == 200
    assert worker.run_one()
    main_id = end(client, meeting, 2).json()['task_id']
    assert worker.run_one()
    main = client.get(f'{BASE}/tasks/{main_id}').json()
    assert main['status'] == 'succeeded', main
    assert main['result']['phase_final'] and main['result']['covered_rule_count'] == 1
    if use_supplement:
        assert main['result']['omitted_rule_ids'] == ['r2']
        assert main['result']['coverage_rate'] == 0.5
        live = ingest(client, meeting, [], phase='supplement', segments=[
            source(1, '已完成签字确认。', 'supplement'), source(2, '补录完毕。', 'supplement'),
        ]).json()
        assert live['through_seq'] == 2 and worker.run_one()
        intermediate = client.get(f'{BASE}/tasks/{live["review_task_id"]}').json()
        assert intermediate['status'] == 'succeeded', intermediate
        assert intermediate['result']['phase_final'] is False
        assert intermediate['result']['coverage_rate'] == 1
        final = ingest(client, meeting, [], phase='supplement', final=True).json()
        assert final['review_task_id'] != live['review_task_id']
    request = minutes(client, meeting, use_supplement)
    assert request.status_code == 202
    task_id = request.json()['task_id']
    if use_supplement:
        assert worker.run_one()
        completed = client.get(f'{BASE}/tasks/{final["review_task_id"]}').json()
        assert completed['status'] == 'succeeded' and completed['result']['phase_final'] is True, completed
    assert worker.run_one()
    completed = client.get(f'{BASE}/tasks/{task_id}').json()
    assert completed['status'] == 'succeeded', completed
    result = completed['result']
    assert result['final_sop_coverage']['phase_scope'] == 'final'
    assert result['final_sop_coverage']['coverage_rate'] == 1
    assert result['main_omitted_rule_ids'] == (['r2'] if use_supplement else [])
    assert bool(result['minutes']['supplement_sections']) is use_supplement
    assert 'speaker_id' not in str(result['minutes'])
    assert minutes(client, meeting, use_supplement).status_code == 200
