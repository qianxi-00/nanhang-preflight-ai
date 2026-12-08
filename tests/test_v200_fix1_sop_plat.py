"""Targeted regression tests for v2.0.0 Round-1 A-line audit fixes (P0-1..3, P1-1..9, P2-1..6)."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import httpx
from pydantic import BaseModel
import pytest
from sqlalchemy.dialects import mysql

from preflight_ai.app import allinone
from preflight_ai.app.v07_worker import (
    Worker,
    _ScopedCancelEvent,
    _same_non_thinking_final_route,
    review_coverage,
)
from preflight_ai.app.v08_sender import Sender
from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest, RiskModelOutput
from preflight_ai.modules.meeting_minutes._v07_content import (
    Block,
    MinutesError,
    Presented,
    SourceRef,
    public_block,
)
from preflight_ai.modules.meeting_minutes.v07 import (
    _BATCH_MAX_TOPICS,
    _arbitrate_required_anchors,
    _build_batch_payload,
    _draft_topic,
    generate,
)
from preflight_ai.modules.risk_interpretation.budget import assemble_budgeted_context, truncate_knowledge
from preflight_ai.modules.risk_interpretation.validator import validate_risk_output
from preflight_ai.modules.sop_review.v07_review import _scan_plan
from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final
from preflight_ai.platform import db_compat
from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import (
    HiAgentStructuredModel,
    _parse_json_dict_with_reason,
    _strip_fence,
)
from preflight_ai.platform.risk_store import RiskRunStore
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, StructuredModel, TransportError
from preflight_ai.platform.sop_v07_store import Store, _drop_stale_mysql_index
from preflight_ai.platform.wakeup import TOPIC_ENV_VARS, AdaptivePoll, allocate_wakeup_env
from test_risk_interpretation_module import _sample_request_dict as risk_request_dict
from test_sop_v07_minutes import (
    Replay,
    case_block,
    data,
    paragraph,
    ref,
    route_item,
    rule,
    source,
    topic,
    turn,
)
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref as sop_ref, rule as sop_rule, segment as sop_segment
from test_sop_v08_final_evidence import recheck_reply, wire


REPO_ROOT = Path(__file__).resolve().parents[1]


# ── P0-1: Idempotent Store.close() & RiskRunStore.close() ────────────────────


def test_p0_1_store_and_risk_store_close_idempotent_refcount():
    dsn = 'mysql://u:p@127.0.0.1:3306/v200_p0_1_idempotent_close'
    s_api = Store(dsn, role='api')
    r_api = RiskRunStore(s_api.engine, role='api')
    shared_engine = s_api.engine
    assert shared_engine is r_api.engine

    try:
        # Closing Store twice must decrement refcount ONLY once (2 -> 1), keeping r_api alive!
        s_api.close()
        s_api.close()
        key = db_compat._ENGINE_TO_KEY.get(id(shared_engine))
        assert key is not None
        assert db_compat._SHARED_ENGINES[key].refcount == 1

        # Closing RiskRunStore twice decrements 1 -> 0 once and is a no-op on the second call.
        r_api.close()
        assert id(shared_engine) not in db_compat._ENGINE_TO_KEY
        r_api.close()

        # Re-opening on the same DSN works cleanly and is unaffected by prior double-close.
        s_next = Store(dsn, role='api')
        try:
            assert id(s_next.engine) in db_compat._ENGINE_TO_KEY
        finally:
            s_next.close()
    finally:
        s_api.close()
        r_api.close()


# ── P0-2: risk_interpretation/budget.py title-only & oversized top block ─────


def test_p0_2_risk_budget_title_only_fallback_and_oversized_top_clause():
    # Path A: opening short 《...》 title (title_bonus=0.5) + unmatched body paragraphs -> must NOT drop body!
    title = '《客舱乘务员手册》'
    body1 = '第一章通用巡舱要求：客舱服务阶段应按标准流程保持客舱通道畅通并关注旅客需求。' * 4
    body2 = '第二章餐饮服务流程：发餐期间提醒旅客收起脚踏并注意热饮防烫伤。' * 4
    text_a = f'{title}\n\n{body1}\n\n{body2}'
    truncated_a, flag_a = truncate_knowledge(text_a, 420, keywords=['完全不存在的雷达词汇XYZ'])
    assert flag_a is True
    assert len(truncated_a.encode('utf-8')) <= 420
    assert len(truncated_a.encode('utf-8')) >= 200
    assert '第一章通用巡舱要求' in truncated_a

    # Path B: top-scoring block alone exceeds max_bytes, while short title + footnote fit -> must keep top block!
    top_clause = (
        '【核心条款 4.2.1】高高原航线氧气面罩与便携式氧气瓶检查程序：'
        + '乘务员须逐一核查压力表指针位于绿色安全区并确认面罩连接管路无老化破损。' * 12
    )
    footnote = '注：详见附录表。'
    text_b = f'{title}\n\n{top_clause}\n\n{footnote}'
    assert len(top_clause.encode('utf-8')) > 360
    truncated_b, flag_b = truncate_knowledge(text_b, 360, keywords=['高高原', '氧气面罩', '便携式氧气瓶', '4.2.1'])
    assert flag_b is True
    assert len(truncated_b.encode('utf-8')) <= 360
    assert '4.2.1' in truncated_b and '氧气面罩' in truncated_b
    assert title in truncated_b


# ── P0-3: AdaptivePoll.wait(exact=True) & Sender/Worker backoff bypass ───────


def test_p0_3_adaptive_poll_exact_and_sender_worker_backoff():
    poll = AdaptivePoll(initial=0.02, max_interval=0.04, factor=1.5, active_interval=0.01)
    poll.mark_busy()
    # exact=True must NOT clamp to active_interval (0.01) or max_interval (0.04)
    t0 = monotonic()
    assert poll.wait(0.14, exact=True) is False
    assert monotonic() - t0 >= 0.11

    # exact=True still wakes immediately on wake()
    def _wake_soon():
        sleep(0.02)
        poll.wake()

    th = Thread(target=_wake_soon, daemon=True)
    th.start()
    t1 = monotonic()
    assert poll.wait(2.0, exact=True) is True
    assert monotonic() - t1 < 0.4
    th.join(timeout=1.0)

    # Sender._sleep(delay, backoff=True) uses stop_event.wait(delay) directly, never AdaptivePoll truncation.
    recorded_waits: list[float] = []

    class RecordingEvent(Event):
        def wait(self, timeout=None):
            recorded_waits.append(timeout)
            return True

    stop_ev = RecordingEvent()
    sender = Sender(None, None, 'https://receiver.test/cb', 'tok', stop_event=stop_ev)
    try:
        sender._poll.mark_busy()
        sender._sleep(16.0, backoff=True)
        assert recorded_waits == [16.0]
    finally:
        sender.close()

    # Worker._wait(delay, backoff=True) likewise bypasses AdaptivePoll truncation.
    worker_waits: list[float] = []

    class WorkerEvent(Event):
        def wait(self, timeout=None):
            worker_waits.append(timeout)
            return True

    class FakeService:
        store = None
        settings = Settings(_env_file=None)

    worker = Worker(FakeService(), None, stop_event=WorkerEvent())
    try:
        worker._poll.mark_busy()
        worker._wait(4.0, backoff=True)
        assert worker_waits == [4.0]
    finally:
        worker.close()


# ── P1-1: Presented.evidence rejects 1-char/punct & short ±1 autocorrect ────


def test_p1_1_presented_rejects_single_char_punct_and_short_cross_segment_autocorrect():
    s1 = source('main', 1, '请各号位重点注意检查前舱门滑梯预位状态。')
    s_short = source('main', 2, '好')
    s_neighbor = source('main', 3, '邻段提到注意饮食与休息安排。')
    sources = {('main', s['segment_id'], s['seq']): s for s in (s1, s_short, s_neighbor)}
    shown = Presented([s1, s_short], sources)

    # Stage 1 must reject 1-char / punctuation-only / 1-char+punct anchors on longer segments
    for bad_quote in ('的', '。', '请。', '，。'):
        with pytest.raises(MinutesError) as err:
            shown.evidence([SourceRef(phase='main', seq=1, quote=bad_quote)], 'main')
        assert err.value.code == 'INVALID_EVIDENCE'

    # Full-segment 1-char utterance still passes when quote equals whole segment
    ok_short = shown.evidence([SourceRef(phase='main', seq=2, quote='好')], 'main')
    assert ok_short[0]['seq'] == 2 and ok_short[0]['quote'] == '好'

    # Stage 2 must NOT silently rewrite a short generic word ("注意" / "检查") from forbidden ±1 neighbor seq=3 to seq=1
    for short_word in ('注意', '检查', '注意检查'):
        with pytest.raises(MinutesError) as err:
            shown.evidence([SourceRef(phase='main', seq=3, quote=short_word)], 'main')
        assert err.value.code == 'INVALID_EVIDENCE'

    # Even a longer phrase that actually appears verbatim in forbidden ±1 neighbor must be rejected, never rewritten
    s_overlap = source('main', 4, '本段强调起飞前十分钟完成客舱安全检查。')
    s_ctx_same = source('main', 5, '起飞前十分钟完成客舱安全检查并关门。')
    shown2 = Presented(
        [s_overlap],
        {('main', s['segment_id'], s['seq']): s for s in (s_overlap, s_ctx_same)},
    )
    with pytest.raises(MinutesError) as err_ctx:
        shown2.evidence([SourceRef(phase='main', seq=5, quote='起飞前十分钟完成客舱安全检查')], 'main')
    assert err_ctx.value.code == 'INVALID_EVIDENCE'


# ── P1-2: _arbitrate_required_anchors & optional_anchors visibility ─────────


def test_p1_2_macro_arbitration_authoritative_only_phase_guard_and_optional_citable():
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '安全风险'))
    door = rule('sop-base-09', '舱门风险防控', stage='安全必讲', points=('双人确认',))
    s1 = source('main', 1, '今天执飞北京大兴，客座率九成。')
    s2 = source('main', 2, '开关舱门必须双人交叉核对滑梯预位。')
    s_supp1 = source('supplement', 1, '补录确认起飞前风险提醒。')
    s_supp2 = source('supplement', 2, '补录强调舱门双人复核。')

    # 1) Unvalidated Stage-1 routed_main on specialized rule must NOT strip macro rule's authoritative anchor s1
    routed_main = {'sop-base-07': {1, 2}, 'sop-base-09': {1, 2}}
    routed_supp = {'sop-base-07': set(), 'sop-base-09': set()}
    eff_req, opt = _arbitrate_required_anchors(
        [macro, door],
        {'sop-base-07': [ref(s1), ref(s2)], 'sop-base-09': [ref(s2)]},
        routed_main,
        routed_supp,
    )
    assert [r['seq'] for r in eff_req['sop-base-07']] == [1]
    assert [r['seq'] for r in opt['sop-base-07']] == [2]
    assert routed_main['sop-base-07'] == {1}

    # 2) If ALL macro anchors collide with specialized anchors, macro still keeps at least 1 authoritative anchor
    routed_main2 = {'sop-base-07': {2, 99}, 'sop-base-09': {2}}
    routed_supp2 = {'sop-base-07': set(), 'sop-base-09': set()}
    eff_req2, opt2 = _arbitrate_required_anchors(
        [macro, door],
        {'sop-base-07': [ref(s2)], 'sop-base-09': [ref(s2)]},
        routed_main2,
        routed_supp2,
    )
    assert [r['seq'] for r in eff_req2['sop-base-07']] == [2]
    assert opt2['sop-base-07'] == []

    # 3) Phase-scoped guard: kept main anchor must NOT wipe supplement-side routed_supp when s_supp2 is sole supp seq
    routed_main3 = {'sop-base-07': {1}, 'sop-base-09': {2}}
    routed_supp3 = {'sop-base-07': {2}, 'sop-base-09': {2}}
    eff_req3, opt3 = _arbitrate_required_anchors(
        [macro, door],
        {'sop-base-07': [ref(s1), ref(s_supp2)], 'sop-base-09': [ref(s_supp2)]},
        routed_main3,
        routed_supp3,
    )
    assert [r['seq'] for r in eff_req3['sop-base-07']] == [1]
    assert routed_supp3['sop-base-07'] == {2}  # preserved because kept has no supplement anchor!

    # 4) Removed demoted optional_anchors are NOT sent to model when absent from citable segments
    seen_payloads = []

    def capture_draft(key, payload):
        seen_payloads.append(payload)
        return {'blocks': [paragraph(s1, '本班执飞北京大兴。')]}

    all_sources = {('main', s['segment_id'], s['seq']): s for s in (s1, s2)}
    by_pos = {('main', s['seq']): s for s in (s1, s2)}
    _draft_topic(
        Replay(capture_draft), 'd0', 'r0', macro,
        {'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
        [ref(s1)],
        supplement_required=False,
        final_review={'status': 'covered', 'covered_by': 'main', 'missing_points': []},
        sources=all_sources,
        by_position=by_pos,
        optional_anchors=[ref(s2)],  # seq=2 is NOT in citable!
    )
    assert 'optional_anchors' not in seen_payloads[0]

    # Same filter holds in _build_batch_payload
    batch_payload, _ = _build_batch_payload(
        '航班信息',
        [{
            'rule': macro,
            'supp_req': False,
            'final_review': {'status': 'covered', 'covered_by': 'main', 'missing_points': []},
            'refs': [ref(s1)],
            'citable': [s1],
            'route_entry': {'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
            'optional_anchors': [ref(s2)],
        }],
        by_position=by_pos,
        other_stage_siblings=[],
    )
    assert 'optional_anchors' not in batch_payload['topics'][0]


# ── P1-3: Batch max topics=4, batch siblings, & MODEL_TIMEOUT fallback ───────


def test_p1_3_batch_max_topics_siblings_and_timeout_fallback():
    assert _BATCH_MAX_TOPICS == 4
    rules = [rule(f'r{i}', f'短议题{i}', stage='协作确认') for i in range(1, 7)]
    segs = [source('main', i, f'已完成短议题{i}的标准确认。') for i in range(1, 7)]
    claims = {(f'r{i}', '确认'): [segs[i - 1]] for i in range(1, 7)}
    origins = {f'r{i}': 'main' for i in range(1, 7)}
    work = data(rules, segs, claims=claims, origins=origins)

    batch_sizes: list[int] = []
    batch_siblings_seen: list[tuple[set[str], list[str]]] = []
    timed_out_once = [False]

    def respond(key, payload):
        op = payload['operation']
        if op == 'minutes_route':
            return {'routes': [route_item(f'r{i}', main_seqs=[i]) for i in range(1, 7)]}
        if op == 'minutes_draft_batch':
            tids = [t['topic_id'] for t in payload['topics']]
            batch_sizes.append(len(tids))
            batch_siblings_seen.append((set(tids), list(payload['sibling_covered_topics'])))
            if not timed_out_once[0]:
                timed_out_once[0] = True
                raise ExecutionError('MODEL_TIMEOUT', retryable=True)
            return {'topics': [
                {'topic_id': tid, 'blocks': [paragraph(segs[int(tid[1:]) - 1], f'{tid}已完成确认。')]}
                for tid in tids
            ]}
        # Fallback single drafts for the timed-out batch
        tid = payload['rule']['id']
        return {'blocks': [paragraph(segs[int(tid[1:]) - 1], f'{tid}单项降级确认。')]}

    class BudgetReplay(Replay):
        def __init__(self, handler, rem_sec: float):
            super().__init__(handler)
            self._rem = rem_sec

        def remaining(self):
            return self._rem

    doc = generate(runtime=BudgetReplay(respond, 60.0), align_final_evidence=True, **work)
    assert sorted(batch_sizes) == [2, 4]
    assert len(doc['sections'][0]['topics']) == 6
    # Sibling topics for each batch must include topics from the OTHER batch in the same stage!
    for tids, sibs in batch_siblings_seen:
        expected_other = {f'短议题{i}' for i in range(1, 7) if f'r{i}' not in tids}
        assert expected_other.issubset(set(sibs))

    # Insufficient remaining budget (<15s) must NOT swallow MODEL_TIMEOUT
    timed_out_once[0] = False
    with pytest.raises(ExecutionError) as err_low_budget:
        generate(runtime=BudgetReplay(respond, 5.0), align_final_evidence=True, **work)
    assert err_low_budget.value.code == 'MODEL_TIMEOUT'

    # SOP final_conflict_recheck_batch also falls back to per-point on MODEL_TIMEOUT when budget is sufficient
    sop_rules = [sop_rule('r1', ['要点甲', '要点乙'], mode='all')]
    parts = [sop_segment(1, '要点甲已落实。'), sop_segment(2, '要点乙已落实。')]
    q1, q2 = sop_ref(parts[0]), sop_ref(parts[1])
    prior = wire(sop_rules, 'main', 2, {'要点甲': [q1], '要点乙': [q2]})
    final = wire(sop_rules, 'final', 2, {})
    sop_ops = []

    class BudgetModelDouble(ModelDouble):
        def __init__(self, answer, rem_sec: float):
            super().__init__(answer)
            self._rem = rem_sec

        def remaining(self):
            return self._rem

    def timeout_then_single(payload):
        sop_ops.append(payload['operation'])
        if payload['operation'] == 'final_conflict_recheck_batch':
            raise TransportError('MODEL_TIMEOUT')
        pt = payload['rules'][0]['recognitionPoints'][0]['name']
        return recheck_reply('covered', [q1 if pt == '要点甲' else q2], why=f'{pt}降级复核通过。')

    reconciled, _ = reconcile_final(
        runtime=BudgetModelDouble(timeout_then_single, 60.0),
        rules=sop_rules, segments=parts, prior=prior, final=final,
    )
    assert sop_ops[0] == 'final_conflict_recheck_batch'
    assert sop_ops.count('final_conflict_recheck') == 2
    assert reconciled['coverage_rate'] == 1.0

    with pytest.raises(TransportError) as sop_low_err:
        reconcile_final(
            runtime=BudgetModelDouble(timeout_then_single, 4.0),
            rules=sop_rules, segments=parts, prior=prior, final=final,
        )
    assert sop_low_err.value.code == 'MODEL_TIMEOUT'


# ── P1-4: Speculative draft cancel cleanup, siblings & supp_req parity ──────


def test_p1_4_speculative_miss_cancels_event_and_future():
    r1 = rule('r1', '已覆盖规则', stage='协作确认')
    s1 = source('main', 1, '已落实核心检查。')
    work = data([r1], [s1], claims={('r1', '确认'): [s1]}, origins={'r1': 'main'})

    miss_cancel = _ScopedCancelEvent()
    miss_fut: Future = Future()
    assert not miss_cancel.is_set()

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('r1', main_seqs=[1])]}
        return {'blocks': [paragraph(s1, '已落实核心检查。')]}

    doc = generate(
        runtime=Replay(respond),
        align_final_evidence=True,
        prelaunched_drafts={'r1': ('mismatched-vkey', miss_fut, miss_cancel)},
        **work,
    )
    assert topic(doc['sections'], 'r1')['blocks'][0]['text'] == '已落实核心检查。'
    # Mismatched speculative draft must be cancelled immediately!
    assert miss_cancel.is_set() is True
    assert miss_fut.cancelled() is True


def test_p1_4_scoped_cancel_event_tracks_parent_and_local():
    parent = Event()
    child = _ScopedCancelEvent(parent)
    assert not child.is_set()
    assert child.wait(0.02) is False
    parent.set()
    assert child.is_set() is True
    assert child.wait(0.05) is True


def test_p1_4_worker_speculative_supp_req_and_siblings_exclude_uncovered(tmp_path):
    from fastapi.testclient import TestClient
    from test_sop_v08_runtime import RULE, TOKEN, api, ingest, open_meeting, source as v08_source

    r_cov = {
        **RULE, 'id': 'r-cov', 'name': '已覆盖规则甲', 'sopStage': '安全必讲', 'riskLevel': '高',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '确认', 'description': '确认已核对'}],
    }
    r_uncov = {
        **RULE, 'id': 'r-uncov', 'name': '未覆盖绝不可泄露规则', 'sopStage': '服务必讲', 'riskLevel': '中',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '核查', 'description': '核查服务项'}],
    }
    app = api(tmp_path, v08_final_reruns=0)
    draft_payloads: list[dict] = []
    route_done = Event()

    def scripted_model(key, prompt, payload, schema, **limits):
        op = payload.get('operation')
        if op == 'scan':
            if payload['phase'] == 'final':
                # Wait briefly so pre_route finishes before final scan returns, forcing speculative draft execution!
                route_done.wait(2.0)
            segs = payload['segments']
            points = []
            for rl in payload['rules']:
                for pt in rl['recognitionPoints']:
                    if rl['id'] == 'r-cov':
                        if payload['phase'] == 'main':
                            points.append({'point_code': pt['point_code'], 'status': 'uncovered', 'explanation': '未覆盖', 'evidence': []})
                        elif payload['phase'] == 'supplement':
                            supp_seg = next(s for s in segs if s['phase'] == 'supplement')
                            points.append({
                                'point_code': pt['point_code'], 'status': 'covered', 'explanation': '补录已覆盖',
                                'evidence': [{'phase': 'supplement', 'seq': supp_seg['seq'], 'segment_id': supp_seg['segment_id'], 'quote': supp_seg['text']}],
                            })
                        else:
                            main_seg = next(s for s in segs if s['phase'] == 'main')
                            points.append({
                                'point_code': pt['point_code'], 'status': 'covered', 'explanation': '主会已覆盖',
                                'evidence': [{'phase': 'main', 'seq': main_seg['seq'], 'segment_id': main_seg['segment_id'], 'quote': main_seg['text']}],
                            })
                    else:
                        points.append({'point_code': pt['point_code'], 'status': 'uncovered', 'explanation': '未覆盖', 'evidence': []})
            return schema.model_validate({'points': points})
        if op == 'final_conflict_recheck':
            main_seg = next(s for s in payload['segments'] if s['phase'] == 'main')
            return schema.model_validate({
                'status': 'covered', 'explanation': '主会已覆盖',
                'evidence': [{'phase': 'main', 'seq': main_seg['seq'], 'segment_id': main_seg['segment_id'], 'quote': main_seg['text']}],
            })
        if op == 'minutes_route':
            res = schema.model_validate({'routes': [{'rule_id': 'r-cov', 'main_seqs': [1], 'supplement_seqs': [1], 'notes': ''}]})
            route_done.set()
            return res
        if op == 'minutes_draft':
            draft_payloads.append(payload)
            seg = payload['segments'][0]
            return schema.model_validate({
                'blocks': [{
                    'phase': seg['phase'], 'kind': 'paragraph', 'text': '已完成核心确认。',
                    'evidence': [{'phase': seg['phase'], 'seq': seg['seq'], 'quote': seg['text']}],
                }],
            })
        raise AssertionError(f'unexpected operation: {op}')

    worker = Worker(app.state.service, scripted_model)
    try:
        with TestClient(app, headers=TOKEN) as client:
            assert open_meeting(client, 'p1-4-spec', [r_cov, r_uncov]).status_code == 201
            assert ingest(client, 'p1-4-spec', [], final=True, segments=[v08_source(1, '主会已完成核心核对。')]).status_code == 200
            assert worker.run_one()
            assert ingest(client, 'p1-4-spec', [], phase='supplement', final=True, segments=[v08_source(1, '补录再次确认核心核对。', phase='supplement')]).status_code == 200
            assert worker.run_one()
            # Run minutes task
            assert worker.run_one()
        # Speculative draft must hit vkey cleanly (1 draft call for r-cov, NOT 2 from vkey miss!),
        # must set supplement_required=False once upgraded to main, and must exclude uncovered rule from siblings!
        r_cov_drafts = [dp for dp in draft_payloads if dp.get('rule') and dp['rule']['id'] == 'r-cov']
        assert len(r_cov_drafts) == 1
        assert r_cov_drafts[0]['supplement_required'] is False
        assert '未覆盖绝不可泄露规则' not in r_cov_drafts[0]['sibling_covered_topics']
    finally:
        worker.close()


# ── P1-5: OpenAI max_tokens & AsyncClient loop-switch / in-flight safety ────


def test_p1_5_openai_max_tokens_and_async_client_lifecycle():
    sent_bodies: list[dict] = []
    created_clients: list[httpx.AsyncClient] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(req.content.decode('utf-8')))
        return httpx.Response(
            200,
            json={
                'choices': [{
                    'finish_reason': 'stop',
                    'message': {'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}'},
                }],
            },
        )

    settings = Settings(
        _env_file=None,
        model_backend='openai',
        model_base_url='https://compat.example.test/v1',
        model_name='deepseek-v3',
        model_api_key='sk-test',
        v07_model_structure='json_mode',
    )
    model = StructuredModel(settings)

    def make_mock_client() -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        created_clients.append(c)
        return c

    model._new_async_client = make_mock_client
    model.method = 'json_mode'

    async def _one_call():
        return await model.ainvoke('k', 'sys', {'a': 1}, ProbeResult, timeout=5, output_tokens=2048)

    try:
        r1 = asyncio.run(_one_call())
        r2 = asyncio.run(_one_call())
        assert r1.items and r2.items
        assert len(created_clients) == 2
        # Previous loop's AsyncClient was recycled and closed on loop switch!
        assert created_clients[0].is_closed is True
        assert sent_bodies[0]['max_tokens'] == 2048
        assert 'max_completion_tokens' not in sent_bodies[0]
    finally:
        model.close()
    assert created_clients[1].is_closed is True


def test_p1_5_openai_close_defers_while_in_flight():
    entered = Event()
    release = Event()
    created: list[httpx.AsyncClient] = []

    async def slow_handler(req: httpx.Request) -> httpx.Response:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(
            200,
            json={
                'choices': [{
                    'finish_reason': 'stop',
                    'message': {'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}'},
                }],
            },
        )

    settings = Settings(
        _env_file=None,
        model_backend='openai',
        model_base_url='https://compat.example.test/v1',
        model_name='deepseek-v3',
        model_api_key='sk-test',
        v07_model_structure='json_mode',
    )
    model = StructuredModel(settings)

    def make_client() -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
        created.append(c)
        return c

    model._new_async_client = make_client
    model.method = 'json_mode'

    result_box: list = []

    def _run_call():
        result_box.append(model('k', 'sys', {}, ProbeResult, timeout=5, output_tokens=512))

    th = Thread(target=_run_call, daemon=True)
    th.start()
    assert entered.wait(2.0)
    # Closing while in-flight must NOT tear down the active client mid-request
    model.close()
    assert created[0].is_closed is False
    release.set()
    th.join(timeout=3.0)
    assert len(result_box) == 1 and result_box[0].items[0].status == 'ok'
    # Once the in-flight request completes, finally closes the deferred client!
    assert created[0].is_closed is True


# ── P1-6: hiagent_model prefer_sync, 504 budget, trailing comma, </think> ───


def test_p1_6_hiagent_prefer_sync_504_budget_trailing_comma_and_think_literal():
    # 1) Default prefer_sync excludes preemptible sop_live_review & sop_review
    defaults = Settings(_env_file=None)
    assert 'sop_live_review' not in defaults.hiagent_prefer_sync_capabilities
    assert 'sop_review' not in defaults.hiagent_prefer_sync_capabilities

    # 2) Prose + outer JSON with trailing comma must parse the OUTER object, NOT inner {"status":"ok"}
    parsed, reason = _parse_json_dict_with_reason('结果如下：\n{"points":[{"status":"ok"},]}')
    assert reason == 'ok'
    assert parsed == {'points': [{'status': 'ok'}]}

    # 3) Valid JSON containing literal </think> inside string values must NOT be mangled!
    literal_json = '{"note": "请勿输出</think>标签", "items": []}'
    assert _strip_fence(literal_json) == literal_json
    parsed_lit, reason_lit = _parse_json_dict_with_reason(literal_json)
    assert reason_lit == 'ok' and parsed_lit == {'note': '请勿输出</think>标签', 'items': []}

    fenced_lit = '```json\n{"note": "示例</think>内容"}\n```'
    assert _strip_fence(fenced_lit) == '{"note": "示例</think>内容"}'

    # Orphan leading thinking text without opening <think> is still stripped cleanly
    assert _strip_fence('思考过程...\n</think>\n{"items": []}') == '{"items": []}'

    # 4) 504 fallback requires >= 5.0s remaining budget; otherwise fails fast with MODEL_TIMEOUT
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(504, json={'message': 'gateway timeout'})
        return httpx.Response(200, json={'runId': 'async-1', 'status': 'success', 'output': '{"items":[]}'})

    settings = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_base_url='https://hiagent.example.test',
        hiagent_api_key='hi-key',
        hiagent_transport_mode='async',
    )
    model = HiAgentStructuredModel(settings, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        with pytest.raises(TransportError) as err:
            model('k', 'sys', {}, ProbeResult, timeout=2.0, output_tokens=256, capability='risk_interpretation')
        assert err.value.code == 'MODEL_TIMEOUT'
        # Did NOT submit /run_app_workflow when remaining budget < 5.0s!
        assert paths == ['/api/proxy/api/v1/sync_run_app_workflow']
    finally:
        model.close()


# ── P1-7: risk_interpretation/validator.py 4 precision & anti-bypass fixes ───


def test_p1_7_risk_validator_uppercase_units_slot_exact_decimal_ref_and_body_manual():
    req_dict = risk_request_dict(with_knowledge=True)
    req_dict['flight']['departure_weather'] = 'METAR 侧风 30KT，阵风 15M/S，降雨 50MM，能见度 800M（合 0.8KM）。'
    req_dict['rule']['knowledge_content'] = (
        '《客舱乘务员手册》\n'
        '航前须在起飞前 2.5 小时完成特殊旅客复核与舱门双人检查。\n'
        '条款 3.3.1.5：L4 门及 R4 门由 2号位 和 AT3 交叉核对。'
    )
    req_dict['factors'] = [{
        'factor_code': 'crew_slot',
        'factor_name': '号位与风速提示',
        'matched_conditions': ['PS12 与 2号位 协同，L4 门操作注意 30KT 侧风'],
        'source_data': {'乘务长': 'PS12', '协同号位': '2号位', '舱门': 'L4', '座位': '12A'},
    }]
    req = RiskInterpretRequest.model_validate(req_dict)
    budgeted = assemble_budgeted_context(req)

    # 1) Uppercase 30KT/50MM/800M/15M/S extracted -> "30节" / "50毫米" / "800米" PASS;
    # 2) PS12 + 2号位 -> AT2 PASSES (no longer falsely rejected by PS12.endswith('2'))!
    ok_res = validate_risk_output(
        RiskModelOutput(
            risk_summary='本班侧风 30节（15米/秒），降雨 50毫米，能见度 800米，AT2 协同 PS12 做好 L4 门及 12A 座位保障。',
            briefing_points=['AT2 与 PS12 共同关注 L4 门防风处置。'],
            references=['航前须在起飞前 2.5 小时完成特殊旅客复核与舱门双人检查'],
        ),
        req,
        budgeted,
    )
    assert ok_res.ok, f'unexpected violations: {ok_res.violations}'

    # 1b) Fabricated uppercase 99KT is caught!
    bad_kt = validate_risk_output(
        RiskModelOutput(
            risk_summary='本班阵风高达 99KT，AT2 关注 L4 门。',
            briefing_points=['关注 L4 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not bad_kt.ok and any('99KT' in v for v in bad_kt.violations)

    # 2b) Lowercase 15b / l1 / at9 CANNOT bypass seat/door/position validation!
    bad_lower = validate_risk_output(
        RiskModelOutput(
            risk_summary='需安排 at9 在 l1 门附近照顾 15b 旅客。',
            briefing_points=['复核 L4 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not bad_lower.ok
    joined_lower = ' '.join(bad_lower.violations)
    assert '15b' in joined_lower and 'l1' in joined_lower and 'at9' in joined_lower

    # 3) Fabricated plain reference carrying incidental bare decimal "2.5" CANNOT bypass traceability!
    bad_ref = validate_risk_output(
        RiskModelOutput(
            risk_summary='AT2 关注 L4 门及 30节侧风。',
            briefing_points=['复核 L4 门。'],
            references=['编造规定 2.5'],
        ),
        req,
        budgeted,
    )
    assert not bad_ref.ok and any('编造规定 2.5' in v for v in bad_ref.violations)

    # 4) With knowledge present, fabricated manual title in body_text is caught!
    bad_manual = validate_risk_output(
        RiskModelOutput(
            risk_summary='依据《虚构运行保障手册》，AT2 需关注 L4 门。',
            briefing_points=['复核 L4 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not bad_manual.ok and any('虚构运行保障手册' in v for v in bad_manual.violations)


# ── P1-8: _drop_stale_mysql_index 1091 & _same_non_thinking_final_route ─────


def test_p1_8_drop_stale_mysql_index_1091_and_same_route_fields(monkeypatch):
    class FakeMySQL1091(Exception):
        def __init__(self):
            self.orig = RuntimeError(1091, "Can't DROP 'ix_old'; check that column/key exists")

    class FakeOtherErr(Exception):
        def __init__(self):
            self.orig = RuntimeError(1142, 'DROP command denied')

    class FakeConn:
        dialect = mysql.dialect()

        def __init__(self, err):
            self._err = err

        def execute(self, _stmt):
            raise self._err

    class FakeInsp:
        def get_indexes(self, _table):
            return [{'name': 'ix_old', 'column_names': ['a', 'b']}]

    monkeypatch.setattr('preflight_ai.platform.sop_v07_store.inspect', lambda _c: FakeInsp())
    # 1091 treated as idempotently already dropped
    _drop_stale_mysql_index(FakeConn(FakeMySQL1091()), 'sop_v07_tasks', 'ix_old', ('b', 'a'))
    # Non-1091 errors still propagate
    with pytest.raises(FakeOtherErr):
        _drop_stale_mysql_index(FakeConn(FakeOtherErr()), 'sop_v07_tasks', 'ix_old', ('b', 'a'))

    # _same_non_thinking_final_route checks transport_mode and base_url too
    @dataclass(frozen=True)
    class FakeRoute:
        thinking: str
        backend: str
        model_name: str
        api_key: str
        transport_mode: str
        base_url: str = ''

    class FakeSettings:
        def __init__(self, r_scan, r_final):
            self._routes = {'sop_review': r_scan, 'sop_final_review': r_final}

        def capability_route(self, cap):
            return self._routes[cap]

    base = FakeRoute('disabled', 'hiagent_workflow', 'm', 'k', 'async', 'https://a.test')
    assert _same_non_thinking_final_route(FakeSettings(base, base)) is True
    diff_mode = FakeRoute('disabled', 'hiagent_workflow', 'm', 'k', 'sync', 'https://a.test')
    assert _same_non_thinking_final_route(FakeSettings(base, diff_mode)) is False
    diff_url = FakeRoute('disabled', 'hiagent_workflow', 'm', 'k', 'async', 'https://b.test')
    assert _same_non_thinking_final_route(FakeSettings(base, diff_url)) is False


# ── P1-9 & P2-5: allinone healthcheck ignores HTTP_PROXY & wakeup ordering ──


def test_p1_9_and_p2_5_allinone_healthcheck_no_proxy_and_wakeup_after_migrations(monkeypatch):
    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(('127.0.0.1', 0), _OkHandler)
    port = srv.server_address[1]
    th = Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # Inject dead HTTP_PROXY without NO_PROXY=127.0.0.1; run_healthcheck must still succeed!
        monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
        monkeypatch.setenv('http_proxy', 'http://127.0.0.1:1')
        monkeypatch.delenv('NO_PROXY', raising=False)
        monkeypatch.delenv('no_proxy', raising=False)
        assert allinone.run_healthcheck(
            env={'API_INTERNAL_PORT': str(port), 'CONSOLE_ENABLED': 'false'},
            timeout=2.0,
        ) is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)

    # P2-5: allocate_wakeup_env avoids pre-configured existing ports & runs AFTER migrations in main()
    preset_env = {'PREFLIGHT_WAKEUP_QA_API_PORT': '49152'}
    allocated = allocate_wakeup_env(preset_env)
    assert allocated['PREFLIGHT_WAKEUP_QA_API_PORT'] == '49152'
    assert len(set(allocated.values())) == len(TOPIC_ENV_VARS)

    order_log: list[str] = []
    monkeypatch.setattr(allinone, 'wait_for_database', lambda *_a, **_kw: order_log.append('wait_db'))
    monkeypatch.setattr(allinone, 'run_migrations', lambda **_kw: order_log.append('migrate'))
    monkeypatch.setattr(
        'preflight_ai.platform.wakeup.allocate_wakeup_env',
        lambda: (order_log.append('alloc_wakeup') or {'PREFLIGHT_WAKEUP_SOP_PORT': '40001'}),
    )
    monkeypatch.setattr(allinone, 'build_process_specs', lambda **_kw: (order_log.append('build_specs') or []))
    monkeypatch.setattr(allinone, 'supervise', lambda *_a, **_kw: 0)
    with pytest.raises(SystemExit) as sysexit:
        allinone.main([])
    assert sysexit.value.code == 0
    assert order_log == ['wait_db', 'migrate', 'alloc_wakeup', 'build_specs']


# ── P2-1 & P2-2: Sender Keep-Alive body drain & Worker full-slot zero-5QPS ──


def test_p2_1_and_p2_2_sender_drains_keepalive_body_and_worker_no_5qps(tmp_path):
    # P2-2: Sender drains <=4KiB bodies for keep-alive reuse and stops early on huge bodies
    bytes_read = [0]

    class TrackedStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes):
            self._payload = payload

        def __iter__(self):
            for i in range(0, len(self._payload), 1024):
                chunk = self._payload[i : i + 1024]
                bytes_read[0] += len(chunk)
                yield chunk

    store = Store(f'sqlite:///{tmp_path / "sender_drain.db"}')
    store.setup()
    try:
        small_payload = b'{"code":0,"msg":"ok"}'
        with httpx.Client(transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, stream=TrackedStream(small_payload))
        )) as http_small:
            sender = Sender(store, http_small, 'https://receiver.test/cb', 'tok')
            try:
                sender._deliver({'event_id': 'e1', 'task': {'meeting_id': 'm1'}}, 'l1', 1)
                assert bytes_read[0] == len(small_payload)
            finally:
                sender.close()

        bytes_read[0] = 0
        huge_payload = b'x' * 32768
        with httpx.Client(transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, stream=TrackedStream(huge_payload))
        )) as http_huge:
            sender2 = Sender(store, http_huge, 'https://receiver.test/cb', 'tok')
            try:
                sender2._deliver({'event_id': 'e2', 'task': {'meeting_id': 'm1'}}, 'l2', 1)
                assert bytes_read[0] == 4096
            finally:
                sender2.close()
    finally:
        store.close()

    # P2-1: Worker with all slots busy does NOT poll queue.next_wakeup_delay at 5 QPS; wakes via done_callback
    release = Event()
    started = Event()
    wakeup_queries = [0]

    class BusyStore:
        postgres = False

    class BusyService:
        store = BusyStore()
        settings = Settings(_env_file=None, worker_concurrency=1)

    worker = Worker(BusyService(), None)
    claims_left = [{'id': 't1', 'meeting_id': 'm1', 'kind': 'main', 'target': 1, 'recoveries': 0}]

    def fake_claims():
        if claims_left:
            yield claims_left.pop(0)

    def fake_execute(_claim):
        started.set()
        release.wait(2.0)

    def counting_delay(cap):
        wakeup_queries[0] += 1
        return cap

    worker.claims = fake_claims
    worker.execute = fake_execute
    worker.queue.next_wakeup_delay = counting_delay

    th = Thread(target=worker.run, daemon=True)
    th.start()
    try:
        assert started.wait(1.0)
        sleep(0.45)
        # While the 1 slot is occupied, next_wakeup_delay must NOT be hammered (0 queries during full-slot execution!)
        assert wakeup_queries[0] == 0
        release.set()
        sleep(0.1)
    finally:
        worker.request_stop()
        th.join(timeout=2.0)
        worker.close()


# ── P2-3: _scan_plan keeps 16-point group intact on single overlong VAD seg ──


def test_p2_3_scan_plan_overlong_vad_keeps_16pt_group_intact():
    rules = [sop_rule(f'r{i}', [f'点{i}A', f'点{i}B']) for i in range(1, 9)]  # 16 points total
    short_segs = [sop_segment(i, f'第{i}段常规简短发言内容。') for i in range(1, 6)]
    overlong_seg = sop_segment(6, '这是一条超长连续语音识别分句内容。' * 120)
    segments = [*short_segs, overlong_seg]

    # Budget fits the full 16-pt group + ordinary short segments, but NOT the overlong segment intact
    budget_limit = 3500
    rt = ModelDouble(
        lambda p: answer_each(p, lambda _: judgment()),
        budget=lambda payload: len(json.dumps(payload, ensure_ascii=False)) <= budget_limit,
    )
    planned = list(_scan_plan(rt, 'main', segments, rules, group_max_points=16))
    # Must NOT bisect the 16-point group into 8 or 16 tiny rule groups!
    assert len(planned) == 1
    group, windows = planned[0]
    assert sum(len(r['recognitionPoints']) for r in group) == 16
    assert len(windows) >= 2


# ── P2-4: case.turns role order & direct route reclaims uncovered to __other__ ─


def test_p2_4_case_turns_role_order_and_direct_route_reclaims_uncovered_to_other():
    s1 = source('main', 1, '事件背景说明。')
    s2 = source('main', 2, '对应防控要求。')
    s3 = source('main', 3, '后续补充背景。')
    all_segs = [s1, s2, s3]
    shown = Presented(all_segs, {('main', s['segment_id'], s['seq']): s for s in all_segs})

    # Invalid case.turns role sequences rejected
    for bad_turns in (
        [turn('answer', s2, '无开头背景')],
        [turn('question', s1, '背景一'), turn('question', s3, '连续背景二')],
        [turn('question', s1, '背景一'), turn('question', s3, '背景二'), turn('answer', s2, '措施')],
    ):
        with pytest.raises(MinutesError) as err:
            public_block(Block.model_validate(case_block('异常案例', turns=bad_turns)), shown)
        assert err.value.code == 'MODEL_INVALID_OUTPUT'

    # Valid case.turns role sequences accepted
    ok_case = public_block(Block.model_validate(case_block(
        '标准案例', turns=[turn('question', s1, '背景。'), turn('answer', s2, '防控措施。')],
    )), shown)
    assert [t['role'] for t in ok_case['turns']] == ['question', 'answer']

    # Direct generate() (no precomputed_routes) reclaims uncovered-rule segments to __other__ just like pre_route!
    r_cov = rule('cov', '已覆盖规则', stage='协作确认')
    r_uncov = rule('uncov', '未覆盖规则', stage='安全必讲')
    seg_a = source('main', 1, '已确认核心分工。')
    seg_b = source('main', 2, '顺带提醒了休息室物品摆放。')
    work = data([r_cov, r_uncov], [seg_a, seg_b], claims={('cov', '确认'): [seg_a]}, origins={'cov': 'main'})

    def direct_respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('cov', main_seqs=[1]),
                route_item('uncov', main_seqs=[2]),
            ]}
        ident = payload['rule']['id'] if payload['rule'] else None
        if ident == 'cov':
            return {'blocks': [paragraph(seg_a, '已确认核心分工。')]}
        assert payload['routed_seqs']['main'] == [2]
        return {'blocks': [paragraph(seg_b, '提醒休息室物品摆放。')]}

    doc = generate(runtime=Replay(direct_respond), align_final_evidence=True, **work)
    other_topic = topic(doc['sections'], None)
    assert [c['seq'] for c in other_topic['blocks'][0]['evidence']] == [2]


# ── P2-6: Config defaults aligned with production HiAgent DSL ────────────────


def test_p2_6_config_aligned_with_prod_hiagent_dsl():
    dsl_text = (REPO_ROOT / 'docs' / '生产HiAgentDSL' / '南航航前协作.yaml').read_text(encoding='utf-8')
    assert 'MaxTokens: 16384' in dsl_text
    assert 'TimeoutSeconds: 180' in dsl_text

    code_defaults = Settings(_env_file=None)
    example_cfg = Settings(_env_file=None, config_file=REPO_ROOT / 'config.example.yaml')
    prod_cfg = Settings(_env_file=None, config_file=REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml')
    for cfg in (code_defaults, example_cfg, prod_cfg):
        assert cfg.v07_model_output_tokens == 16_384
        assert cfg.model_timeout_seconds == 180
        assert cfg.hiagent_prefer_sync_capabilities == ('risk_interpretation', 'minutes_route', 'qa')
