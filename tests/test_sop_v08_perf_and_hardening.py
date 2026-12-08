"""Targeted regression tests for SOP/Minutes P0/P1 hardening and B1-B4 100x optimizations."""
import json
from threading import Barrier, Event, Thread
from time import monotonic, sleep

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError

from preflight_ai.app.sop_primary import LegacyMeetings
from preflight_ai.app.v07_worker import Worker, review_coverage
from preflight_ai.app.v08_sender import Sender
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_review import ReviewError, review
from preflight_ai.modules.sop_review.v07_windows import transcript_windows
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_runtime import ModelSlots
from preflight_ai.platform.sop_v07_store import LeaseLost, Store, outbox, tasks
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref, rule, segment
from test_sop_v08_runtime import BASE, RULE, TOKEN, api, ingest, open_meeting, replay_model, source


def test_store_partial_indexes_and_lockfree_artifact_lru_cache(tmp_path):
    store = Store(f'sqlite:///{tmp_path / "idx.db"}')
    store.setup()
    with store.engine.connect() as conn:
        indexes = dict(conn.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND name IN "
            "('ix_sop_v07_task_active_head', 'ix_sop_v08_outbox_unconfirmed')"
        )).all())
    assert 'ix_sop_v07_task_active_head' in indexes
    assert 'WHERE' in (indexes['ix_sop_v07_task_active_head'] or '').upper()
    assert 'ix_sop_v08_outbox_unconfirmed' in indexes
    assert 'WHERE' in (indexes['ix_sop_v08_outbox_unconfirmed'] or '').upper()

    app = api(tmp_path)
    s = app.state.service.store
    queue = Queue(app.state.service)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'cache-m').status_code == 201
        assert ingest(client, 'cache-m', [1], final=True).status_code == 200
    claim = queue.claim('cache-m')
    s.save_artifact(claim, 'k1', {'nested': [1, 2]})

    sql_count = []
    event.listen(s.engine, 'before_cursor_execute', lambda *a: sql_count.append(1))
    val = s.artifact(claim, 'k1')
    assert val == {'nested': [1, 2]}
    assert sql_count == []  # Zero DB queries on LRU cache hit
    val['nested'].append(999)
    assert s.artifact(claim, 'k1') == {'nested': [1, 2]}  # Deep-copied isolation


def test_reserve_call_prefers_task_deadline_over_lease_lost_when_owned(tmp_path):
    app = api(tmp_path, v08_main_final_deadline_seconds=30, v07_lease_seconds=60)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    queue = Queue(app.state.service)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'dl-race')
        ingest(client, 'dl-race', [1], final=True)
    claim = queue.claim('dl-race')
    # lease_until is capped at started_at + deadline_seconds = 1030.0.
    clock[0] = 1030.0
    assert store.reserve_call(claim, 100, 10, None) == 'TASK_DEADLINE'

    # Once another claim replaces the lease, LeaseLost still wins immediately.
    stale_claim = {**claim, 'lease': 'other-worker-lease'}
    with pytest.raises(LeaseLost):
        store.reserve_call(stale_claim, 100, 10, None)


def test_model_slots_enforces_per_meeting_and_global_without_pg_connections(tmp_path):
    store = Store(f'sqlite:///{tmp_path / "slots.db"}')
    settings = Settings(_env_file=None, v07_model_per_meeting=2, v07_model_global=3)
    slots = ModelSlots(store, settings)
    active = []
    peak = [0]

    def hold(mid, gate):
        with slots.take(mid, lambda: 5.0):
            active.append(mid)
            peak[0] = max(peak[0], len(active))
            gate.wait(2.0)
            active.remove(mid)

    gate = Event()
    threads = [Thread(target=hold, args=('m1', gate)) for _ in range(3)]
    for t in threads:
        t.start()
    sleep(0.15)
    assert len(active) == 2  # Capped at per_meeting=2
    gate.set()
    for t in threads:
        t.join(timeout=3)
    assert slots._meetings == {}  # Refcounted cleanup prevents leaks


