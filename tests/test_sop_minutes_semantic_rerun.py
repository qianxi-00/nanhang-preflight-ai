from copy import deepcopy
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker
from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from preflight_ai.platform.sop_v07_runtime import TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost, attempts, outbox
from test_sop_v07_minutes import Replay, data, paragraph, route_item, rule
from test_sop_v07_postgres import postgres_store
from test_sop_v07_runtime import RULE
from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, replay_model, source


@pytest.fixture(params=['sqlite', 'postgres'])
def minutes_app(request, tmp_path):
    if request.param == 'postgres':
        settings, store = request.getfixturevalue('postgres_store')
        settings = settings.model_copy(update={'v08_final_rerun_delay_seconds': 0})
        return create_app(settings, store=store, protocol='0.8.0')
    return api(tmp_path, v08_final_rerun_delay_seconds=0)


@pytest.mark.parametrize(('recovers', 'resume_success'), [(True, False), (False, False), (True, True)])
@pytest.mark.parametrize('failure_timing', ['semantic', 'deadline'])
def test_cached_minutes_failure_gets_a_bounded_fresh_attempt(
        minutes_app, recovers, resume_success, failure_timing, monkeypatch):
    app = minutes_app
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    ticks = [100.0]
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_queue.monotonic', lambda: ticks[0])
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: ticks[0])
    calls = []
    corrected = [False]
    transcript = source(1, '核对岗位：备用终端的位置是哪里？')
    question = {**transcript, 'phase': 'main'}
    omitted_rule = {
        **deepcopy(RULE),
        'id': 'r_omitted',
        'name': '未覆盖检查项',
        'recognitionPoints': [{'name': '未覆盖点', 'description': '未覆盖点'}],
    }

    def model(key, prompt, payload, schema, **limits):
        calls.append(deepcopy(payload))
        if payload.get('operation') == 'minutes_route':
            if failure_timing == 'semantic' and not corrected[0]:
                return schema.model_validate({'routes': [route_item('r1', main_seqs=[999])]})
            return schema.model_validate({'routes': [route_item('r1', main_seqs=[1])]})
        if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
            if failure_timing == 'deadline' and not corrected[0]:
                raise MinutesError('INVALID_EVIDENCE', 'simulated unrecovered post-deadline error', retryable=True)
            block = paragraph(question)
            return schema.model_validate({'blocks': [block]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'semantic-rerun', [RULE, omitted_rule]).status_code == 201
        receipt = ingest(client, 'semantic-rerun', [], final=True, segments=[transcript]).json()
        assert worker.run_one()
        assert client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()['status'] == 'succeeded'
        response = client.post(f'{BASE}/meetings/semantic-rerun/minutes/generate', json={'supplement_used': False})
        assert response.status_code == 202
        task_id = response.json()['task_id']
        stale = worker.queue.claim('semantic-rerun')
        expired = []
        if failure_timing == 'deadline':
            save = store.save_artifact
            target = sha256(b'minutes/v12/aligned/routed').hexdigest()

            def save_then_expire(claim, key, value):
                saved = save(claim, key, value)
                if claim['id'] == task_id and key == target and not expired:
                    assert value
                    expired.append(True)
                    clock[0] = claim['started_at'] + claim['plan']['deadline_seconds']
                    ticks[0] += claim['plan']['deadline_seconds']
                return saved

            monkeypatch.setattr(store, 'save_artifact', save_then_expire)
        worker.execute(stale)
        if failure_timing == 'deadline':
            assert expired
            assert worker.queue.claim('semantic-rerun') is None
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        with store.engine.connect() as conn:
            first = store.task(conn, task_id)
            frozen = {key: value for key, value in first['plan'].items() if key != 'reruns'}
            assert conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all() == []
        before = len(calls)
        review_calls = [payload for payload in calls if payload.get('operation') in ('scan', 'reread')]
        corrected[0] = recovers
        restarted = Worker(app.state.service, model)
        current = restarted.queue.claim('semantic-rerun')
        assert current['id'] == task_id and current['lease'] != stale['lease']
        with pytest.raises(LeaseLost):
            TaskRuntime(store, stale, worker.slots, model).memo('stale-write', lambda: {'unsafe': True})
        with pytest.raises(LeaseLost):
            worker.queue.complete(stale, {'unsafe': True})
        if resume_success:
            built = restarted.build_result(current)
            assert built['minutes']['sections']
            after_build = len(calls)
            clock[0] = current['lease_until']
            replacement = restarted.queue.claim('semantic-rerun')
            assert replacement['id'] == task_id and replacement['recoveries'] == 1
            with pytest.raises(LeaseLost):
                restarted.queue.complete(current, built)
            restarted.execute(replacement)
            assert len(calls) == after_build
        else:
            restarted.execute(current)
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == ('succeeded' if recovers else 'failed'), terminal
        assert len(calls) > before
        assert [payload for payload in calls if payload.get('operation') in ('scan', 'reread')] == review_calls
        with store.engine.connect() as conn:
            finished = store.task(conn, task_id)
            published = conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all()
            outcomes = conn.scalars(select(attempts.c.outcome).where(attempts.c.task_id == task_id)
                                    .order_by(attempts.c.started_at)).all()
        assert {key: value for key, value in finished['plan'].items() if key != 'reruns'} == frozen
        assert len(finished['plan']['reruns']) == 1
        first_error = 'TASK_DEADLINE' if failure_timing == 'deadline' else 'INVALID_EVIDENCE'
        assert finished['plan']['reruns'][0]['error_code'] == first_error
        first_outcome = 'LEASE_EXPIRED' if failure_timing == 'deadline' else first_error
        assert outcomes == [first_outcome, *(['LEASE_EXPIRED'] if resume_success else []),
                            'succeeded' if recovers else 'INVALID_EVIDENCE']
        assert [(event['event_seq'], event['event_type']) for event in published] == [
            (1, 'main.final'), (2, 'minutes.final')]
        assert published[-1]['task'] == terminal
        if recovers:
            document = terminal['result']['minutes']
            rendered = [block for section in document['sections'] for topic in section['topics']
                        for block in topic['blocks']]
            assert any(transcript['text'] in block.get('text', '') for block in rendered)
            assert all(cite['quote'] in transcript['text'] for block in rendered for cite in block['evidence'])
        else:
            assert terminal['error_code'] == 'INVALID_EVIDENCE'
            assert 'result' not in terminal
        assert not restarted.run_one()


@pytest.mark.parametrize('retry_independent', [False, True])
def test_semantic_rerun_reuses_independently_valid_minutes_topics(minutes_app, retry_independent):
    app = minutes_app
    corrected = [False]
    drafts = []
    routes = []
    question = {**source(1, '备用终端的位置是哪里？'), 'phase': 'main'}
    statement = {**source(2, '已完成资料清点。'), 'phase': 'main'}

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'minutes_route':
            routes.append(True)
            return schema.model_validate({'routes': [
                route_item('r1', main_seqs=[1]),
                route_item('r2', main_seqs=[2]),
            ]})
        if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
            ident = payload['rule']['id'] if payload['rule'] else None
            drafts.append(ident)
            if ident == 'r1' and not corrected[0]:
                raise MinutesError('INVALID_EVIDENCE', 'simulated unrecovered topic failure', retryable=True)
            if ident == 'r2' and retry_independent and payload['operation'] == 'minutes_draft':
                bad = paragraph(statement)
                bad['evidence'][0]['seq'] = 999
                bad['evidence'][0]['quote'] = '完全不存在的伪造锚点'
                return schema.model_validate({'blocks': [bad]})
            return schema.model_validate({'blocks': [paragraph(statement if ident == 'r2' else question)]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        r1 = {**deepcopy(RULE), 'sopStage': '阶段一', 'recognitionPoints': [{'name': '备用终端', 'description': '确认备用终端'}]}
        r2 = {**deepcopy(RULE), 'id': 'r2', 'name': '资料清点', 'sopStage': '阶段二',
              'recognitionPoints': [{'name': '资料清点', 'description': '确认资料清点'}]}
        r_omitted = {**deepcopy(RULE), 'id': 'r_omitted', 'name': '未覆盖规则',
                     'recognitionPoints': [{'name': '未覆盖点', 'description': '未覆盖点'}]}
        assert open_meeting(client, 'independent-topics', [r1, r2, r_omitted]).status_code == 201
        ingest(client, 'independent-topics', [], final=True, segments=[
            {key: value for key, value in item.items() if key != 'phase'} for item in (question, statement)])
        assert worker.run_one()
        task_id = client.post(f'{BASE}/meetings/independent-topics/minutes/generate',
                              json={'supplement_used': False}).json()['task_id']
        assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        independent_calls = drafts.count('r2')
        assert independent_calls == (2 if retry_independent else 1)
        routes_before = len(routes)
        corrected[0] = True
        assert Worker(app.state.service, model).run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded', terminal
        # Retry generation refreshes route cache (so stale routing cannot poison reruns),
        # while already-verified topic r2 (same rule_id/anchors/segments) is reused with 0 extra LLM calls!
        assert len(routes) == routes_before + 1 and drafts.count('r2') == independent_calls
        topics = [topic for section in terminal['result']['minutes']['sections'] for topic in section['topics']]
        assert any(topic['rule_id'] == 'r2' and topic['blocks'][0]['text'] == statement['text'] for topic in topics)


def test_semantic_rerun_reuses_valid_route_windows_and_rechecks_invalid_windows():
    segments = [{**source(index, f'合成发言{index}。'), 'phase': 'main'} for index in range(1, 6)]
    by_seq = {item['seq']: item for item in segments}
    corrected = [False]
    routed = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            seqs = tuple(item['seq'] for item in payload['segments'])
            if not key.endswith('/retry'):
                routed.append(seqs)
            if 4 in seqs and not corrected[0]:
                return {'routes': [route_item('r1', main_seqs=[999])]}
            return {'routes': [route_item('r1', main_seqs=list(seqs))]}
        return {'blocks': [paragraph(by_seq[seq]) for seq in payload['routed_seqs']['main']]}

    runtime = Replay(respond, window_parts=3)
    inputs = data(
        [rule('r1', '合成议题')],
        segments,
        claims={('r1', '确认'): [segments[0]]},
        origins={'r1': 'main'},
    )
    with pytest.raises(MinutesError) as error:
        generate(runtime=runtime, align_final_evidence=True, **inputs)
    assert error.value.code == 'INVALID_EVIDENCE'
    before = len(routed)
    corrected[0] = True
    result = generate(runtime=runtime, align_final_evidence=True, retry_generation=1, **inputs)
    assert result['sections'] and len(routed) > before
    # Same-generation crash recovery reuses verified windows (see window-recovery test),
    # whereas retry_generation=1 intentionally uses a distinct route key so bad routes never poison reruns.
    assert routed.count((1, 2, 3)) == 2


def test_completed_minutes_survive_deadline_rerun_unchanged(minutes_app, monkeypatch):
    app = minutes_app
    store = app.state.service.store
    clock, ticks = [1000.0], [100.0]
    store.clock = lambda: clock[0]
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_queue.monotonic', lambda: ticks[0])
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: ticks[0])
    calls = []

    def model(key, prompt, payload, schema, **limits):
        calls.append(key)
        if payload.get('operation') == 'minutes_route':
            return schema.model_validate({'routes': []})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'completed-deadline').status_code == 201
        receipt = ingest(client, 'completed-deadline', [], final=True,
                         segments=[source(1, '已核对岗位。')]).json()
        assert worker.run_one()
        task_id = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()['next_minutes_task_id']
        save = store.save_artifact
        target = sha256(b'minutes/v12/aligned/document').hexdigest()
        completed = []

        def save_then_expire(claim, key, value):
            saved = save(claim, key, value)
            if claim['id'] == task_id and key == target and not completed:
                completed.append(deepcopy(value))
                clock[0] = claim['started_at'] + claim['plan']['deadline_seconds']
                ticks[0] += claim['plan']['deadline_seconds']
            return saved

        monkeypatch.setattr(store, 'save_artifact', save_then_expire)
        assert worker.run_one()
        assert len(completed) == 1
        assert worker.queue.claim('completed-deadline') is None
        before = len(calls)
        assert Worker(app.state.service, model).run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded', terminal
        assert terminal['result']['minutes'] == completed[0]
        assert len(calls) == before
        with store.engine.connect() as conn:
            finished = store.task(conn, task_id)
            events = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all()
        assert len(finished['plan']['reruns']) == 1
        assert finished['plan']['reruns'][0]['error_code'] == 'TASK_DEADLINE'
        assert len(events) == 1 and events[0]['task'] == terminal


def test_windowed_route_recovery_after_storage_disconnect_reuses_saved_window(minutes_app, monkeypatch):
    app = minutes_app
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    short_sources = {index: {**source(index, f'核对岗位：合成提问{index}在哪里？'), 'phase': 'main'}
                     for index in range(1, 5)}
    transcript = [{key: value for key, value in item.items() if key != 'phase'} |
                  {'text': item['text'] + '合成资料。' * 500} for item in short_sources.values()]
    routed = []

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'minutes_route':
            positions = tuple(item['seq'] for item in payload['segments'])
            routed.append(positions)
            return schema.model_validate({'routes': [route_item('r1', main_seqs=list(positions))]})
        if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
            return schema.model_validate({'blocks': [paragraph(short_sources[seg['seq']]) for seg in payload['segments']]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    worker.settings = worker.settings.model_copy(update={'v07_model_context_tokens': 34_000})
    worker.queue.settings = worker.settings
    r_omitted = {**deepcopy(RULE), 'id': 'r_omitted', 'name': '未覆盖规则',
                 'recognitionPoints': [{'name': '未覆盖点', 'description': '未覆盖点'}]}
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'window-recovery', [RULE, r_omitted]).status_code == 201
        ingest(client, 'window-recovery', [], final=True, segments=transcript)
        assert worker.run_one()
        task_id = client.post(f'{BASE}/meetings/window-recovery/minutes/generate',
                              json={'supplement_used': False}).json()['task_id']
        interrupted = []
        save = store.save_artifact

        def save_then_disconnect(claim, key, value):
            saved = save(claim, key, value)
            if claim['id'] == task_id and isinstance(value, dict) and 'routes' in value and not interrupted:
                interrupted.append(True)
                raise SQLAlchemyError('synthetic storage disconnect')
            return saved

        monkeypatch.setattr(store, 'save_artifact', save_then_disconnect)
        assert worker.run_one()
        assert interrupted
        with store.engine.connect() as conn:
            interrupted_task = store.task(conn, task_id)
        assert interrupted_task['status'] == 'running'
        clock[0] = interrupted_task['lease_until']
        assert worker.run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded', terminal
        # Window 0 was persisted before disconnect and reused after lease recovery!
        assert routed.count((1, 2, 3)) == 1
        assert (2, 3, 4) in routed
