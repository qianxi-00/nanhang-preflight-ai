import json
import os
import sys
from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from preflight_ai.app import v07_worker
from preflight_ai.app.v07_worker import Worker
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model
from preflight_ai.platform.sop_v07_store import LeaseLost, artifacts, outbox
from test_dify_model import FORM, INFO, envelope, gateway, posts
from test_sop_v07_runtime import BASE, TOKEN, ingest, replay_model, source
from test_sop_v08_runtime import api, open_meeting


VERSION = '49c78d56-1b10-4b6b-994a-bfe3629499a7'
OTHER_VERSION = '0b7d7d62-3c0e-4f1e-9a51-5d0f6a1c2e3b'
DIFY_BASE = 'https://dify.example.test/v1'
PROFILE = 'synthetic-profile-v1'


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    for name in list(os.environ):
        if name.lower() in Settings.model_fields:
            monkeypatch.delenv(name)

    def refuse_network(*args, **kwargs):
        raise AssertionError('SOP Dify integration tests must stay offline')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', refuse_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', refuse_network)


def configured_api(tmp_path, **overrides):
    return api(tmp_path, **{
        'model_backend': 'dify_workflow', 'model_name': 'synthetic-model',
        'dify_base_url': DIFY_BASE + '/', 'dify_api_key': 'synthetic-dify-key',
        'dify_workflow_id': VERSION, 'dify_profile_id': PROFILE,
        'model_api_key': 'synthetic-openai-key', 'v07_lease_seconds': 5,
        **overrides,
    })


def synthetic_answer(payload):
    operation = payload.get('operation')
    if operation in ('scan', 'reread'):
        evidence = [
            {key: segment[key] for key in ('phase', 'seq', 'segment_id')} | {'quote': segment['text']}
            for segment in payload['segments'] if '核对岗位' in segment['text']
        ]
        code = payload['rules'][0]['recognitionPoints'][0].get('point_code', 'P01')
        return {'points': [dict(point_code=code,
                                status='covered' if evidence else 'uncovered', explanation='合成离线判定。',
                                evidence=evidence, counterevidence=[])]}
    if operation == 'final_conflict_recheck':
        evidence = [
            {key: segment[key] for key in ('phase', 'seq', 'segment_id')} | {'quote': segment['text']}
            for segment in payload['segments'] if '核对岗位' in segment['text']
        ]
        return {
            'status': 'covered' if evidence else 'uncovered', 'explanation': '合成原文明示核对岗位。',
            'evidence': evidence, 'counterevidence': [],
        }
    if operation == 'minutes_route':
        return {'routes': []}
    if 'include_other' in payload:
        return {'candidates': []}
    if 'coverage_evidence' in payload:
        return {'blocks': [
            {'phase': ref['phase'], 'kind': 'paragraph', 'text': ref['quote'],
             'evidence': [{key: ref[key] for key in ('phase', 'seq', 'segment_id')}]}
            for ref in payload['coverage_evidence']
        ]}
    raise AssertionError(f'Unexpected synthetic operation: {operation}')


@contextmanager
def dify_gateway(settings, respond=synthetic_answer):
    sent = []

    def handler(request):
        sent.append(request)
        if request.method == 'GET':
            body = {'/v1/info': INFO, '/v1/parameters': {'user_input_form': FORM}}[request.url.path]
            return httpx.Response(200, json=body)
        assert (request.method, str(request.url)) == ('POST', f'{DIFY_BASE}/workflows/{VERSION}/run')
        body = json.loads(request.content)
        assert body['response_mode'] == 'blocking' and body['user'] == 'preflight-ai-test'
        payload = json.loads(body['inputs']['user_content'])
        if payload == {'sample': '合成'}:
            return httpx.Response(200, json=envelope())
        result = respond(payload)
        return result if isinstance(result, httpx.Response) else httpx.Response(
            200, json=envelope(text=json.dumps(result, ensure_ascii=False)),
        )

    model = create_structured_model(settings, http_client=httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False,
    ))
    try:
        yield model, sent
    finally:
        model.close()