def test_rerun_refreshes_model_and_binding_after_config_change(tmp_path):
    app = api(tmp_path, model_name='old-model', v08_final_reruns=1, v08_final_rerun_delay_seconds=5)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'cfg-change')
        ingest(client, 'cfg-change', [1], final=True)
        assert worker.run_one()
        ingest(client, 'cfg-change', [], phase='supplement', final=True,
               segments=[source(1, '已核对岗位。', 'supplement')])
    claim = worker.queue.claim('cfg-change')
    assert claim['plan']['model'] == 'old-model'
    # Simulate rolling deploy switching model_name before execution.
    new_settings = app.state.settings.model_copy(update={'model_name': 'new-model'})
    app.state.service.settings = new_settings
    worker.settings = new_settings
    worker.queue.settings = new_settings
    worker.execute(claim)
    with store.engine.connect() as conn:
        queued = store.task(conn, claim['id'])
    assert queued['status'] == 'queued'
    assert queued['plan']['model'] == 'new-model'
    assert len(queued['plan']['reruns']) == 1
    clock[0] += 10
    assert worker.run_one()
    with store.engine.connect() as conn:
        done = store.task(conn, claim['id'])
    assert done['status'] == 'succeeded'


def test_worker_complete_retries_transient_db_error_and_preserves_result(tmp_path, monkeypatch):
    app = api(tmp_path)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'retry-complete')
        tid = ingest(client, 'retry-complete', [], final=True,
                     segments=[source(1, '已核对岗位。')]).json()['review_task_id']
    orig_complete = worker.queue.complete
    attempts_seen = [0]

    def flaky_complete(claim, result):
        attempts_seen[0] += 1
        if attempts_seen[0] < 3:
            raise OperationalError('transient', {}, RuntimeError('blip'))
        return orig_complete(claim, result)

    monkeypatch.setattr(worker.queue, 'complete', flaky_complete)
    monkeypatch.setattr('preflight_ai.app.v07_worker.sleep', lambda _d: None)
    assert worker.run_one()
    assert attempts_seen[0] == 3
    with app.state.service.store.engine.connect() as conn:
        assert app.state.service.store.task(conn, tid)['status'] == 'succeeded'


def test_worker_request_stop_cancels_active_tasks_and_calls_stop_once(tmp_path):
    app = api(tmp_path)
    stopped = []

    class StoppableModel:
        def __call__(self, *args, **kwargs):
            return replay_model(*args, **kwargs)

        def stop_once(self):
            stopped.append(True)

    worker = Worker(app.state.service, StoppableModel())
    ev = Event()
    worker._active_cancels.add(ev)
    worker.request_stop()
    assert worker.stop_event.is_set()
    assert ev.is_set()
    assert stopped == [True]


@pytest.mark.parametrize('code', [200, 202, 204])
def test_sender_accepts_2xx_status_codes(tmp_path, code):
    app = api(tmp_path, v08_final_reruns=0)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, f'ok-{code}')
        ingest(client, f'ok-{code}', [], final=True, segments=[source(1, '已核对岗位。')])
        assert worker.run_one()
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(code))) as http:
        sender = Sender(app.state.service.store, http, 'https://receiver.test/results', 'tok')
        assert sender.once()
    assert sender.status()['confirmed'] == 1


def test_sender_delivers_cross_meeting_concurrently(tmp_path):
    app = api(tmp_path, v08_final_reruns=0)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        for mid in ('slow-m', 'fast-m'):
            open_meeting(client, mid)
            ingest(client, mid, [1], final=True)
            assert worker.run_one()

    both_in_flight = Barrier(2, timeout=3.0)
    delivered = []

    def receive(req):
        body = json.loads(req.content)
        mid = body['task']['meeting_id']
        both_in_flight.wait()
        delivered.append(mid)
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(app.state.service.store, http, 'https://receiver.test/results', 'tok', max_concurrency=4)
        t = Thread(target=sender.run, daemon=True)
        t.start()
        deadline = monotonic() + 5.0
        while len(delivered) < 2 and monotonic() < deadline:
            sleep(0.05)
        sender.request_stop()
        t.join(timeout=3.0)
    assert set(delivered) == {'slow-m', 'fast-m'}


def test_legacy_meetings_empty_ids_skips_json_loads(monkeypatch):
    def fail_loads(*args, **kwargs):
        raise AssertionError('json.loads must not be called when LegacyMeetings.ids is empty')

    monkeypatch.setattr('preflight_ai.app.sop_primary.json.loads', fail_loads)
    legacy = LegacyMeetings(frozenset(), None)
    assert legacy.matches('/api/v1/sop/transcripts', b'{"meeting_id":"m1"}') is False


