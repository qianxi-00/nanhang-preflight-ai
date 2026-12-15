"""v2.0.2 deep-review tests covering SOP Review, Queue, Worker, Sender, Q-A, and P9 (S1-S13)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import inspect
import json
import logging
from threading import Barrier, Event, Lock
from time import monotonic

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from preflight_ai.app.v07_worker import Worker, _BoundedPool, _derive_runtime, review_coverage
from preflight_ai.app.v08_sender import Sender
from preflight_ai.contracts.sop_v07 import (
    MAX_POINT_DESCRIPTION_CHARS,
    MAX_RECOGNITION_PROMPT_CHARS,
    SopRule,
)
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_review import (
    _BATCH_REREAD_PROMPT,
    _REREAD_PROMPT,
    _SCAN_PROMPT,
    ReviewError,
    _combine_scans,
    _findings,
    _is_pure_transition_quote,
    _split_rules_by_points,
    _weak_coverage_issue,
    review,
)
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError
from preflight_ai.modules.sop_review.v08_final_evidence import _RECHECK_PROMPT, reconcile_final
from preflight_ai.platform.sop_v07_model import ExecutionError
from preflight_ai.platform.sop_v07_runtime import TaskRuntime
from preflight_ai.platform.sop_v07_store import outbox, tasks
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref, rule as sop_rule, segment as sop_segment
from test_sop_v08_final_evidence import recheck_reply, wire
from test_sop_v08_runtime import BASE, RULE, TOKEN, api, ingest, open_meeting, replay_model, source as v08_source


# ---------------------------------------------------------------------------
# S1: Split vs Repair quota separation + balanced point split + single-point retries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('shape_name', 'rule_spec'),
    [
        ('1_1_6', [('r1', 1), ('r2', 1), ('r3', 6)]),
        ('1_7', [('r1', 1), ('r2', 7)]),
        ('8', [('r1', 8)]),
    ],
)
def test_s1_balanced_split_and_separated_repair_quota_recover_bad_json(shape_name, rule_spec, monkeypatch):
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda _d, _c=None: False)

    rules = [
        sop_rule(rid, [f'{rid}-p{i}' for i in range(1, count + 1)], mode='all', stage='安全必讲')
        for rid, count in rule_spec
    ]
    # Verify _split_rules_by_points splits every 8-point shape evenly 4 + 4.
    left, right = _split_rules_by_points(rules)
    assert sum(len(r['recognitionPoints']) for r in left) == 4
    assert sum(len(r['recognitionPoints']) for r in right) == 4

    all_point_names = [pt['name'] for r in rules for pt in r['recognitionPoints']]
    seg_text = '本次航前会已逐项核对确认：' + '、'.join(all_point_names) + '，全部落实完毕。'
    segs = [sop_segment(1, seg_text)]

    # Fail EVERY intermediate split (size > 1) on first call, AND fail one leaf twice with bad JSON!
    target_leaf = all_point_names[-1]
    leaf_failures = {target_leaf: 0}
    lock = Lock()
    call_count = [0]

    def flaky_answer(payload):
        pts = [pt['name'] for r in payload['rules'] for pt in r['recognitionPoints']]
        with lock:
            call_count[0] += 1
            if len(pts) > 1:
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            if pts[0] == target_leaf and leaf_failures[target_leaf] < 2:
                leaf_failures[target_leaf] += 1
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return answer_each(payload, lambda name: judgment([ref(segs[0])]))

    rt = ModelDouble(flaky_answer)
    res = review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True)
    assert res['coverage_rate'] == 1.0, shape_name
    assert leaf_failures[target_leaf] == 2
    # 1(8) + 2(4) + 4(2) + 8(1) + 2(leaf retries) = 17 <= 2*8 + 4 = 20
    assert call_count[0] <= 2 * 8 + 4


def test_s1_single_point_output_limit_retries_once_and_retry_malformed_removed(monkeypatch):
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda _d, _c=None: False)

    assert 'retry_malformed' not in inspect.signature(_findings).parameters
    assert 'retry_malformed' not in inspect.signature(_combine_scans).parameters

    segs = [sop_segment(1, '一号位已核对确认前舱门滑梯预位状态。')]
    rules = [sop_rule('r1', ['舱门预位'])]

    # Fails once with MODEL_OUTPUT_LIMIT -> retries once and succeeds.
    calls = [0]

    def limit_once(payload):
        calls[0] += 1
        if calls[0] == 1:
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
        return answer_each(payload, lambda _: judgment([ref(segs[0])]))

    res = review(runtime=ModelDouble(limit_once), rules=rules, segments=segs, phase='main', through_seq=1)
    assert res['coverage_rate'] == 1.0
    assert calls[0] == 2

    # Fails twice with MODEL_OUTPUT_LIMIT -> stops after 1 retry (2 total calls).
    calls_twice = [0]

    def limit_always(_payload):
        calls_twice[0] += 1
        raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)

    with pytest.raises(ExecutionError) as err:
        review(runtime=ModelDouble(limit_always), rules=rules, segments=segs, phase='main', through_seq=1)
    assert err.value.code == 'MODEL_OUTPUT_LIMIT'
    assert calls_twice[0] == 2


# ---------------------------------------------------------------------------
# S2: Tighten overly-lenient point coverage judgment (prompt + deterministic guard)
# ---------------------------------------------------------------------------


def test_s2_prompts_and_transition_regex_scope():
    for prompt_text in (_SCAN_PROMPT, _REREAD_PROMPT, _BATCH_REREAD_PROMPT, _RECHECK_PROMPT):
        assert '纯过渡句' in prompt_text
        assert '关键事实' in prompt_text

    # Pure transitions MUST be caught.
    for phrase in (
        '接下来看一下安全风险。',
        '下面转入客舱安全部分。',
        '好，下面我们说一下锂电池。',
        '然后进入下一个话题。',
        '下一个话题',
        '那么讲一下07综合研判。',
        '顺便提一下颠簸。',
        '下面看一下锂电池防控要求。',
    ):
        assert _is_pure_transition_quote(phrase), phrase

    # Legitimate confirmations and substantive sentences starting with transition words MUST NOT be flagged.
    for phrase in (
        '没问题',
        '正常',
        '已检查',
        '已核对岗位。',
        '今天没有党员。',
        '接下来看一下今天的中度颠簸预报，预计10点有中度颠簸，立即停止热饮服务。',
        '下面我们已确认3号门滑梯预位，双人交叉检查完好。',
    ):
        assert not _is_pure_transition_quote(phrase), phrase

    # Short non-substantive quote < 12 chars is flagged as SHORT_EVIDENCE, while backed short confirmations pass.
    assert _weak_coverage_issue([{'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': '大家注意安全'}]) == 'SHORT_EVIDENCE'
    assert _weak_coverage_issue([{'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': '中度以上颠簸几声铃'}]) == 'SHORT_EVIDENCE'
    assert _weak_coverage_issue([{'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': '没问题'}]) is None
    assert _weak_coverage_issue([{'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': '已检查'}]) is None
    assert _weak_coverage_issue([
        {'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': '大家证件和手电筒都检查了吗？'},
        {'phase': 'main', 'segment_id': 'm-2', 'seq': 2, 'quote': '没问题'},
    ]) is None


def test_s2_guard_re_verifies_transition_and_downgrades_if_still_transitional(monkeypatch):
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda _d, _c=None: False)

    segs = [
        sop_segment(1, '好，下面我们说一下客舱颠簸。'),
        sop_segment(2, '大家今天注意安全，下一个话题。'),
    ]
    rules = [sop_rule('r_turb', ['颠簸处置'])]

    # Case 1: Model stubbornly cites pure transition on both scan and re-verify -> deterministically downgraded to uncovered!
    seen_prompts: list[str] = []

    class CaptureDouble(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            seen_prompts.append(prompt)
            return super().call(key, prompt, payload, schema, **kwargs)

    rt_stubborn = CaptureDouble(lambda p: answer_each(p, lambda _: judgment([ref(segs[0])])))
    res_stubborn = review(runtime=rt_stubborn, rules=rules, segments=segs, phase='main', through_seq=2)
    assert res_stubborn['rules'][0]['status'] == 'uncovered'
    assert res_stubborn['rules'][0]['evidence'] == []
    assert len(rt_stubborn.calls) == 2
    assert '过渡句' in seen_prompts[1]

    # Case 2: Short non-substantive quote ("大家今天注意安全") triggers 1 re-verify -> model returns uncovered.
    rt_short = CaptureDouble(
        lambda p: answer_each(p, lambda _: judgment([ref(segs[1], '大家今天注意安全')]))
        if p['operation'] == 'scan'
        else answer_each(p, lambda _: judgment([], explanation='原文仅为泛泛安全提醒，无实质颠簸处置。'))
    )
    res_short = review(runtime=rt_short, rules=rules, segments=segs, phase='main', through_seq=2)
    assert res_short['rules'][0]['status'] == 'uncovered'
    assert [p['operation'] for _, p in rt_short.calls] == ['scan', 'reread']

    # Case 3: Short confirmation backed by question context passes cleanly with 1 scan call (no spurious block).
    confirm_segs = [
        sop_segment(1, '请大家确认手电筒和电子证照都检查了吗？'),
        sop_segment(2, '没问题'),
    ]
    rt_confirm = ModelDouble(lambda p: answer_each(p, lambda _: judgment([ref(confirm_segs[0]), ref(confirm_segs[1])])))
    res_confirm = review(
        runtime=rt_confirm, rules=[sop_rule('r_confirm', ['证照装具'])],
        segments=confirm_segs, phase='main', through_seq=2,
    )
    assert res_confirm['rules'][0]['status'] == 'covered'
    assert len(rt_confirm.calls) == 1


# ---------------------------------------------------------------------------
# S3: WindowBudgetError -> MODEL_CONTEXT_LIMIT (non-retryable); unknown -> INTERNAL_ERROR (non-retryable)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('exc', 'expected_code'),
    [
        (WindowBudgetError('cannot fit window'), 'MODEL_CONTEXT_LIMIT'),
        (RuntimeError('unexpected bug'), 'INTERNAL_ERROR'),
    ],
)
def test_s3_worker_classifies_window_budget_and_unknown_exceptions_non_retryable(tmp_path, monkeypatch, exc, expected_code):
    app = api(tmp_path, v08_main_final_reruns=1, v08_final_reruns=1)
    worker = Worker(app.state.service, replay_model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 's3-err').status_code == 201
        task_id = ingest(client, 's3-err', [1], final=True).json()['review_task_id']
        monkeypatch.setattr(worker, 'build_result', lambda _claim, cancel_event=None: (_ for _ in ()).throw(exc))
        assert worker.run_one()
        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
    assert terminal['status'] == 'failed'
    assert terminal['error_code'] == expected_code
    assert terminal['retryable'] is False
    # Must NOT rerun internally.
    assert not worker.run_one()


# ---------------------------------------------------------------------------
# S4: Rerun prompt & work-key perturbation while preserving verified artifact reuse
# ---------------------------------------------------------------------------


def test_s4_rerun_perturbs_model_key_and_prompt_while_reusing_verified_groups(tmp_path):
    app = api(tmp_path, sop_group_max_points=1, v08_main_final_reruns=1, v08_main_final_rerun_delay_seconds=5, v07_model_retries=0)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]

    r1 = deepcopy(RULE)
    r2 = {**deepcopy(RULE), 'id': 'r2', 'name': '资料清点', 'recognitionPoints': [{'name': '清点', 'description': '确认清点'}]}

    calls_by_rule: dict[str, list[tuple[str, str]]] = {'r1': [], 'r2': []}

    def model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'scan':
            rid = payload['rules'][0]['id']
            calls_by_rule[rid].append((key, prompt))
            if rid == 'r2' and len(calls_by_rule['r2']) == 1:
                raise ExecutionError('MODEL_UNAVAILABLE', retryable=True)
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 's4-rerun', [r1, r2]).status_code == 201
        tid = ingest(client, 's4-rerun', [], final=True, segments=[v08_source(1, '已核对岗位并完成清点。')]).json()['review_task_id']
        assert worker.run_one()  # r1 passes, r2 fails -> schedules rerun
        clock[0] += 5.0
        assert worker.run_one()  # rerun reuses r1, retries r2 with perturbed key & prompt
        terminal = client.get(f'{BASE}/tasks/{tid}').json()

    assert terminal['status'] == 'succeeded'
    assert len(calls_by_rule['r1']) == 1  # verified artifact reused!
    assert len(calls_by_rule['r2']) == 2
    key0, prompt0 = calls_by_rule['r2'][0]
    key1, prompt1 = calls_by_rule['r2'][1]
    assert key0 != key1 and ':gen1:' in key1
    assert '第 1 次重审' not in prompt0
    assert '第 1 次重审，请严格输出合法 JSON' in prompt1

    # Also verify reconcile_final perturbs prompt and key when retry_generation=1.
    recheck_prompts: list[tuple[str, str]] = []

    class RecheckCapture(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            recheck_prompts.append((key, prompt))
            return super().call(key, prompt, payload, schema, **kwargs)

    parts = [sop_segment(1, '一号位已明确交接职责。')]
    rules_rc = [sop_rule('r', ['交接'])]
    prior = wire(rules_rc, 'main', 1, {'交接': [ref(parts[0])]})
    final = wire(rules_rc, 'final', 1, {})
    reconcile_final(
        runtime=RecheckCapture(lambda _p: recheck_reply('covered', [ref(parts[0])])),
        rules=rules_rc, segments=parts, prior=prior, final=final, retry_generation=1,
    )
    assert len(recheck_prompts) == 1
    assert ':gen1:' in recheck_prompts[0][0]
    assert '第 1 次重审，请严格输出合法 JSON' in recheck_prompts[0][1]


# ---------------------------------------------------------------------------
# S5: Dynamic per-task call budget & 422 oversized rule bounds
# ---------------------------------------------------------------------------


def test_s5_dynamic_call_budget_and_oversized_rule_422(tmp_path):
    app = api(tmp_path)
    queue = Queue(app.state.service)

    def _make_rules(total_points: int) -> list[dict]:
        return [
            {
                **deepcopy(RULE),
                'id': f'r-{i}',
                'name': f'规则{i}',
                'recognitionPoints': [{'name': f'点{i}-{j}', 'description': '核对确认'} for j in range(5)],
            }
            for i in range(total_points // 5)
        ]

    with TestClient(app, headers=TOKEN) as client:
        # 1) 10 points -> floor at v07_model_max_calls=160
        assert open_meeting(client, 's5-small', _make_rules(10)).status_code == 201
        assert ingest(client, 's5-small', [1], final=True).status_code == 200
        assert queue.claim('s5-small')['plan']['limits']['calls'] == 160

        # 2) 45 points -> 4 * 45 + 40 = 220 (above 160, below cap 400)
        assert open_meeting(client, 's5-mid', _make_rules(45)).status_code == 201
        assert ingest(client, 's5-mid', [1], final=True).status_code == 200
        assert queue.claim('s5-mid')['plan']['limits']['calls'] == 220

        # 3) 120 points -> 4 * 120 + 40 = 520 -> capped at default 400
        assert open_meeting(client, 's5-big', _make_rules(120)).status_code == 201
        assert ingest(client, 's5-big', [1], final=True).status_code == 200
        assert queue.claim('s5-big')['plan']['limits']['calls'] == 400

        # 4) Oversized recognitionPrompt (> MAX_RECOGNITION_PROMPT_CHARS) -> 422 INVALID_RULE
        huge_prompt_rule = {**deepcopy(RULE), 'recognitionPrompt': '规' * (MAX_RECOGNITION_PROMPT_CHARS + 1)}
        resp_prompt = open_meeting(client, 's5-huge-prompt', [huge_prompt_rule])
        assert resp_prompt.status_code == 422 and resp_prompt.json()['code'] == 'INVALID_RULE'

        # 5) Oversized point description (> MAX_POINT_DESCRIPTION_CHARS) -> 422 INVALID_RULE
        huge_desc_rule = {
            **deepcopy(RULE),
            'recognitionPoints': [{'name': '核对', 'description': '描' * (MAX_POINT_DESCRIPTION_CHARS + 1)}],
        }
        resp_desc = open_meeting(client, 's5-huge-desc', [huge_desc_rule])
        assert resp_desc.status_code == 422 and resp_desc.json()['code'] == 'INVALID_RULE'

    # 6) Rule within char cap but exceeding configured v07_model_context_tokens -> 422 before enqueueing!
    tight_dir = tmp_path / 'tight'
    tight_dir.mkdir()
    tight_app = api(tight_dir, v07_model_context_tokens=4096)
    with TestClient(tight_app, headers=TOKEN) as tight_client:
        too_big_for_ctx = {**deepcopy(RULE), 'recognitionPrompt': '航前安全核对要求' * 400}
        assert len(too_big_for_ctx['recognitionPrompt']) < MAX_RECOGNITION_PROMPT_CHARS
        resp_ctx = open_meeting(tight_client, 's5-tight-ctx', [too_big_for_ctx])
        assert resp_ctx.status_code == 422 and resp_ctx.json()['code'] == 'INVALID_RULE'
        # Verify meeting was NOT persisted.
        assert ingest(tight_client, 's5-tight-ctx', [1], final=True).status_code == 404

    # Direct Pydantic schema check
    with pytest.raises(Exception):
        SopRule.model_validate({**deepcopy(RULE), 'recognitionPrompt': 'x' * (MAX_RECOGNITION_PROMPT_CHARS + 1)})


# ---------------------------------------------------------------------------
# S6: Parallel repair of validation-failed points
# ---------------------------------------------------------------------------


def test_s6_validation_failed_points_repair_concurrently(monkeypatch):
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda _d, _c=None: False)

    segs = [sop_segment(1, '本次航前会已逐项核对确认装备、清单、分工三项内容。')]
    rules = [sop_rule('r1', ['装备', '清单', '分工'], mode='all')]
    barrier = Barrier(3, timeout=3.0)
    entered_concurrently = [0]
    lock = Lock()

    def answer(payload):
        if payload['operation'] == 'scan':
            # All 3 points return invalid quotes -> triggers S6 parallel validation repair!
            return answer_each(payload, lambda _: judgment([ref(segs[0], '伪造的错误引文')]))
        # All 3 reread repairs MUST reach the barrier concurrently!
        barrier.wait()
        with lock:
            entered_concurrently[0] += 1
        return answer_each(payload, lambda _: judgment([ref(segs[0])]))

    res = review(runtime=ModelDouble(answer), rules=rules, segments=segs, phase='main', through_seq=1)
    assert res['coverage_rate'] == 1.0
    assert entered_concurrently[0] == 3
    assert [pt['point_name'] for pt in res['rules'][0]['point_results']] == ['装备', '清单', '分工']


# ---------------------------------------------------------------------------
# S8: Degraded deep-verify recorded in summary & warning logs
# ---------------------------------------------------------------------------


def test_s8_deep_verify_degradation_recorded_in_summary_and_logs(caplog):
    rules = [sop_rule('r_ok', ['已覆要点']), sop_rule('r_deg', ['降级要点甲', '降级要点乙'], mode='all')]
    segs = [sop_segment(1, '本次会议已核对确认已覆要点全部落实完毕。')]
    prior = review(
        runtime=ModelDouble(lambda p: answer_each(p, lambda n: judgment([ref(segs[0])]) if n == '已覆要点' else judgment())),
        rules=rules, segments=segs, phase='main', through_seq=1, phase_final=True, phase_seal=True,
    )

    class FailingDeepRuntime(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            if kwargs.get('capability') == 'sop_final_review':
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return super().call(key, prompt, payload, schema, **kwargs)

    rt = FailingDeepRuntime(lambda p: answer_each(p, lambda n: judgment([ref(segs[0])]) if n == '已覆要点' else judgment()))
    with caplog.at_level(logging.WARNING, logger='sop.v07.worker'):
        res = review_coverage(
            runtime=rt, rules=rules, segments=segs, phase='final', through_seq=1,
            main_baseline=prior, phase_final=True, phase_seal=True,
        )
    assert res['omitted_rule_ids'] == ['r_deg']
    summary = rt.artifacts['final_conflict_recheck_summary']
    assert summary['degraded_point_count'] == 2
    assert {(d['rule_id'], d['point_name'], d['error_code']) for d in summary['degraded_points']} == {
        ('r_deg', '降级要点甲', 'MODEL_INVALID_OUTPUT'),
        ('r_deg', '降级要点乙', 'MODEL_INVALID_OUTPUT'),
    }
    assert any('degraded_count=2' in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# S9: Per-task concurrency gate on shared recheck pool prevents cross-meeting starvation
# ---------------------------------------------------------------------------


def test_s9_bounded_pool_prevents_large_meeting_starving_other_meetings():
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='test-shared') as shared:
        gate_a = _BoundedPool(shared, limit=2)
        gate_b = _BoundedPool(shared, limit=2)

        release_a = Event()
        a_started = Barrier(2, timeout=2.0)
        b_done = Event()
        a_active = [0]
        a_peak = [0]
        lock = Lock()

        def slow_a(idx: int) -> int:
            with lock:
                a_active[0] += 1
                a_peak[0] = max(a_peak[0], a_active[0])
            if idx < 2:
                a_started.wait()
            release_a.wait(timeout=3.0)
            with lock:
                a_active[0] -= 1
            return idx

        def fast_b() -> str:
            b_done.set()
            return 'ok-b'

        # Submit 6 tasks for Meeting A (capped at 2 in-flight on the 4-thread pool).
        futs_a = [gate_a.submit(slow_a, i) for i in range(6)]
        # Meeting B submits while Meeting A has 6 tasks queued -> MUST complete immediately without waiting for A!
        fut_b = gate_b.submit(fast_b)
        assert fut_b.result(timeout=2.0) == 'ok-b'
        assert b_done.is_set()

        release_a.set()
        assert [f.result(timeout=3.0) for f in futs_a] == list(range(6))
        assert a_peak[0] <= 2


# ---------------------------------------------------------------------------
# S10: Absorbed public supplement rounds emit terminal absorbed outbox event
# ---------------------------------------------------------------------------


def test_s10_absorbed_supplement_live_emits_terminal_outbox_event_while_main_live_stays_internal(tmp_path):
    app = api(tmp_path, main_review_min_segments=1, supplement_review_min_segments=1)
    service = app.state.service
    worker = Worker(service, replay_model)
    rule = {
        **deepcopy(RULE),
        'coverageMode': 'all',
        'recognitionPoints': [
            {'name': '核对岗位', 'description': '确认核对岗位'},
            {'name': '清点', 'description': '确认清点'},
        ],
    }

    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 's10-abs', [rule]).status_code == 201
        # Queue a MAIN_LIVE task then absorb it with MAIN_FINAL -> ZERO outbox event for MAIN_LIVE!
        assert ingest(client, 's10-abs', [], segments=[v08_source(1, '主会已确认核对岗位。')]).status_code == 200
        main_final = ingest(client, 's10-abs', [], final=True, batch='main-seal').json()
        with service.store.engine.connect() as conn:
            pre_events = conn.scalars(select(outbox.c.body)).all()
        assert pre_events == []
        assert worker.run_one()

        # Queue a public SUPPLEMENT live task then absorb it with SUPPLEMENT final -> MUST emit absorbed outbox event!
        supp_live = ingest(client, 's10-abs', [], phase='supplement', segments=[v08_source(1, '补录已清点。', 'supplement')]).json()
        live_tid = supp_live['review_task_id']
        assert live_tid is not None
        supp_final = ingest(client, 's10-abs', [], phase='supplement', final=True, batch='supp-seal').json()

        live_status = client.get(f'{BASE}/tasks/{live_tid}').json()
        assert live_status['status'] == 'failed'
        assert live_status['error_code'] == 'SUPERSEDED_BY_FINAL'
        assert live_status['retryable'] is False

        with service.store.engine.connect() as conn:
            events = list(conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all())
        assert [ev['event_type'] for ev in events] == ['main.final', 'supplement.live']
        assert events[1]['task'] == live_status
        assert events[1]['task']['task_id'] == live_tid
        assert events[1]['task']['status'] == 'failed'
        assert events[1]['task']['error_code'] == 'SUPERSEDED_BY_FINAL'
        assert events[1]['task']['retryable'] is False

        # Subsequent supplement final still completes normally.
        assert worker.run_one()
        assert client.get(f"{BASE}/tasks/{supp_final['review_task_id']}").json()['status'] == 'succeeded'


# ---------------------------------------------------------------------------
# S11 / SM-01: Sender 409 requires explicit success_codes + quarantine non-blocking
# ---------------------------------------------------------------------------


def test_s11_sender_409_confirmed_and_quarantine_non_blocking(tmp_path, caplog):
    app = api(tmp_path)
    worker = Worker(app.state.service, replay_model)
    store = app.state.service.store
    store.clock = lambda: 1000.0
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 's11-m1').status_code == 201
        assert ingest(client, 's11-m1', [], final=True, segments=[v08_source(1, '已核对岗位。')]).status_code == 200
        assert worker.run_one() and worker.run_one()  # Produces event_seq 1 (main.final) and 2 (minutes.final)

    seen_seqs: list[int] = []

    def receive(request):
        ev = json.loads(request.content)
        seen_seqs.append(ev['event_seq'])
        if ev['event_seq'] == 1:
            return httpx.Response(400)  # Permanent error -> quarantined
        return httpx.Response(409)      # Seq-gap / conflict -> quarantined by default!

    # 1) Default Sender MUST NOT silently confirm 409 (prevents silent loss on ordered receiver seq-gap)!
    with caplog.at_level(logging.INFO, logger='sop.v08.sender'):
        with httpx.Client(transport=httpx.MockTransport(receive)) as http:
            sender = Sender(store, http, 'https://receiver.test/results', 'outbound-tok')
            assert sender.once()  # event 1 -> quarantined
            assert sender.once()  # event 2 NOT blocked -> gets 409 -> quarantined (NOT confirmed)!
            assert not sender.once()

    assert seen_seqs == [1, 2]
    report = sender.status()
    assert report['quarantined'] == 2 and report['confirmed'] == 0 and report['pending'] == 0
    assert any('sender_skipping_quarantined_predecessor' in r.getMessage() for r in caplog.records)

    # 2) Explicit success_codes={200, 204, 409} treats 409 as idempotent ack on replay!
    assert sender.replay_meeting('s11-m1') == 2
    caplog.clear()
    with caplog.at_level(logging.INFO, logger='sop.v08.sender'):
        with httpx.Client(transport=httpx.MockTransport(receive)) as http:
            sender_409 = Sender(
                store, http, 'https://receiver.test/results', 'outbound-tok',
                success_codes={200, 204, 409},
            )
            assert sender_409.once()  # event 1 -> quarantined (400)
            assert sender_409.once()  # event 2 -> confirmed (409 in success_codes)
            assert not sender_409.once()

    report2 = sender_409.status()
    assert report2['quarantined'] == 1 and report2['confirmed'] == 1 and report2['pending'] == 0
    assert any('sender_delivered_duplicate' in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# S12: Queue.complete() MODEL_CONFIGURATION_CHANGED -> _rerun; Queue.fail() allow_deadline
# ---------------------------------------------------------------------------


def test_s12_queue_complete_config_changed_reruns_and_fail_honors_allow_deadline(tmp_path):
    app = api(tmp_path, v08_main_final_reruns=1, v08_main_final_rerun_delay_seconds=5)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    queue = Queue(app.state.service)

    with TestClient(app, headers=TOKEN) as client:
        # 1) complete() encountering MODEL_CONFIGURATION_CHANGED triggers _rerun with refreshed model binding!
        assert open_meeting(client, 's12-cfg').status_code == 201
        tid_cfg = ingest(client, 's12-cfg', [1], final=True).json()['review_task_id']
        claim = queue.claim('s12-cfg')
        app.state.settings.model_name = 'upgraded-model-v2'
        queue.complete(claim, {})
        with store.engine.connect() as conn:
            row = store.task(conn, tid_cfg)
            ev_count = len(conn.scalars(select(outbox.c.event_code).where(outbox.c.task_id == tid_cfg)).all())
        assert row['status'] == 'queued'
        assert row['plan']['model'] == 'upgraded-model-v2'
        assert [r['error_code'] for r in row['plan']['reruns']] == ['MODEL_CONFIGURATION_CHANGED']
        assert ev_count == 0

        # 2) fail() at exact deadline boundary settles/reruns immediately via allow_deadline=True (no LeaseLost)!
        assert open_meeting(client, 's12-dl').status_code == 201
        tid_dl = ingest(client, 's12-dl', [1], final=True).json()['review_task_id']
        claim_dl = queue.claim('s12-dl')
        # Advance clock past deadline so lease_until (capped at deadline) == now.
        clock[0] = claim_dl['started_at'] + claim_dl['plan']['deadline_seconds']
        queue.fail(claim_dl, 'TASK_DEADLINE', True)
        with store.engine.connect() as conn:
            row_dl = store.task(conn, tid_dl)
        assert row_dl['status'] == 'queued'
        assert [r['error_code'] for r in row_dl['plan']['reruns']] == ['TASK_DEADLINE']


# ---------------------------------------------------------------------------
# S13 (Q-A): Zero-new-endpoint MAIN_FINAL replay recovery
# ---------------------------------------------------------------------------


def test_s13_qa_main_final_replay_recovery_and_non_recovery_guards(tmp_path):
    app = api(tmp_path, v08_main_final_reruns=0)
    worker = Worker(app.state.service, replay_model)
    queue = worker.queue

    with TestClient(app, headers=TOKEN) as client:
        # Case 1: Retryable MAIN_FINAL failure -> replaying same final batch auto-recovers!
        assert open_meeting(client, 'qa-recover').status_code == 201
        seal_kwargs = dict(seqs=[], final=True, batch='main-final-1', segments=[v08_source(1, '已核对岗位。')])
        first_receipt = ingest(client, 'qa-recover', **seal_kwargs).json()
        old_tid = first_receipt['review_task_id']
        # While queued, replay stays duplicate.
        assert ingest(client, 'qa-recover', **seal_kwargs).json() == {**first_receipt, 'ack': 'duplicate'}

        # Fail with retryable=True -> replay enqueues fresh MAIN_FINAL task!
        claim = queue.claim('qa-recover')
        queue.fail(claim, 'MODEL_TIMEOUT', True)
        assert client.get(f'{BASE}/tasks/{old_tid}').json()['status'] == 'failed'

        recovered = ingest(client, 'qa-recover', **seal_kwargs).json()
        new_tid = recovered['review_task_id']
        assert recovered['ack'] == 'accepted'
        assert new_tid != old_tid
        assert recovered['review_state'] == 'queued'
        assert recovered['through_seq'] == 1 and recovered['is_final'] is True

        # Replay while new task is queued -> duplicate pointing to new_tid!
        dup_while_queued = ingest(client, 'qa-recover', **seal_kwargs).json()
        assert dup_while_queued['ack'] == 'duplicate' and dup_while_queued['review_task_id'] == new_tid

        # Worker executes new MAIN_FINAL -> succeeds and proceeds to minutes!
        assert worker.run_one()
        assert client.get(f'{BASE}/tasks/{new_tid}').json()['status'] == 'succeeded'
        # After success (main_baseline set), replay stays duplicate!
        dup_after_ok = ingest(client, 'qa-recover', **seal_kwargs).json()
        assert dup_after_ok['ack'] == 'duplicate' and dup_after_ok['review_task_id'] == new_tid

        # Case 2: Empty closeout retry batch with new batch_id also recovers after retryable failure.
        assert open_meeting(client, 'qa-empty-retry').status_code == 201
        r_empty = ingest(client, 'qa-empty-retry', [], final=True, batch='seal-1', segments=[v08_source(1, '已核对岗位。')]).json()
        queue.fail(queue.claim('qa-empty-retry'), 'MODEL_UNAVAILABLE', True)
        r_retry = ingest(client, 'qa-empty-retry', [], final=True, batch='seal-2', segments=[]).json()
        assert r_retry['ack'] == 'accepted' and r_retry['review_task_id'] != r_empty['review_task_id']

        # Case 3: Non-retryable MAIN_FINAL failure -> replay MUST stay duplicate (no new task)!
        assert open_meeting(client, 'qa-nonretry').status_code == 201
        nr_kwargs = dict(seqs=[1], final=True, batch='nr-seal')
        nr_receipt = ingest(client, 'qa-nonretry', **nr_kwargs).json()
        queue.fail(queue.claim('qa-nonretry'), 'MODEL_CONTEXT_LIMIT', False)
        assert ingest(client, 'qa-nonretry', **nr_kwargs).json() == {**nr_receipt, 'ack': 'duplicate'}
        assert queue.claim('qa-nonretry') is None


# ---------------------------------------------------------------------------
# P9 + minutes_soft_budget wiring on TaskRuntime
# ---------------------------------------------------------------------------


def test_p9_runtime_removed_retry_invalid_output_and_wires_minutes_soft_budget():
    assert 'retry_invalid_output' not in inspect.signature(TaskRuntime.call).parameters

    claim = {
        'id': 't1', 'meeting_id': 'm1', 'clock_monotonic': monotonic(),
        'claimed_at': 0.0, 'started_at': 0.0,
        'plan': {'limits': {'context': 10000, 'output': 256, 'calls': 10, 'tokens': None, 'retries': 0, 'timeout': 5},
                 'deadline_seconds': 30.0},
    }
    rt = TaskRuntime(None, claim, None, None, minutes_soft_budget=35)
    assert rt.minutes_soft_budget == 35
    derived = _derive_runtime(rt, Event())
    assert derived.minutes_soft_budget == 35


# ===========================================================================
# Fix Round 1 Regression Tests (SM-01, SM-02, SM-08, SM-09, SM-10, SM-12, SM-13)
# ===========================================================================


def test_sm01_end_to_end_superseded_supplement_live_validates_openapi_and_delivers_to_v08_receiver(tmp_path):
    """End-to-end SM-01: Draft202012Validator + real evals/sop_review/v08_receiver.py on full 4-event supplement meeting."""
    from pathlib import Path
    import sqlite3
    from jsonschema import Draft202012Validator, FormatChecker
    from evals.sop_review.v08_receiver import create_isolated_app

    spec_path = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'sop_review' / 'openapi.json'
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    event_schema = spec['paths']['/api/v1/sop-provider/task-results']['post']['requestBody'][
        'content']['application/json']['schema']
    validator = Draft202012Validator(
        {**event_schema, 'components': spec['components']},
        format_checker=FormatChecker(formats=('date', 'date-time')),
    )

    app = api(tmp_path, main_review_min_segments=1, supplement_review_min_segments=1)
    service = app.state.service
    worker = Worker(service, replay_model)
    rule = {
        **deepcopy(RULE),
        'coverageMode': 'all',
        'recognitionPoints': [
            {'name': '核对岗位', 'description': '确认核对岗位'},
            {'name': '清点', 'description': '确认清点'},
        ],
    }

    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'sm01-e2e', [rule]).status_code == 201
        assert ingest(client, 'sm01-e2e', [], final=True, batch='m-seal', segments=[v08_source(1, '主会已核对岗位。')]).status_code == 200
        assert worker.run_one()  # seq=1: main.final

        supp_live = ingest(
            client, 'sm01-e2e', [], phase='supplement', batch='s-live',
            segments=[v08_source(1, '补录已清点。', 'supplement')],
        ).json()
        assert supp_live['review_task_id'] is not None
        assert ingest(client, 'sm01-e2e', [], phase='supplement', final=True, batch='s-seal').status_code == 200
        assert worker.run_one()  # seq=3: supplement.final (seq=2 was superseded supplement.live)
        assert worker.run_one()  # seq=4: minutes.final

        with service.store.engine.connect() as conn:
            events = list(conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all())
        assert [ev['event_type'] for ev in events] == ['main.final', 'supplement.live', 'supplement.final', 'minutes.final']
        assert [ev['event_seq'] for ev in events] == [1, 2, 3, 4]
        for ev in events:
            assert validator.is_valid(ev), list(validator.iter_errors(ev))
        assert events[1]['task']['status'] == 'failed'
        assert events[1]['task']['error_code'] == 'SUPERSEDED_BY_FINAL'
        assert events[1]['task']['retryable'] is False
        assert events[1]['task'] == client.get(f"{BASE}/tasks/{supp_live['review_task_id']}").json()

    # Deliver all 4 events via real Sender to real isolated v08_receiver (Draft202012Validator + strict seq order)!
    inbox_db = tmp_path / 'receiver_inbox.sqlite3'
    receiver_app = create_isolated_app(inbox_db, 'receiver-secret')
    statuses: list[tuple[int, int]] = []

    with TestClient(receiver_app) as rclient:
        def dispatch(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            resp = rclient.post(
                request.url.path,
                content=request.content,
                headers=dict(request.headers),
            )
            statuses.append((body['event_seq'], resp.status_code))
            return httpx.Response(resp.status_code, content=resp.content, headers=dict(resp.headers))

        with httpx.Client(transport=httpx.MockTransport(dispatch)) as http:
            sender = Sender(service.store, http, 'https://receiver.test/api/v1/sop-provider/task-results', 'receiver-secret')
            while sender.once():
                pass
            report = sender.status()

    assert statuses == [(1, 204), (2, 204), (3, 204), (4, 204)]
    assert report['confirmed'] == 4 and report['quarantined'] == 0 and report['pending'] == 0
    with sqlite3.connect(inbox_db) as db:
        stored = db.execute('SELECT seq FROM events WHERE meeting=? ORDER BY seq', ('sm01-e2e',)).fetchall()
        proj = db.execute('SELECT priority, seq FROM projection WHERE meeting=?', ('sm01-e2e',)).fetchone()
    assert [row[0] for row in stored] == [1, 2, 3, 4]
    assert proj == (4, 4)


@pytest.mark.parametrize(
    'phrase',
    [
        '提醒旅客不要在客舱使用充电宝。',
        '提醒大家注意轮椅旅客和无陪儿童。',
        '过站时间紧，注意快速清舱。',
        '看到锂电池冒烟立刻用水降温。',
        '开始酒测，大家都吹一下。',
        '下面说一下目标关门时间，十一点零五。',
        '现在开始党员亮身份，我是党员。',
        '然后说一下今天有中度颠簸，暂停热饮。',
        '接着说一下充电宝不准在机上充电。',
    ],
)
def test_sm02_real_aviation_sentences_are_not_pure_transitions(phrase):
    assert not _is_pure_transition_quote(phrase), phrase


@pytest.mark.parametrize(
    'phrase',
    [
        '接下来转入锂电池部分',
        '下面看一下颠簸',
        '接下来看一下安全风险。',
        '下面转入客舱安全部分。',
        '好，下面我们说一下锂电池。',
        '然后进入下一个话题。',
        '下一个话题',
        '那么讲一下07综合研判。',
        '顺便提一下颠簸。',
        '下面看一下锂电池防控要求。',
    ],
)
def test_sm02_genuine_pure_transitions_are_still_caught(phrase):
    assert _is_pure_transition_quote(phrase), phrase


@pytest.mark.parametrize(
    'short_confirm',
    [
        '酒测都过了',
        '都签到了',
        '指针在绿区',
        '十点半关门',
        '两声呼唤铃',
        '我是党员',
        '都带齐了',
    ],
)
def test_sm02_valid_short_confirmations_do_not_trigger_short_evidence(short_confirm):
    assert _weak_coverage_issue([
        {'phase': 'main', 'segment_id': 'm-1', 'seq': 1, 'quote': short_confirm},
    ]) is None


@pytest.mark.parametrize('fail_code', ['MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT', 'INVALID_EVIDENCE'])
def test_sm08_weak_repair_failure_falls_back_instead_of_crashing_group(fail_code, monkeypatch):
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda _d, _c=None: False)

    segs = [
        sop_segment(1, '好，下面我们说一下客舱颠簸。'),
        sop_segment(2, '大家注意安全'),
        sop_segment(3, '一号位已核对确认舱门滑梯预位状态完好。'),
    ]
    rules = [
        sop_rule('r_trans', ['颠簸处置']),
        sop_rule('r_short', ['安全提醒']),
        sop_rule('r_door', ['舱门预位']),
    ]

    def answer(payload):
        if payload['operation'] == 'scan':
            def pick(name):
                if name == '颠簸处置':
                    return judgment([ref(segs[0])])
                if name == '安全提醒':
                    return judgment([ref(segs[1])])
                return judgment([ref(segs[2])])
            return answer_each(payload, pick)
        if fail_code == 'INVALID_EVIDENCE':
            return answer_each(payload, lambda _: judgment([{'phase': 'main', 'seq': 1, 'quote': '不存在的伪造引文'}]))
        raise ExecutionError(fail_code, retryable=True)

    res = review(runtime=ModelDouble(answer), rules=rules, segments=segs, phase='main', through_seq=3)
    by_id = {row['rule_id']: row for row in res['rules']}
    # Pure transition weak repair failed -> falls back to downgraded uncovered!
    assert by_id['r_trans']['status'] == 'uncovered'
    # Short evidence weak repair failed -> falls back to validated_row (covered), never crashes the group!
    assert by_id['r_short']['status'] == 'covered'
    # Unrelated valid point in the same group survives untouched!
    assert by_id['r_door']['status'] == 'covered'


def test_sm09_scan_plan_topology_is_invariant_across_retry_generation():
    from preflight_ai.modules.sop_review.v07_review import _scan_plan, _scan_request

    segs = [
        sop_segment(1, '甲' * 120),
        sop_segment(2, '乙' * 120),
    ]
    rules = [sop_rule('r1', ['要点一', '要点二'], mode='all')]

    # Pick a tight byte limit sitting right between gen 0 prompt size and gen 1 prompt size!
    p0, pay0 = _scan_request('main', rules, segs, retry_generation=0)
    p1, pay1 = _scan_request('main', rules, segs, retry_generation=1)
    size0 = len(json.dumps({'p': p0, 'pay': pay0}, ensure_ascii=False).encode('utf-8'))
    size1 = len(json.dumps({'p': p1, 'pay': pay1}, ensure_ascii=False).encode('utf-8'))
    assert size1 > size0
    boundary_limit = (size0 + size1) // 2

    class ByteBoundRuntime(ModelDouble):
        def fits(self, prompt, payload, schema):
            return len(json.dumps({'p': prompt, 'pay': payload}, ensure_ascii=False).encode('utf-8')) <= boundary_limit

    rt = ByteBoundRuntime(lambda p: answer_each(p, lambda _: judgment([], explanation='未涉及。')))
    plan_gen0 = list(_scan_plan(rt, 'main', segs, rules, retry_generation=0))
    plan_gen1 = list(_scan_plan(rt, 'main', segs, rules, retry_generation=1))
    assert [(len(g), len(w)) for g, w in plan_gen0] == [(len(g), len(w)) for g, w in plan_gen1]

    # End-to-end: gen 0 runs and caches artifacts; gen 1 reuses them without window_count mismatch!
    res0 = review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=2, retry_generation=0)
    res1 = review(runtime=rt, rules=rules, segments=segs, phase='main', through_seq=2, retry_generation=1)
    assert res0 == res1


def test_sm10_model_configuration_changed_rerun_purges_old_artifacts_and_cache(tmp_path):
    from preflight_ai.platform.sop_v07_store import artifacts

    app = api(tmp_path, v08_main_final_reruns=1, v08_main_final_rerun_delay_seconds=1)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    queue = Queue(app.state.service)

    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'sm10-m1').status_code == 201
        tid1 = ingest(client, 'sm10-m1', [1], final=True).json()['review_task_id']
        assert open_meeting(client, 'sm10-m2').status_code == 201
        tid2 = ingest(client, 'sm10-m2', [1], final=True).json()['review_task_id']

        claim1 = queue.claim('sm10-m1')
        claim2 = queue.claim('sm10-m2')
        store.save_artifact(claim1, 'stale-key', {'model': 'old-v1'})
        store.save_artifact(claim2, 'other-key', {'model': 'keep-me'})
        assert store.artifact(claim1, 'stale-key') == {'model': 'old-v1'}
        assert any(k[0] == tid1 and k[-1] == 'stale-key' for k in store._artifact_cache)

        app.state.settings.model_name = 'upgraded-model-v2'
        queue.complete(claim1, {'stale': True})

        # Old model artifacts for tid1 MUST be purged from both DB and in-memory _artifact_cache!
        with store.engine.connect() as conn:
            t1_rows = conn.scalars(select(artifacts.c.work_key).where(artifacts.c.task_id == tid1)).all()
            t2_rows = conn.scalars(select(artifacts.c.work_key).where(artifacts.c.task_id == tid2)).all()
        assert t1_rows == []
        assert t2_rows == ['other-key']
        assert all(k[0] != tid1 for k in store._artifact_cache)
        assert store.artifact(claim2, 'other-key') == {'model': 'keep-me'}


def test_sm12_bounded_pool_handles_concurrent_cancel_during_shutdown():
    """SM-12: _BoundedPool._dispatch_locked must not raise InvalidStateError or strand _pending on cancel+shutdown."""
    started = Event()
    release = Event()

    def blocker():
        started.set()
        release.wait(5)
        return 'ok'

    raw = ThreadPoolExecutor(max_workers=2)
    bp = _BoundedPool(raw, limit=1)
    f0 = bp.submit(blocker)
    assert started.wait(2)

    f1 = bp.submit(lambda: 'v1')
    f2 = bp.submit(lambda: 'v2')

    # Inject a pool.submit wrapper that cancels f1 right before raising RuntimeError (reproducing exact race)!
    real_submit = raw.submit

    class RacePool:
        def submit(self, fn, outer, *rest):
            if outer is f1:
                outer.cancel()
                raise RuntimeError('cannot schedule new futures after shutdown')
            raise RuntimeError('cannot schedule new futures after shutdown')

    bp._pool = RacePool()
    release.set()
    assert f0.result(timeout=2) == 'ok'

    # Both pending futures MUST be drained cleanly: f1 cancelled, f2 receives RuntimeError (NOT stranded)!
    assert f1.cancelled()
    with pytest.raises(RuntimeError, match='shutdown'):
        f2.result(timeout=2)
    assert len(bp._pending) == 0
    raw.shutdown(wait=True)


def test_sm13_docs_and_openapi_consistency():
    from pathlib import Path
    from jsonschema import Draft202012Validator, FormatChecker

    docs_dir = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'sop_review'
    spec = json.loads((docs_dir / 'openapi.json').read_text(encoding='utf-8'))

    # 1) MAIN_FINAL doc wording aligned with 120s / 1 rerun across api.md & openapi.json
    api_md = (docs_dir / 'api.md').read_text(encoding='utf-8')
    assert '0 次内部重跑' not in api_md
    assert '主会末检不内部重跑' not in spec['paths']['/api/v1/sop/tasks/{task_id}']['get']['description']
    assert '主会末检不进行内部重跑' not in spec['components']['schemas']['TaskInProgress']['properties']['status']['description']

    # 2) MinutesDocument declares optional summary property and validates with & without summary
    minutes_schema = spec['components']['schemas']['MinutesDocument']
    assert 'summary' in minutes_schema['properties']
    assert 'summary' not in minutes_schema['required']
    val = Draft202012Validator(
        {**minutes_schema, 'components': spec['components']},
        format_checker=FormatChecker(formats=('date', 'date-time')),
    )
    sample_doc = {
        'title': 'CZ3003 航前协作会议纪要',
        'generated_at': '2026-12-09T09:00:00Z',
        'meeting_info': {'flight_no': 'CZ3003', 'flight_date': '2026-12-09', 'supplement_used': False},
        'sections': [],
        'supplement_sections': [],
    }
    assert val.is_valid(sample_doc)
    assert val.is_valid({
        **sample_doc,
        'summary': {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['sop-base-07']},
    })

    # 3) No stale status="absorbed" claims for public supplement.live events in acceptance/receiver/design docs
    for fname in ('acceptance.md', 'backend-result-receiver.md', 'design.md'):
        text = (docs_dir / fname).read_text(encoding='utf-8')
        assert 'SUPERSEDED_BY_FINAL' in text, fname
        assert 'status="absorbed"' not in text, fname

    # 4) SM2-05: TaskAccepted.status & TaskFailed.retryable have no stale MAIN_FINAL rerun/replay wording
    assert '主会末检不进行内部重跑' not in spec['components']['schemas']['TaskAccepted']['properties']['status']['description']
    assert '重放最终批只复用原收稿回执' not in spec['components']['schemas']['TaskFailed']['properties']['retryable']['description']


# ===========================================================================
# Review Round 2 regressions (SM2-03, SM2-04, SM2-05)
# ===========================================================================


@pytest.mark.parametrize(
    'phrase',
    [
        '开始检查应急设备。',
        '开始核对旅客人数。',
        '开始检查救生衣。',
        '开始做手提行李管控。',
        '到了平飞就发餐。',
        '到了巡航阶段开始发餐。',
        '到了高度后开始服务。',
        '到了落地前做检查。',
        '接下来开始安全检查。',
    ],
)
def test_sm2_03_substantive_action_phrases_are_not_pure_transitions(phrase):
    assert not _is_pure_transition_quote(phrase), phrase


@pytest.mark.parametrize(
    'phrase',
    [
        '接下来看下一个议题。',
        '下面看下一项。',
        '下面开始下一个话题。',
        '好，到了下一个议题。',
        '接下来开始说一下锂电池。',
    ],
)
def test_sm2_03_topic_transitions_with_kan_kaishi_daole_are_caught(phrase):
    assert _is_pure_transition_quote(phrase), phrase


def test_sm2_04_supplement_live_uses_fast_heartbeat_and_cancels_promptly(tmp_path):
    """SM2-04: Non-final supplement.live uses fast 1.5s heartbeat (just like MAIN_LIVE), while final keeps lease/3."""
    from types import SimpleNamespace
    from preflight_ai.app.v07_worker import Worker
    from preflight_ai.platform.sop_v07_store import LeaseLost

    periods: list[float] = []

    class _FakeStore:
        def __init__(self, fail_renew: bool = False):
            self.fail_renew = fail_renew
            self.calls = 0

        def renew(self, _claim, _lease):
            self.calls += 1
            if self.fail_renew:
                raise LeaseLost

    settings = SimpleNamespace(v07_lease_seconds=60.0)
    worker = Worker.__new__(Worker)
    worker.settings = settings
    worker.store = _FakeStore(fail_renew=True)

    # Intercept Event.wait to record exact base_period without sleeping 20s!
    from preflight_ai.app import v07_worker as worker_mod

    orig_event = worker_mod.Event

    class _RecordingEvent:
        def __init__(self):
            self._ev = orig_event()
            self._first = True

        def wait(self, timeout=None):
            if self._first:
                periods.append(float(timeout))
                self._first = False
                return False  # Trigger one renew() cycle immediately.
            return True

        def set(self):
            self._ev.set()

        def is_set(self):
            return self._ev.is_set()

    worker_mod.Event = _RecordingEvent
    try:
        cancel_sup_live = Event()
        with worker.heartbeat({'id': 't-sup-live', 'kind': 'supplement_coverage', 'phase_final': 0}, cancel_event=cancel_sup_live):
            assert cancel_sup_live.wait(2.0), 'superseded supplement.live should set cancel_event on LeaseLost'

        cancel_main_live = Event()
        with worker.heartbeat({'id': 't-main-live', 'kind': 'main_coverage', 'phase_final': 0}, cancel_event=cancel_main_live):
            assert cancel_main_live.wait(2.0)

        cancel_sup_final = Event()
        with worker.heartbeat({'id': 't-sup-final', 'kind': 'supplement_coverage', 'phase_final': 1}, cancel_event=cancel_sup_final):
            assert cancel_sup_final.wait(2.0)
    finally:
        worker_mod.Event = orig_event

    assert periods == [1.5, 1.5, 20.0]


def test_sm2_05_artifact_cache_isolates_model_binding_and_deep_verify_uses_reserve_gen(tmp_path):
    """SM2-05: _artifact_cache keys include model/binding signature; _deep_verify_uncovered fits_group uses reserve gen."""
    from preflight_ai.app.v07_worker import _deep_verify_uncovered
    from preflight_ai.modules.sop_review.v07_review import _PLAN_RETRY_RESERVE_GENERATION

    app = api(tmp_path)
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]
    queue = Queue(app.state.service)

    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'sm205-m').status_code == 201
        ingest(client, 'sm205-m', [1], final=True)
        claim = queue.claim('sm205-m')
        assert claim is not None
        store.save_artifact(claim, 'work-k', {'v': 1})
        assert store.artifact(claim, 'work-k') == {'v': 1}

        # Simulate another worker process having purged DB artifacts & re-claimed under a new model binding:
        # this process's in-memory _artifact_cache still has the old entry, so the new binding signature MUST NOT hit it!
        from sqlalchemy import delete
        from preflight_ai.platform.sop_v07_store import artifacts as art_table
        with store.engine.begin() as conn:
            conn.execute(delete(art_table).where(art_table.c.task_id == claim['id']))
        new_claim = {
            **claim,
            'plan': {**claim['plan'], 'model': 'new-model-v2', 'model_binding': {'backend': 'hiagent_workflow'}},
        }
        assert store.artifact(new_claim, 'work-k') is None

    # Verify _deep_verify_uncovered passes _PLAN_RETRY_RESERVE_GENERATION in fits_group!
    seen_fit_prompts: list[str] = []
    segs = [sop_segment(1, '一号位已核对滑梯预位状态。')]
    rules = [sop_rule('r1', ['滑梯预位'])]
    index = {('main', segs[0]['segment_id'], 1): segs[0]}

    class _SpyRuntime(ModelDouble):
        def fits(self, prompt, payload, schema):
            seen_fit_prompts.append(prompt)
            return super().fits(prompt, payload, schema)

    rt = _SpyRuntime(lambda payload: answer_each(payload, lambda _: judgment([ref(segs[0])])))
    _deep_verify_uncovered(rt, 'dv-k', rules, segs, index, None, retry_generation=0)
    assert seen_fit_prompts
    assert f'第 {_PLAN_RETRY_RESERVE_GENERATION} 次重审' in seen_fit_prompts[0]


# ===========================================================================
# Review Round 3 regression (R3-P2-1)
# ===========================================================================


def test_r3_p2_1_transition_regex_linear_no_redos_and_exact_equivalence():
    """R3-P2-1: _TRANSITION_ONLY_RE eliminates O(2^N) backtracking while staying 100% language-equivalent."""
    from time import perf_counter

    # Adversarial repeating prefix inputs that previously caused exponential ReDoS MUST finish in < 10ms.
    for adversarial in (
        '下面我们，' * 30 + 'X',
        '接下来我们' * 30 + 'X',
        '下面我们' * 50 + 'X',
        '接下来我们，' * 50 + 'X',
    ):
        t0 = perf_counter()
        assert not _is_pure_transition_quote(adversarial)
        elapsed_ms = (perf_counter() - t0) * 1000.0
        assert elapsed_ms < 10.0, f'ReDoS regression on len={len(adversarial)}: {elapsed_ms:.2f}ms'

    # Transition phrases with 下面我们 / 接下来我们 stay 100% caught.
    for phrase in (
        '下面我们说一下锂电池。',
        '接下来我们看一下安全风险。',
        '好，下面我们说一下客舱颠簸。',
        '下面，我们转入下一项。',
        '接下来看下一个议题。',
        '下面看下一项。',
        '下面开始下一个话题。',
        '接下来开始说一下锂电池。',
    ):
        assert _is_pure_transition_quote(phrase), phrase

    # Substantive phrases stay 100% preserved.
    for phrase in (
        '下面我们已确认3号门滑梯预位，双人交叉检查完好。',
        '接下来我们看一下今天的中度颠簸预报，预计10点有中度颠簸，立即停止热饮服务。',
        '开始检查应急设备。',
        '到了平飞就发餐。',
        '没问题',
    ):
        assert not _is_pure_transition_quote(phrase), phrase