@pytest.mark.parametrize(('backend', 'expected'), [
    ('openai', {'backend': 'openai'}),
    ('dify_workflow', {
        'backend': 'dify_workflow', 'base': DIFY_BASE, 'workflow_id': VERSION,
        'profile_id': PROFILE, 'contract': 'nanhang-model-v1',
    }),
])
def test_claim_freezes_a_credential_free_binding_and_recovery_keeps_it(tmp_path, backend, expected):
    app = configured_api(tmp_path, model_backend=backend)
    service = app.state.service
    clock = [1000.0]
    service.store.clock = lambda: clock[0]
    queue = Queue(service)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'binding').status_code == 201
        receipt = ingest(client, 'binding', [1], final=True).json()
        claim = queue.claim('binding')
        assert claim['id'] == receipt['review_task_id']
        assert claim['plan']['model_binding'] == expected
        frozen = json.loads(json.dumps(claim['plan']))
        assert service.settings.dify_api_key.get_secret_value() not in json.dumps(frozen)
        assert service.settings.model_api_key.get_secret_value() not in json.dumps(frozen)
        service.settings.dify_base_url = 'https://other.example.test/v1'
        service.settings.dify_workflow_id = OTHER_VERSION
        service.settings.dify_profile_id = 'synthetic-profile-v2'
        service.settings.model_backend = 'openai' if backend == 'dify_workflow' else 'dify_workflow'
        clock[0] += 6
        recovered = queue.claim('binding')
        assert recovered['id'] == claim['id']
        assert recovered['lease'] != claim['lease'] and recovered['recoveries'] == 1
        assert recovered['plan'] == frozen
        with service.store.engine.connect() as conn:
            assert service.store.task(conn, claim['id'])['plan'] == frozen
        assert client.get(f"{BASE}/tasks/{claim['id']}").json()['status'] == 'running'


@pytest.mark.parametrize(('field', 'value'), [
    ('dify_base_url', 'https://other.example.test/v1'),
    ('dify_workflow_id', OTHER_VERSION),
    ('dify_profile_id', 'synthetic-profile-v2'),
    ('model_backend', 'openai'),
    ('model_name', 'synthetic-other-model'),
])
@pytest.mark.parametrize('boundary', ['execute', 'complete', 'recovery'])
def test_configuration_drift_rejects_work_without_advancing_the_meeting(tmp_path, field, value, boundary):
    app = configured_api(tmp_path)
    service = app.state.service
    clock = [1000.0]
    service.store.clock = lambda: clock[0]
    worker = Worker(service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'drift').status_code == 201
        receipt = ingest(client, 'drift', [], final=True, segments=[source(1, '已经核对岗位。')]).json()
        claim = worker.queue.claim('drift')
        frozen = json.loads(json.dumps(claim['plan']))
        if boundary == 'complete':
            result = worker.build_result(claim)
        setattr(service.settings, field, value)
        if boundary == 'recovery':
            clock[0] += 6
            stale = claim
            claim = worker.queue.claim('drift')
            assert claim['plan'] == frozen
            with pytest.raises(LeaseLost):
                worker.queue.complete(stale, {})
        if boundary == 'complete':
            worker.queue.complete(claim, result)
        else:
            worker.execute(claim)
        task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        reruns = int(boundary != 'complete')
        if reruns:
            assert task['status'] == 'queued'
            with service.store.engine.connect() as conn:
                pending = service.store.task(conn, claim['id'])
            assert {key: value for key, value in pending['plan'].items() if key != 'reruns'} == frozen
            assert len(pending['plan']['reruns']) == 1
            clock[0] += service.settings.v08_final_rerun_delay_seconds + 1
            assert worker.run_one()
            task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        assert (task['status'], task.get('error_code'), task.get('retryable')) == (
            'failed', 'MODEL_CONFIGURATION_CHANGED', True,
        ), task
        assert 'result' not in task and 'next_minutes_task_id' not in task
        with service.store.engine.connect() as conn:
            stored = service.store.task(conn, claim['id'])
            assert {key: value for key, value in stored['plan'].items() if key != 'reruns'} == frozen
            assert len(stored['plan'].get('reruns', [])) == reruns and stored['result'] is None
            if boundary != 'complete':
                assert stored['calls'] == 0 and stored['tokens'] == 0
                assert not conn.scalars(select(artifacts.c.body).where(artifacts.c.task_id == claim['id'])).all()
            state = service.store.meeting(conn, 'drift')['state']
            assert state['main']['reviewed'] == 0 and state['main']['latest'] is None
            assert state['main_baseline'] is None and state['effective'] is None
            events = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == claim['id'])).all()
        assert len(events) == 1 and events[0]['task'] == task
        assert not worker.run_one()