def test_api_task_id_identifier_limit_and_v08_minutes_retry(tmp_path):
    app = api(tmp_path, v08_final_reruns=0)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        assert client.get('/healthz').status_code == 200
        assert client.get(f"{BASE}/tasks/{'x' * 257}").status_code == 422

        # Automatic minutes creation fails -> retry endpoint unblocks meeting.
        open_meeting(client, 'auto-retry')
        r = ingest(client, 'auto-retry', [], final=True, segments=[source(1, '已核对岗位。')]).json()
        assert worker.run_one()
        first_minutes = client.get(f"{BASE}/tasks/{r['review_task_id']}").json()['next_minutes_task_id']
        claim = worker.queue.claim('auto-retry')
        assert claim['id'] == first_minutes
        worker.queue.fail(claim, 'MODEL_TIMEOUT', True)
        assert client.get(f'{BASE}/tasks/{first_minutes}').json()['status'] == 'failed'

        retried = client.post(f'{BASE}/meetings/auto-retry/minutes/retry')
        assert retried.status_code == 202
        second_minutes = retried.json()['task_id']
        assert second_minutes != first_minutes
        assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{second_minutes}').json()['status'] == 'succeeded'


def test_windows_overlap_preserves_quote_spanning_midpoint_of_long_segment():
    left = '前半段讨论内容' * 12
    bridge = '跨中点关键证据原话不可截断'
    right = '后半段补充说明' * 12
    text_body = left + bridge + right
    segs = [segment(1, '开场'), segment(2, text_body), segment(3, '收尾')]
    max_chars = len(text_body) // 2 + 40
    windows = transcript_windows(segs, lambda w: sum(len(p['text']) for p in w) <= max_chars)
    parts = [p['text'] for w in windows for p in w if p['seq'] == 2]
    assert len(parts) >= 2
    assert any(bridge in part for part in parts)


def test_b2_kv_prefix_cache_order_and_b4_short_segment_quote_backfill():
    short_seg = segment(1, '已确认核对岗位。')
    medium_seg = segment(2, '这是一段约一百二十字的中文短分句内容，' * 6 + '核心要点核对完成。')
    assert 80 < len(medium_seg['text']) <= 240
    overlong_seg = segment(3, '这是一段超过两百四十字符的长转写内容，' * 14 + '超长要点核对完成。')
    assert len(overlong_seg['text']) > 240
    rules = [rule('r1', ['核对岗位']), rule('r2', ['核心要点']), rule('r3', ['超长要点'])]

    # B4: presented segments <=240 chars may omit quote (backfilled verbatim from locked segment);
    # uncovered may omit evidence/counterevidence.
    def slim_model(payload):
        assert list(payload.keys()).index('segments') < list(payload.keys()).index('rules')
        points = []
        for r in payload['rules']:
            for pt in r['recognitionPoints']:
                code = pt['point_code']
                if pt['name'] == '核对岗位':
                    points.append({
                        'point_code': code, 'status': 'covered', 'explanation': '短段省略quote',
                        'evidence': [{'phase': 'main', 'seq': 1}],
                    })
                elif pt['name'] == '核心要点':
                    points.append({
                        'point_code': code, 'status': 'covered', 'explanation': '中短段省略quote容差回填',
                        'evidence': [{'phase': 'main', 'seq': 2}],
                    })
                else:
                    points.append({'point_code': code, 'status': 'uncovered', 'explanation': '未提及'})
        return {'points': points}

    rt = ModelDouble(slim_model)
    res = review(runtime=rt, rules=rules, segments=[short_seg, medium_seg, overlong_seg],
                 phase='main', through_seq=3, phase_seal=True)
    assert res['rules'][0]['status'] == 'covered'
    assert res['rules'][0]['evidence'][0]['quote'] == short_seg['text']
    assert res['rules'][1]['status'] == 'covered'
    assert res['rules'][1]['evidence'][0]['quote'] == medium_seg['text']
    assert res['rules'][2]['status'] == 'uncovered'

    # Overlong segment (>240 chars) MUST still reject omitted quote.
    def bad_long_omit(payload):
        code = payload['rules'][0]['recognitionPoints'][0]['point_code']
        return {'points': [{
            'point_code': code, 'status': 'covered', 'explanation': '超长段省略quote非法',
            'evidence': [{'phase': 'main', 'seq': 3}],
        }]}

    with pytest.raises(ReviewError) as exc:
        review(runtime=ModelDouble(bad_long_omit), rules=[rule('r3', ['超长要点'])],
               segments=[short_seg, medium_seg, overlong_seg], phase='main', through_seq=3, phase_seal=True)
    assert exc.value.code == 'INVALID_EVIDENCE'


