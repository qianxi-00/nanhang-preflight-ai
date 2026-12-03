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
from test_sop_v07_minutes import Replay, candidate, data, paragraph, ref, rule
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
    transcript = source(1, '备用终端的位置是哪里？')
    question = {**transcript, 'phase': 'main'}

    def model(key, prompt, payload, schema, **limits):
        calls.append(deepcopy(payload))
        if 'include_other' in payload:
            item = candidate('r1', 'question', question)
            if not corrected[0]:
                item['evidence'] = [ref(question, '凭空引文')]
            return schema.model_validate({'candidates': [item]})
        if 'coverage_evidence' in payload:
            return schema.model_validate({'blocks': [paragraph(question)]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'semantic-rerun').status_code == 201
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
            target = sha256(b'minutes/v08/aligned-4/checked/2').hexdigest()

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


@pytest.mark.parametrize('repair_independent', [False, True])
def test_semantic_rerun_reuses_independently_valid_minutes_topics(minutes_app, repair_independent):
    app = minutes_app
    corrected = [False]
    drafts = []
    scans = []
    question = {**source(1, '备用终端的位置是哪里？'), 'phase': 'main'}
    statement = {**source(2, '已完成资料清点。'), 'phase': 'main'}

    def model(key, prompt, payload, schema, **limits):
        if 'include_other' in payload:
            scans.append(True)
            item = candidate('r1', 'question', question)
            if not corrected[0]:
                item['evidence'] = [ref(question, '凭空引文')]
            return schema.model_validate({'candidates': [item, candidate('r2', 'statement', statement)]})
        if 'coverage_evidence' in payload:
            ident = payload['rule']['id'] if payload['rule'] else None
            drafts.append(ident)
            if ident == 'r2' and repair_independent and 'problems' not in payload:
                block = paragraph(statement)
                block['evidence'][0]['seq'] = 999
                return schema.model_validate({'blocks': [block]})
            return schema.model_validate({'blocks': [paragraph(statement if ident == 'r2' else question)]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        rules = [RULE, {**deepcopy(RULE), 'id': 'r2', 'name': '资料清点'}]
        assert open_meeting(client, 'independent-topics', rules).status_code == 201
        ingest(client, 'independent-topics', [], final=True, segments=[
            {key: value for key, value in item.items() if key != 'phase'} for item in (question, statement)])
        assert worker.run_one()
        task_id = client.post(f'{BASE}/meetings/independent-topics/minutes/generate',
                              json={'supplement_used': False}).json()['task_id']
        assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        independent_calls = drafts.count('r2')
        assert independent_calls == (2 if repair_independent else 1)
        before = len(scans)
        corrected[0] = True
        assert Worker(app.state.service, model).run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded', terminal
        assert len(scans) > before and drafts.count('r2') == independent_calls
        topics = [topic for section in terminal['result']['minutes']['sections'] for topic in section['topics']]
        assert any(topic['rule_id'] == 'r2' and topic['blocks'][0]['text'] == statement['text'] for topic in topics)


def test_semantic_rerun_reuses_valid_scan_windows_and_rechecks_invalid_windows():
    segments = [{**source(index, f'合成发言{index}。'), 'phase': 'main'} for index in range(1, 6)]
    by_seq = {item['seq']: item for item in segments}
    corrected = [False]
    scanned = []

    def respond(key, payload):
        if 'include_other' in payload:
            if '/scan/' in key:
                scanned.append(tuple(item['seq'] for item in payload['segments']))
            items = [candidate('r1', 'question' if item['seq'] == 4 else 'statement', item)
                     for item in payload['segments']]
            if not corrected[0]:
                for item in items:
                    if item['kind'] == 'question':
                        item['evidence'][0]['quote'] = '凭空引文'
            return {'candidates': items}
        return {'blocks': [paragraph(by_seq[cite['seq']]) for item in payload['candidates']
                           for cite in item['evidence']]}

    runtime = Replay(respond, window_parts=3)
    inputs = data([rule('r1', '合成议题')], segments)
    with pytest.raises(MinutesError) as error:
        generate(runtime=runtime, align_final_evidence=True, **inputs)
    assert error.value.code == 'INVALID_EVIDENCE'
    before = len(scanned)
    corrected[0] = True
    result = generate(runtime=runtime, align_final_evidence=True, retry_generation=1, **inputs)
    assert result['sections'] and len(scanned) > before
    assert scanned.count((1, 2, 3)) == 1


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
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'completed-deadline').status_code == 201
        receipt = ingest(client, 'completed-deadline', [], final=True,
                         segments=[source(1, '已核对岗位。')]).json()
        assert worker.run_one()
        task_id = client.get(f"{BASE}/tasks/{receipt['review_task_id']}").json()['next_minutes_task_id']
        save = store.save_artifact
        target = sha256(b'minutes/v08/aligned-4/document').hexdigest()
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


@pytest.mark.parametrize('resume_scan', [False, True])
def test_reused_scan_repair_does_not_spend_the_new_attempt_budget(minutes_app, resume_scan, monkeypatch):
    app = minutes_app
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    short_sources = {index: {**source(index, f'合成提问{index}在哪里？'), 'phase': 'main'}
                     for index in range(1, 5)}
    transcript = [{key: value for key, value in item.items() if key != 'phase'} |
                  {'text': item['text'] + '合成资料。' * 500} for item in short_sources.values()]
    scans, repairs = [], []

    def model(key, prompt, payload, schema, **limits):
        if 'include_other' in payload:
            positions = tuple(item['seq'] for item in payload['segments'])
            repairing = 'problems' in payload
            (repairs if repairing else scans).append(positions)
            items = []
            for index in (1, 4):
                if index in positions:
                    item = candidate('r1', 'question', short_sources[index])
                    if not repairing:
                        item['evidence'][0]['quote'] = '凭空引文'
                    items.append(item)
            return schema.model_validate({'candidates': items})
        if 'coverage_evidence' in payload:
            return schema.model_validate({'blocks': []})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    worker.settings = worker.settings.model_copy(update={'v07_model_context_tokens': 30_000})
    worker.queue.settings = worker.settings
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'window-budget').status_code == 201
        ingest(client, 'window-budget', [], final=True, segments=transcript)
        assert worker.run_one()
        task_id = client.post(f'{BASE}/meetings/window-budget/minutes/generate',
                              json={'supplement_used': False}).json()['task_id']
        interrupted = []
        if resume_scan:
            save = store.save_artifact
            target = sha256(b'minutes/v08/aligned-4/scan/0/0/0').hexdigest()

            def save_then_disconnect(claim, key, value):
                saved = save(claim, key, value)
                if claim['id'] == task_id and key == target and not interrupted:
                    interrupted.append(True)
                    raise SQLAlchemyError('synthetic storage disconnect')
                return saved

            monkeypatch.setattr(store, 'save_artifact', save_then_disconnect)
        assert worker.run_one()
        if resume_scan:
            assert interrupted
            with store.engine.connect() as conn:
                interrupted_task = store.task(conn, task_id)
            assert interrupted_task['status'] == 'running'
            clock[0] = interrupted_task['lease_until']
            assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{task_id}').json()['status'] == 'queued'
        assert {(1, 2, 3), (2, 3, 4)}.issubset(set(scans)) and repairs == [(1,)]
        before_retry = len(scans)
        assert worker.run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded', terminal
        assert scans[before_retry:] == [(2, 3, 4)]
        assert repairs == [(1,), (4,)]
        with app.state.service.store.engine.connect() as conn:
            events = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all()
            outcomes = conn.scalars(select(attempts.c.outcome).where(attempts.c.task_id == task_id)
                                    .order_by(attempts.c.started_at)).all()
        assert len(events) == 1 and events[0]['task'] == terminal
        assert outcomes == [*(['LEASE_EXPIRED'] if resume_scan else []), 'INVALID_EVIDENCE', 'succeeded']