@pytest.mark.parametrize('backend', ['openai', 'dify_workflow'])
@pytest.mark.parametrize('boundary', ['execute', 'complete'])
def test_legacy_plan_only_continues_with_openai_even_after_recovery(tmp_path, backend, boundary):
    app = configured_api(tmp_path, model_backend='openai')
    service = app.state.service
    clock = [1000.0]
    service.store.clock = lambda: clock[0]
    worker = Worker(service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'legacy').status_code == 201
        receipt = ingest(client, 'legacy', [1], final=True).json()
        claim = worker.queue.claim('legacy')
        if boundary == 'complete':
            result = worker.build_result(claim)
        legacy = {key: value for key, value in claim['plan'].items() if key != 'model_binding'}
        with service.store.fenced(claim) as (conn, _, _):
            service.store.save_task(conn, claim['id'], plan=legacy)
        service.settings.model_backend = backend
        clock[0] += 6
        recovered = worker.queue.claim('legacy')
        assert recovered['plan'] == legacy and 'model_binding' not in recovered['plan']
        if boundary == 'complete':
            worker.queue.complete(recovered, result)
        else:
            worker.execute(recovered)
        task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        if backend == 'openai':
            assert task['status'] == 'succeeded', task
            assert task['result']['omitted_rule_ids'] == ['r1']
        else:
            if boundary == 'execute':
                assert task['status'] == 'queued'
                clock[0] += service.settings.v08_final_rerun_delay_seconds + 1
                assert worker.run_one()
                task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
                with service.store.engine.connect() as conn:
                    plan = service.store.task(conn, claim['id'])['plan']
                assert 'model_binding' not in plan
                assert {key: value for key, value in plan.items() if key != 'reruns'} == legacy
            assert (task['status'], task.get('error_code'), task.get('retryable')) == (
                'failed', 'MODEL_CONFIGURATION_CHANGED', True,
            ), task
            assert 'result' not in task


def test_worker_cli_probes_the_selected_dify_backend_and_closes_the_client(tmp_path, monkeypatch):
    settings = configured_api(tmp_path).state.settings
    sent, http = gateway(envelope())
    monkeypatch.setattr(v07_worker, 'Settings', lambda: settings)
    monkeypatch.setattr(sys, 'argv', ['v07_worker', '--probe-model'])
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: http)
    v07_worker.main()
    assert http.is_closed
    assert len(posts(sent)) == 1
    assert posts(sent)[0]['inputs']['output_tokens'] == 512
    assert json.loads(posts(sent)[0]['inputs']['user_content']) == {'sample': '合成'}