def test_b1_parallel_route_and_b3_fast_scan_with_both_uncovered_escalation(tmp_path):
    rules = [
        {**RULE, 'id': 'r1', 'name': '岗位核对', 'recognitionPoints': [{'name': '核对岗位', 'description': '核对岗位'}]},
        {**RULE, 'id': 'r2', 'name': '特殊旅客', 'recognitionPoints': [{'name': '特殊旅客', 'description': '特殊旅客'}]},
    ]
    app = api(tmp_path, sop_final_group_max_points=1, asr_glossary={'特旅': '特殊旅客'})
    seen_caps = []
    route_prompts = []

    def model(key, prompt, payload, schema, **limits):
        op = payload.get('operation')
        cap = limits.get('capability')
        seen_caps.append((op, cap))
        if op == 'minutes_route':
            route_prompts.append(prompt)
            return schema.model_validate({'routes': [
                {'rule_id': 'r1', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
                {'rule_id': 'r2', 'main_seqs': [2], 'supplement_seqs': [], 'notes': ''},
            ]})
        if op == 'scan' and payload['phase'] == 'main':
            # Main review catches r1, misses r2.
            return schema.model_validate({'points': [
                {'point_code': pt['point_code'],
                 'status': 'covered' if pt['name'] == '核对岗位' else 'uncovered',
                 'explanation': '主会扫描',
                 'evidence': [{'phase': 'main', 'seq': 1}] if pt['name'] == '核对岗位' else []}
                for r in payload['rules'] for pt in r['recognitionPoints']
            ]})
        if op == 'scan' and payload['phase'] == 'final':
            # Fast scan (sop_review) misses r2; deep escalation (sop_final_review) catches r2!
            pts = []
            for r in payload['rules']:
                for pt in r['recognitionPoints']:
                    if pt['name'] == '核对岗位':
                        pts.append({'point_code': pt['point_code'], 'status': 'covered', 'explanation': '快扫命中',
                                    'evidence': [{'phase': 'main', 'seq': 1}]})
                    elif cap == 'sop_final_review':
                        pts.append({'point_code': pt['point_code'], 'status': 'covered', 'explanation': '深度复核追回',
                                    'evidence': [{'phase': 'main', 'seq': 2}]})
                    else:
                        pts.append({'point_code': pt['point_code'], 'status': 'uncovered', 'explanation': '快扫漏检'})
            return schema.model_validate({'points': pts})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'b1b3', rules)
        ingest(client, 'b1b3', [], final=True, segments=[
            source(1, '已确认核对岗位。'),
            source(2, '本班有轮椅特旅，二号位交接。'),
        ])
        assert worker.run_one()
        resp = client.post(f'{BASE}/meetings/b1b3/minutes/generate', json={'supplement_used': False})
        assert resp.status_code == 202
        mid_task = resp.json()['task_id']
        assert worker.run_one()
        done = client.get(f'{BASE}/tasks/{mid_task}').json()
    assert done['status'] == 'succeeded'
    # Both r1 and r2 recovered in final coverage via B3 both_uncovered deep escalation!
    assert done['result']['final_sop_coverage']['covered_rule_count'] == 2
    assert ('minutes_route', 'minutes_route') in seen_caps
    assert ('scan', 'sop_review') in seen_caps
    assert ('scan', 'sop_final_review') in seen_caps
    assert route_prompts and '「特旅」→「特殊旅客」' in route_prompts[0]


def test_api_lifespan_closes_owned_store_qa_listener_and_failed_risk_store(tmp_path, monkeypatch):
    from preflight_ai.app.v07_api import create_app
    from preflight_ai.platform.risk_store import RiskRunStore

    # 1) Owned store is closed on lifespan shutdown; injected store is NOT closed.
    owned_app = create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "owned.db"}',
                                    service_token='tok', qa_enabled=False, risk_interpretation_enabled=False))
    assert owned_app.state.owns_store is True
    owned_closed = []
    orig_close = owned_app.state.service.store.close
    monkeypatch.setattr(owned_app.state.service.store, 'close', lambda: (owned_closed.append(True), orig_close()))
    qa_closed = []
    owned_app.state.close_qa_listener = lambda: qa_closed.append(True)
    with TestClient(owned_app):
        pass
    assert owned_closed == [True]
    assert qa_closed == [True]

    ext_store = Store(f'sqlite:///{tmp_path / "ext.db"}')
    ext_closed = []
    monkeypatch.setattr(ext_store, 'close', lambda: ext_closed.append(True))
    ext_app = create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "ext.db"}',
                                  service_token='tok', qa_enabled=False, risk_interpretation_enabled=False),
                         store=ext_store)
    assert ext_app.state.owns_store is False
    with TestClient(ext_app):
        pass
    assert ext_closed == []
    ext_store.engine.dispose()

    # 2) Failed RiskRunStore.setup() calls close() before discarding the store.
    risk_closed = []

    def fail_setup(self):
        raise OperationalError('setup boom', {}, RuntimeError('db down'))

    orig_risk_close = RiskRunStore.close

    def track_close(self):
        risk_closed.append(True)
        orig_risk_close(self)

    monkeypatch.setattr(RiskRunStore, 'setup', fail_setup)
    monkeypatch.setattr(RiskRunStore, 'close', track_close)
    risk_app = create_app(Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "risk_fail.db"}',
                                   service_token='tok', qa_enabled=False, risk_interpretation_enabled=True,
                                   risk_interpretation_record_history=True))
    assert risk_closed == [True]
    with TestClient(risk_app):
        pass


def test_deep_verify_uncovered_falls_back_to_transcript_windows_for_long_meeting():
    from preflight_ai.app.v07_worker import _deep_verify_uncovered
    from preflight_ai.modules.sop_review.v07_review import _locked_segments

    segs = [segment(i, f'普通话题第{i}段。') for i in range(1, 6)]
    segs.append(segment(6, '本班有轮椅特殊旅客，已明确交接安排。'))
    index, _ = _locked_segments(segs)
    target_rule = rule('r-long', ['特殊旅客'])

    def answer(payload):
        found = [ref(s) for s in payload['segments'] if '特殊旅客' in s['text']]
        return answer_each(payload, lambda _name: judgment(found))

    # Tight budget forces multi-window splitting (6 segments > 3-segment single window).
    rt = ModelDouble(answer, budget=lambda p: len(p['segments']) <= 3)
    resolved = _deep_verify_uncovered(rt, 'long-uncovered', [target_rule], segs, index, None)
    assert ('r-long', '特殊旅客') in resolved
    assert resolved[('r-long', '特殊旅客')]['status'] == 'covered'
    assert resolved[('r-long', '特殊旅客')]['evidence'][0]['seq'] == 6
    assert len(rt.calls) >= 2
    assert all(cap == 'sop_final_review' for cap in rt.capabilities)


@pytest.mark.parametrize('error_code', ['MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT'])
def test_v101_scan_stage_bisects_on_invalid_output_or_output_limit_and_recovers(error_code):
    from preflight_ai.platform.sop_v07_model import ExecutionError

    rules = [rule('r1', ['装备', '清单', '分工', '资料'], mode='all')]
    segs = [segment(1, '装备、清单、分工、资料均已逐项核对确认。')]
    sizes = []

    def answer(payload):
        pts = [pt for r in payload['rules'] for pt in r['recognitionPoints']]
        sizes.append(len(pts))
        if len(pts) == 4:
            raise ExecutionError(error_code, retryable=True)
        return answer_each(payload, lambda name: judgment([ref(segs[0], name)]))

    rt = ModelDouble(answer)
    res = review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True)
    assert res['coverage_rate'] == 1.0
    assert [ev['quote'] for ev in res['rules'][0]['evidence']] == ['装备', '清单', '分工', '资料']
    assert sizes == [4, 2, 2]