@pytest.mark.parametrize('phase', ['main', 'supplement'])
def test_dify_worker_runs_sop_final_adjudication_and_minutes_with_the_existing_contract(tmp_path, phase):
    app = configured_api(tmp_path, v07_model_output_tokens=1024)
    service = app.state.service
    line = '已经核对岗位，由甲组负责。'

    def miss_final_scan(payload):
        result = synthetic_answer(payload)
        if payload.get('operation') == 'scan' and payload['phase'] == 'final':
            result['points'][0].update(status='uncovered', evidence=[])
        return result

    with dify_gateway(service.settings, miss_final_scan) as (model, sent), TestClient(app, headers=TOKEN) as client:
        worker = Worker(service, model)
        assert open_meeting(client, 'workflow').status_code == 201

        def seal(source_phase, text):
            receipt = ingest(client, 'workflow', [], phase=source_phase, final=True,
                             segments=[source(1, text, source_phase)])
            assert receipt.status_code == 200 and worker.run_one()
            task = client.get(f"{BASE}/tasks/{receipt.json()['review_task_id']}").json()
            assert task['status'] == 'succeeded', task
            return task

        sealed = seal('main', line if phase == 'main' else '现在开始。')
        if phase == 'supplement':
            assert sealed['result']['omitted_rule_ids'] == ['r1']
            sealed = seal('supplement', line)
        assert sealed['result']['coverage_rate'] == 1
        assert worker.run_one()
        task = client.get(f"{BASE}/tasks/{sealed['next_minutes_task_id']}").json()
        assert task['status'] == 'succeeded', task
        final = task['result']['final_sop_coverage']
        assert final['phase_scope'] == 'final' and final['coverage_rate'] == 1
        assert final['rules'][0]['covered_by'] == phase and final['omitted_rule_ids'] == []
        sections = 'supplement_sections' if phase == 'supplement' else 'sections'
        anchors = [ref for section in task['result']['minutes'][sections] for topic in section['topics']
                   for block in topic['blocks'] for ref in block['evidence']]
        assert any((ref['phase'], ref['segment_id'], ref['seq'], ref['quote']) == (
            phase, f'{phase}-1', 1, line,
        ) for ref in anchors)
        assert client.get(f"{BASE}/tasks/{sealed['task_id']}").json() == sealed
        assert not worker.run_one()
        bodies = posts(sent)
        payloads = [json.loads(body['inputs']['user_content']) for body in bodies]
        assert sum(payload == {'sample': '合成'} for payload in payloads) == 1
        assert any(payload.get('operation') == 'scan' and payload['phase'] == phase for payload in payloads)
        assert any(payload.get('operation') == 'final_conflict_recheck' for payload in payloads)
        assert any(payload.get('operation') == 'minutes_route' or 'include_other' in payload for payload in payloads)
        assert any('coverage_evidence' in payload for payload in payloads)
        assert [body['inputs']['output_tokens'] for body in bodies] == [512] + [1024] * (len(bodies) - 1)
        with service.store.engine.connect() as conn:
            events = conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all()
            assert events[-1]['event_type'] == 'minutes.final' and events[-1]['task'] == task
            assert len(events) == (2 if phase == 'main' else 3)
            for event in events:
                stored = service.store.task(conn, event['task']['task_id'])
                assert stored['calls'] > 0 and stored['tokens'] > 0
                assert stored['plan']['model_binding'] == {
                    'backend': 'dify_workflow', 'base': DIFY_BASE, 'workflow_id': VERSION,
                    'profile_id': PROFILE, 'contract': 'nanhang-model-v1',
                }


@pytest.mark.parametrize(('failure', 'code', 'attempts'), [
    ('timeout', 'MODEL_TIMEOUT', 5),
    ('unavailable', 'MODEL_UNAVAILABLE', 5),
    ('profile', 'MODEL_CONFIGURATION_CHANGED', 1),
    ('invalid_schema', 'MODEL_INVALID_OUTPUT', 1),
])
def test_failed_dify_results_are_not_cached_and_verified_results_resume_after_lease_recovery(
        tmp_path, monkeypatch, failure, code, attempts):
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', lambda delay: None)
    app = configured_api(tmp_path, v07_model_global=1)
    service = app.state.service
    clock = [1000.0]
    service.store.clock = lambda: clock[0]
    failing = True

    def respond(payload):
        if not failing:
            return synthetic_answer(payload)
        if failure == 'timeout':
            raise httpx.ReadTimeout('synthetic timeout')
        if failure == 'unavailable':
            return httpx.Response(503, json={'code': 'synthetic_unavailable'})
        if failure == 'profile':
            return httpx.Response(200, json=envelope(profile_id='synthetic-other-profile'))
        return {}

    with dify_gateway(service.settings, respond) as (model, sent), TestClient(app, headers=TOKEN) as client:
        worker = Worker(service, model)
        assert open_meeting(client, 'resume').status_code == 201
        receipt = ingest(client, 'resume', [1], final=True).json()
        claim = worker.queue.claim('resume')
        with pytest.raises(ExecutionError) as caught:
            worker.build_result(claim)
        assert (caught.value.code, caught.value.retryable) == (code, True)
        with service.store.engine.connect() as conn:
            stored = service.store.task(conn, claim['id'])
            assert stored['calls'] == attempts and stored['result'] is None
            assert not conn.scalars(select(artifacts.c.body).where(artifacts.c.task_id == claim['id'])).all()
        assert len(posts(sent)) == attempts + 1
        failing = False
        clock[0] += 6
        recovered = worker.queue.claim('resume')
        assert recovered['plan'] == claim['plan'] and recovered['recoveries'] == 1
        result = worker.build_result(recovered)
        call_count = len(posts(sent))
        assert worker.build_result(recovered) == result
        assert len(posts(sent)) == call_count == attempts + 2
        with pytest.raises(LeaseLost):
            worker.queue.complete(claim, result)
        worker.queue.complete(recovered, result)
        task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        assert task['status'] == 'succeeded' and task['result']['omitted_rule_ids'] == ['r1'], task
        with service.store.engine.connect() as conn:
            stored = service.store.task(conn, claim['id'])
            assert stored['calls'] == attempts + 1
            assert conn.scalars(select(artifacts.c.body).where(artifacts.c.task_id == claim['id'])).all()