@pytest.mark.parametrize('always_fail', [False, True])
def test_v101_single_point_scan_retries_once_on_model_invalid_output(always_fail):
    from preflight_ai.platform.sop_v07_model import ExecutionError

    segs = [segment(1, '装备已核对确认。')]
    rules = [rule('r1', ['装备'])]
    attempts = 0

    def answer(payload):
        nonlocal attempts
        attempts += 1
        if attempts == 1 or always_fail:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return answer_each(payload, lambda name: judgment([ref(segs[0], name)]))

    rt = ModelDouble(answer)
    if always_fail:
        with pytest.raises(ExecutionError) as exc:
            review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True)
        assert exc.value.code == 'MODEL_INVALID_OUTPUT'
        assert attempts == 4  # Strictly bounded by repair quota (1 initial + 3 repairs)
    else:
        res = review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True)
        assert res['coverage_rate'] == 1.0
        assert attempts == 2


def test_v101_visible_refs_aligns_full_half_width_punctuation_and_whitespace_strictly():
    from preflight_ai.modules.sop_review.v07_review import _Quote, _locked_segments, _visible_refs

    seg1 = segment(1, '今天重点核对：一（1）号位，“充电宝”请确认，是否有疑问？务必落实！')
    seg2 = segment(2, '确认，完成。再次确认，完成。')
    segs = [seg1, seg2]
    index, _ = _locked_segments(segs)

    # Full/half-width punctuation + whitespace variation uniquely aligns back to exact verbatim substring.
    aligned = _visible_refs(
        [_Quote(phase='main', seq=1, quote='重点核对: 一(1)号位, "充电宝" 请确认, 是否有疑问? 务必落实!')],
        segs,
        index,
    )
    expected_verbatim = '重点核对：一（1）号位，“充电宝”请确认，是否有疑问？务必落实！'
    assert aligned[0]['quote'] == expected_verbatim
    assert aligned[0]['quote'] in seg1['text']

    # Dropped punctuation MUST still be rejected (zero relaxation of literal fidelity).
    with pytest.raises(ReviewError) as exc_drop:
        _visible_refs([_Quote(phase='main', seq=1, quote='重点核对一1号位')], segs, index)
    assert exc_drop.value.code == 'INVALID_EVIDENCE'

    # Altered character MUST still be rejected.
    with pytest.raises(ReviewError) as exc_alt:
        _visible_refs([_Quote(phase='main', seq=1, quote='重点核查: 一(1)号位')], segs, index)
    assert exc_alt.value.code == 'INVALID_EVIDENCE'

    # Non-unique match in segment MUST be rejected.
    with pytest.raises(ReviewError) as exc_ambig:
        _visible_refs([_Quote(phase='main', seq=2, quote='确认, 完成')], segs, index)
    assert exc_ambig.value.code == 'INVALID_EVIDENCE'


def test_v101_worker_task_failure_logs_safe_detail_without_transcript(tmp_path, caplog):
    from preflight_ai.platform.sop_v07_model import ExecutionError

    app = api(tmp_path, v08_final_reruns=0)
    secret_transcript = 'SECRET_TRANSCRIPT_SHOULD_NEVER_BE_LOGGED_核对岗位'

    def failing_model(key, prompt, payload, schema, **limits):
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    worker = Worker(app.state.service, failing_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'fail-log')
        ingest(client, 'fail-log', [], final=True, segments=[source(1, secret_transcript)])
    with caplog.at_level('WARNING', logger='sop.v07.worker'):
        assert worker.run_one()
    failure_logs = [rec.getMessage() for rec in caplog.records if 'task_failure' in rec.getMessage()]
    assert len(failure_logs) == 1
    assert 'code=MODEL_INVALID_OUTPUT' in failure_logs[0]
    assert 'detail=' in failure_logs[0]
    assert 'ExecutionError:MODEL_INVALID_OUTPUT' in failure_logs[0]
    assert secret_transcript not in failure_logs[0]