def test_dify_credentials_rotation_and_equivalent_base_keep_the_frozen_binding(tmp_path):
    app = configured_api(tmp_path)
    service = app.state.service
    with dify_gateway(service.settings) as (model, _), TestClient(app, headers=TOKEN) as client:
        worker = Worker(service, model)
        assert open_meeting(client, 'rotation').status_code == 201
        receipt = ingest(client, 'rotation', [1], final=True).json()
        claim = worker.queue.claim('rotation')
        service.settings.dify_api_key = SecretStr('rotated-synthetic-dify-key')
        service.settings.model_api_key = SecretStr('rotated-synthetic-openai-key')
        service.settings.dify_base_url = DIFY_BASE
        result = worker.build_result(claim)
        worker.queue.complete(claim, result)
        task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        assert task['status'] == 'succeeded', task


@pytest.mark.parametrize(('limits', 'code', 'calls'), [
    ({'v07_model_max_calls': 1}, 'TASK_BUDGET_EXHAUSTED', 1),
    ({'v07_model_max_tokens': 1024}, 'TASK_BUDGET_EXHAUSTED', 0),
])
def test_dify_worker_keeps_existing_call_token_and_input_budgets(tmp_path, limits, code, calls):
    app = configured_api(tmp_path, **limits)
    service = app.state.service

    def unavailable(payload):
        return httpx.Response(503, json={'code': 'synthetic_unavailable'})

    with dify_gateway(service.settings, unavailable) as (model, sent), TestClient(app, headers=TOKEN) as client:
        worker = Worker(service, model)
        assert open_meeting(client, 'budget').status_code == 201
        receipt = ingest(client, 'budget', [1], final=True).json()
        assert worker.run_one()
        task = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()
        assert (task['status'], task.get('error_code')) == ('failed', code), task
        assert 'result' not in task
        with service.store.engine.connect() as conn:
            assert service.store.task(conn, task['task_id'])['calls'] == calls
            assert not conn.scalars(select(artifacts.c.body).where(artifacts.c.task_id == task['task_id'])).all()
        assert len(posts(sent)) == (calls + 1 if calls else 0)


def test_dify_worker_splits_all_confirmed_text_to_fit_the_existing_input_budget(tmp_path):
    app = configured_api(tmp_path, v07_model_context_tokens=16_000)
    service = app.state.service
    text = '合成核验正文。' * 3000
    with dify_gateway(service.settings) as (model, sent), TestClient(app, headers=TOKEN) as client:
        worker = Worker(service, model)
        assert open_meeting(client, 'windows').status_code == 201
        response = ingest(client, 'windows', [], final=True, segments=[source(1, text)])
        assert response.status_code == 200
        assert worker.run_one()
        task = client.get(f"{BASE}/tasks/{response.json()['review_task_id']}").json()
        assert task['status'] == 'succeeded' and task['result']['omitted_rule_ids'] == ['r1'], task
        inputs = [body['inputs'] for body in posts(sent)][1:]
        assert len(inputs) > 1
        spans = []
        for packet in inputs:
            payload = json.loads(packet['user_content'])
            assert payload['operation'] == 'scan'
            for part in payload['segments']:
                assert part['text'] == text[part['source_start']:part['source_end']]
                spans.append((part['source_start'], part['source_end']))
        cursor = 0
        for start, end in sorted(spans):
            assert start <= cursor
            cursor = max(cursor, end)
        assert cursor == len(text)