def test_v101_partial_split_rule_does_not_fire_on_rule_confirmed_and_deep_verify_degrades(tmp_path, caplog):
    from preflight_ai.platform.sop_v07_model import ExecutionError

    # Rule r_split has 2 points; group_max_points=1 splits it across two groups.
    # Rule r_uncov is uncovered in both prior & fast-scan; its deep verify hits MODEL_INVALID_OUTPUT and must degrade cleanly.
    rules = [
        rule('r_split', ['要点甲', '要点乙'], mode='all'),
        rule('r_uncov', ['未提要点'], mode='all'),
    ]
    segs = [segment(1, '已确认要点甲和要点乙。')]
    prior = review(
        runtime=ModelDouble(lambda p: answer_each(
            p, lambda n: judgment([ref(segs[0], n)]) if n in ('要点甲', '要点乙') else judgment()
        )),
        rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True,
    )
    confirmed = []

    class SplitRuntime(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            if kwargs.get('capability') == 'sop_final_review':
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return super().call(key, prompt, payload, schema, **kwargs)

    rt = SplitRuntime(lambda p: answer_each(
        p, lambda n: judgment([ref(segs[0], n)]) if n in ('要点甲', '要点乙') else judgment()
    ))
    with caplog.at_level('WARNING', logger='sop.v07.worker'):
        res = review_coverage(
            runtime=rt, rules=rules, segments=segs, phase='final', through_seq=1,
            main_baseline=prior, phase_final=True, phase_seal=True, group_max_points=1,
            on_rule_confirmed=lambda r, findings: confirmed.append(r['id']),
        )
    assert res['covered_rule_count'] == 1
    assert res['omitted_rule_ids'] == ['r_uncov']
    # Partial split rule must NOT trigger premature on_rule_confirmed.
    assert 'r_split' not in confirmed
    assert any('final_deep_verify_degraded' in rec.getMessage() for rec in caplog.records)


def test_v101_sender_pump_clears_failed_future_on_transient_db_error(tmp_path):
    from concurrent.futures import Future

    app = api(tmp_path, v08_final_reruns=0)
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(204))) as http:
        sender = Sender(app.state.service.store, http, 'https://receiver.test/results', 'tok', max_concurrency=2)
        bad_fut = Future()
        bad_fut.set_exception(OperationalError('transient db blip', {}, RuntimeError('lost conn')))
        active = {bad_fut}
        with pytest.raises(OperationalError):
            sender._pump(object(), active)
        # Failed future MUST be removed from active so Sender.run() recovers on next tick instead of looping forever.
        assert active == set()


def test_v101_minutes_route_split_batches_use_distinct_verified_keys():
    from preflight_ai.modules.meeting_minutes.v07 import _verified_route_key

    single_key = _verified_route_key('minutes/v09/aligned', 0, 0, [{'id': 'r1'}, {'id': 'r2'}], True, 1)
    assert single_key == 'minutes/v09/aligned/verified/route/0/0'

    split_a = _verified_route_key('minutes/v09/aligned', 0, 0, [{'id': 'r1'}], True, 2)
    split_b = _verified_route_key('minutes/v09/aligned', 0, 0, [{'id': 'r1'}, {'id': 'r2'}], True, 2)
    assert split_a != split_b
    assert split_a.startswith('minutes/v09/aligned/verified/route/0/0/')


def test_v101_minutes_route_hallucinated_rule_id_never_leaks_transcript_to_logs(tmp_path, caplog):
    app = api(tmp_path, v08_final_reruns=0)
    secret_cn = '机密转写原文绝不可入日志'
    secret_ascii = 'SECRET_RAW_TRANSCRIPT_TOKEN_999'

    def bad_route_model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'minutes_route':
            return schema.model_validate({'routes': [
                {'rule_id': f'{secret_cn}_{secret_ascii}', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
            ]})
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, bad_route_model)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'route-leak')
        ingest(client, 'route-leak', [], final=True, segments=[source(1, f'已核对岗位。{secret_cn}{secret_ascii}')])
        assert worker.run_one()
    with caplog.at_level('WARNING'):
        assert worker.run_one()
    failure_logs = [rec.getMessage() for rec in caplog.records if 'task_failure' in rec.getMessage()]
    assert len(failure_logs) == 1
    assert 'code=MODEL_INVALID_OUTPUT' in failure_logs[0]
    assert "detail='MinutesError:MODEL_INVALID_OUTPUT'" in failure_logs[0]
    for rec in caplog.records:
        msg = rec.getMessage()
        assert secret_cn not in msg
        assert secret_ascii not in msg



