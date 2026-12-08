"""Pure-mock fault-injection tests for v1.2.0 SOP, model probe, minutes, and risk retries."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from threading import Event
from time import monotonic

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from preflight_ai.app.v07_worker import Worker
from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest, RiskModelOutput
from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from preflight_ai.modules.risk_interpretation import RiskInterpretationService, RiskServiceError
from preflight_ai.modules.sop_review.v07_review import ReviewError, review
from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final
from preflight_ai.platform.config import Settings
from preflight_ai.platform.dify_model import PROBE_METHOD as DIFY_PROBE_METHOD, DifyStructuredModel
from preflight_ai.platform.hiagent_model import PROBE_METHOD as HIAGENT_PROBE_METHOD, HiAgentStructuredModel
from preflight_ai.platform.sop_v07_model import (
    ExecutionError,
    ProbeResult,
    StructuredModel,
    TransportError,
)
from preflight_ai.platform.sop_v07_runtime import TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost, outbox
from test_dify_model import configured as dify_configured, envelope as dify_envelope, gateway as dify_gateway
from test_hiagent_model import PROBE_JSON as HIAGENT_PROBE_JSON, _settings as hiagent_settings
from test_risk_interpretation_module import (
    _sample_request_dict as risk_request_dict,
    _settings as risk_settings,
    _valid_output as risk_valid_output,
)
from test_sop_v07_minutes import Replay, data as minutes_data, paragraph, route_item, rule as minutes_rule, source as minutes_source
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref, rule as sop_rule, segment as sop_segment
from test_sop_v08_final_evidence import recheck_reply, wire
from test_sop_v08_runtime import BASE, RULE, TOKEN, api, ingest, open_meeting, replay_model, source as v08_source


class _NoopStore:
    def reserve_call(self, *_args):
        return None


class _OpenSlots:
    per_meeting = 1

    @contextmanager
    def take(self, _meeting_id, _remaining):
        yield


def _task_runtime(model, *, retries: int = 3, deadline: float = 30.0, cancel_event=None) -> TaskRuntime:
    limits = {'context': 500_000, 'output': 256, 'calls': 50, 'tokens': None, 'retries': retries, 'timeout': 5}
    claim = {
        'id': 'task-retry-test',
        'meeting_id': 'meeting-retry-test',
        'clock_monotonic': monotonic(),
        'claimed_at': 0.0,
        'started_at': 0.0,
        'plan': {'limits': limits, 'deadline_seconds': deadline},
    }
    return TaskRuntime(_NoopStore(), claim, _OpenSlots(), model, cancel_event=cancel_event)


# ---------------------------------------------------------------------------
# 1. Model gateway probe() / aprobe() exponential backoff & anti-amplification
# ---------------------------------------------------------------------------


def test_hiagent_probe_and_aprobe_retry_transient_and_invalid_output_without_call_amplification(monkeypatch):
    sync_sleeps: list[float] = []
    async_sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.retry.sleep_with_cancel', lambda d, _c=None: (sync_sleeps.append(d), False)[1])

    async def fake_asleep(d, _c=None):
        async_sleeps.append(d)
        return False

    monkeypatch.setattr('preflight_ai.platform.retry.asleep_with_cancel', fake_asleep)

    # Sync probe: 503 -> invalid output -> WorkflowError -> success on 4th attempt (3 retries)
    sync_attempts = [0]

    def sync_handler(_req: httpx.Request) -> httpx.Response:
        sync_attempts[0] += 1
        if sync_attempts[0] == 1:
            return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})
        if sync_attempts[0] == 2:
            return httpx.Response(200, json={'runId': 'p2', 'status': 'success', 'output': 'not-json'})
        if sync_attempts[0] == 3:
            return httpx.Response(200, json={'runId': 'p3', 'status': 'failed', 'error_code': 'WorkflowError'})
        return httpx.Response(200, json={'runId': 'p4', 'status': 'success', 'output': HIAGENT_PROBE_JSON})

    model = HiAgentStructuredModel(
        hiagent_settings('https://hiagent.example.test', hiagent_transport_mode='sync', v07_model_retries=3),
        http_client=httpx.Client(transport=httpx.MockTransport(sync_handler)),
    )
    try:
        assert model.probe(10.0) == HIAGENT_PROBE_METHOD
    finally:
        model.close()
    assert sync_attempts[0] == 4
    assert len(sync_sleeps) == 3

    # Lazy probe inside __call__() MUST NOT retry internally (prevents 4x4=16 amplification with TaskRuntime).
    lazy_attempts = [0]

    def lazy_fail_handler(_req: httpx.Request) -> httpx.Response:
        lazy_attempts[0] += 1
        return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})

    lazy_model = HiAgentStructuredModel(
        hiagent_settings('https://hiagent.example.test', hiagent_transport_mode='sync', v07_model_retries=3),
        http_client=httpx.Client(transport=httpx.MockTransport(lazy_fail_handler)),
    )
    try:
        with pytest.raises(TransportError):
            lazy_model('k', '判断', {}, ProbeResult, timeout=10.0, output_tokens=256)
    finally:
        lazy_model.close()
    assert lazy_attempts[0] == 1

    # Async aprobe(): fails 2 times -> succeeds on 3rd attempt
    async def _run_async():
        async_attempts = [0]

        async def async_handler(_req: httpx.Request) -> httpx.Response:
            async_attempts[0] += 1
            if async_attempts[0] == 1:
                return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})
            if async_attempts[0] == 2:
                return httpx.Response(200, json={'runId': 'a2', 'status': 'success', 'output': '{"wrong":1}'})
            return httpx.Response(200, json={'runId': 'a3', 'status': 'success', 'output': HIAGENT_PROBE_JSON})

        amodel = HiAgentStructuredModel(
            hiagent_settings('https://hiagent.example.test', hiagent_transport_mode='sync', v07_model_retries=3),
            async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(async_handler)),
        )
        try:
            assert await amodel.aprobe(10.0) == HIAGENT_PROBE_METHOD
        finally:
            await amodel.aclose()
        assert async_attempts[0] == 3
        assert len(async_sleeps) == 2

    asyncio.run(_run_async())


def test_openai_probe_and_aprobe_backoff_and_auto_method_switch(monkeypatch):
    sync_sleeps: list[float] = []
    async_sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.retry.sleep_with_cancel', lambda d, _c=None: (sync_sleeps.append(d), False)[1])

    async def fake_asleep(d, _c=None):
        async_sleeps.append(d)
        return False

    monkeypatch.setattr('preflight_ai.platform.retry.asleep_with_cancel', fake_asleep)

    # 1) Fixed method (json_mode): fails 2x (TransportError + MODEL_INVALID_OUTPUT) -> 3rd succeeds
    fixed_model = StructuredModel(Settings(_env_file=None, v07_model_structure='json_mode', v07_model_retries=3))
    fixed_calls: list[str] = []

    def fixed_invoke(method, *_args, **_kwargs):
        fixed_calls.append(method)
        if len(fixed_calls) == 1:
            raise TransportError('MODEL_UNAVAILABLE', status=503)
        if len(fixed_calls) == 2:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return ProbeResult(items=[{'status': 'ok', 'quote': '合成'}])

    monkeypatch.setattr(fixed_model, '_invoke', fixed_invoke)
    try:
        assert fixed_model.probe(10.0) == 'json_mode'
    finally:
        fixed_model.close()
    assert fixed_calls == ['json_mode', 'json_mode', 'json_mode']
    assert len(sync_sleeps) == 2

    # 2) Auto mode: MODEL_INVALID_OUTPUT on json_schema switches immediately without backoff;
    #    TransportError on function_calling retries with backoff and succeeds.
    sync_sleeps.clear()
    auto_model = StructuredModel(Settings(_env_file=None, v07_model_structure='auto', v07_model_retries=3))
    auto_calls: list[str] = []

    def auto_invoke(method, *_args, **_kwargs):
        auto_calls.append(method)
        if method == 'json_schema':
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        if method == 'function_calling' and auto_calls.count('function_calling') <= 2:
            raise TransportError('MODEL_TIMEOUT')
        return ProbeResult(items=[{'status': 'ok', 'quote': '合成'}])

    monkeypatch.setattr(auto_model, '_invoke', auto_invoke)
    try:
        assert auto_model.probe(10.0) == 'function_calling'
    finally:
        auto_model.close()
    assert auto_calls == ['json_schema', 'function_calling', 'function_calling', 'function_calling']
    assert len(sync_sleeps) == 2  # Only the 2 TransportError retries slept; json_schema switched immediately

    # 3) Lazy probe in __call__() does NOT retry internally (anti-amplification)
    lazy_model = StructuredModel(Settings(_env_file=None, v07_model_structure='json_mode', v07_model_retries=3))
    lazy_calls = [0]

    def lazy_invoke(*_args, **_kwargs):
        lazy_calls[0] += 1
        raise TransportError('MODEL_UNAVAILABLE', status=503)

    monkeypatch.setattr(lazy_model, '_invoke', lazy_invoke)
    try:
        with pytest.raises(TransportError):
            lazy_model('k', 'p', {}, ProbeResult, timeout=10.0, output_tokens=256)
    finally:
        lazy_model.close()
    assert lazy_calls[0] == 1

    # 4) Async aprobe() retries 2x and succeeds on 3rd
    async def _run_async():
        amodel = StructuredModel(Settings(_env_file=None, v07_model_structure='json_mode', v07_model_retries=3))
        acalls = [0]

        async def ainvoke(*_args, **_kwargs):
            acalls[0] += 1
            if acalls[0] <= 2:
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return ProbeResult(items=[{'status': 'ok', 'quote': '合成'}])

        monkeypatch.setattr(amodel, '_ainvoke', ainvoke)
        try:
            assert await amodel.aprobe(10.0) == 'json_mode'
        finally:
            await amodel.aclose()
        assert acalls[0] == 3
        assert len(async_sleeps) == 2

    asyncio.run(_run_async())


def test_dify_probe_retries_transient_and_invalid_output_but_not_config_changed_or_lazy_call(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.retry.sleep_with_cancel', lambda d, _c=None: (sleeps.append(d), False)[1])

    # Fails 2 times (503 + MODEL_INVALID_OUTPUT) -> 3rd attempt succeeds
    sent, http = dify_gateway(
        httpx.Response(503, text='unavailable'),
        dify_envelope(text='not-valid-json'),
        dify_envelope(),
    )
    model = DifyStructuredModel(dify_configured(v07_model_retries=3), http_client=http)
    try:
        assert model.probe(10.0) == DIFY_PROBE_METHOD
    finally:
        model.close()
    assert len([r for r in sent if r.method == 'POST']) == 3
    assert len(sleeps) == 2

    # MODEL_CONFIGURATION_CHANGED is NOT retried by probe
    sleeps.clear()
    sent_cfg, http_cfg = dify_gateway(dify_envelope(profile_id='wrong-profile'))
    cfg_model = DifyStructuredModel(dify_configured(v07_model_retries=3), http_client=http_cfg)
    try:
        with pytest.raises(ExecutionError) as err:
            cfg_model.probe(10.0)
        assert err.value.code == 'MODEL_CONFIGURATION_CHANGED'
    finally:
        cfg_model.close()
    assert len([r for r in sent_cfg if r.method == 'POST']) == 1
    assert sleeps == []

    # Lazy probe inside __call__() does NOT retry internally
    sent_lazy, http_lazy = dify_gateway(httpx.Response(503, text='down'))
    lazy_model = DifyStructuredModel(dify_configured(v07_model_retries=3), http_client=http_lazy)
    try:
        with pytest.raises(TransportError):
            lazy_model('k', 'p', {}, ProbeResult, timeout=10.0, output_tokens=256)
    finally:
        lazy_model.close()
    assert len([r for r in sent_lazy if r.method == 'POST']) == 1


# ---------------------------------------------------------------------------
# 2. TaskRuntime.call(): retry WorkflowError/ToolError, reject 4xx, opt-in invalid output
# ---------------------------------------------------------------------------


def test_task_runtime_call_retries_hiagent_workflow_error_and_respects_flags_and_cancel(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', slept.append)

    # 1) Retries ExecutionError('MODEL_REQUEST_REJECTED', retryable=True) (HiAgent WorkflowError/ToolError)
    wf_calls = [0]

    def wf_flaky(*_a, **_kw):
        wf_calls[0] += 1
        if wf_calls[0] <= 2:
            raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)
        return ProbeResult(items=[])

    rt = _task_runtime(wf_flaky, retries=3)
    assert rt.call('k-wf', 'p', {}, ProbeResult) == ProbeResult(items=[])
    assert wf_calls[0] == 3
    assert len(slept) == 2

    # 2) Never retries deterministic 4xx (retryable=False) or MODEL_CONFIGURATION_CHANGED
    for exc in (
        ExecutionError('MODEL_REQUEST_REJECTED', retryable=False),
        ExecutionError('MODEL_NOT_CONFIGURED', retryable=False),
        ExecutionError('MODEL_CONFIGURATION_CHANGED', retryable=True),
    ):
        slept.clear()
        calls = [0]

        def fail_once(*_a, _exc=exc, **_kw):
            calls[0] += 1
            raise _exc

        with pytest.raises(ExecutionError) as err:
            _task_runtime(fail_once, retries=3).call('k', 'p', {}, ProbeResult)
        assert err.value.code == exc.code
        assert calls[0] == 1
        assert slept == []

    # 3) MODEL_INVALID_OUTPUT: default retry_invalid_output=False does NOT retry; opt-in True retries
    slept.clear()
    inv_calls = [0]

    def invalid_twice(*_a, **_kw):
        inv_calls[0] += 1
        if inv_calls[0] <= 2:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return ProbeResult(items=[])

    with pytest.raises(ExecutionError) as err_default:
        _task_runtime(invalid_twice, retries=3).call('k-inv', 'p', {}, ProbeResult)
    assert err_default.value.code == 'MODEL_INVALID_OUTPUT'
    assert inv_calls[0] == 1

    inv_calls[0] = 0
    assert _task_runtime(invalid_twice, retries=3).call(
        'k-inv-optin', 'p', {}, ProbeResult, retry_invalid_output=True,
    ) == ProbeResult(items=[])
    assert inv_calls[0] == 3
    assert len(slept) == 2

    # 4) Cancel event aborts backoff sleep immediately with LeaseLost
    cancel_ev = Event()

    def cancel_during_backoff(*_a, **_kw):
        cancel_ev.set()
        raise TransportError('MODEL_UNAVAILABLE', status=503)

    with pytest.raises(LeaseLost):
        _task_runtime(cancel_during_backoff, retries=3, cancel_event=cancel_ev).call('k-c', 'p', {}, ProbeResult)


# ---------------------------------------------------------------------------
# 3. SOP review _findings(): 3 repairs with backoff, split-first, key isolation
# ---------------------------------------------------------------------------


def test_sop_review_findings_recovers_after_two_invalid_json_or_evidence_failures(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda d, _c=None: (sleeps.append(d), False)[1])

    class BudgetDouble(ModelDouble):
        def __init__(self, answer, *, rem: float = 30.0):
            super().__init__(answer)
            self._rem = rem
            self.cancel_event = None

        def remaining(self) -> float:
            return self._rem

    segs = [sop_segment(1, '装备和清单，均已核对确认。')]

    # Case A: Single point fails MODEL_INVALID_OUTPUT twice -> succeeds on 3rd attempt
    attempts_a = [0]

    def malformed_twice(payload):
        attempts_a[0] += 1
        if attempts_a[0] <= 2:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return answer_each(payload, lambda name: judgment([ref(segs[0], name)]))

    rt_a = BudgetDouble(malformed_twice)
    res_a = review(runtime=rt_a, rules=[sop_rule('r1', ['装备'])], segments=segs, phase='main', through_seq=1, phase_seal=True)
    assert res_a['coverage_rate'] == 1.0
    assert attempts_a[0] == 3
    assert len(sleeps) == 2
    assert any(':malformed:1:' in k for k, _ in rt_a.calls)
    assert any(':malformed:2:' in k for k, _ in rt_a.calls)

    # Case B: Single point fails INVALID_EVIDENCE twice -> succeeds on 3rd attempt
    sleeps.clear()
    attempts_b = [0]

    def bad_evidence_twice(payload):
        attempts_b[0] += 1
        if attempts_b[0] <= 2:
            return answer_each(payload, lambda _: judgment([ref(segs[0], '不存在的伪造引文')]))
        return answer_each(payload, lambda name: judgment([ref(segs[0], name)]))

    rt_b = BudgetDouble(bad_evidence_twice)
    res_b = review(runtime=rt_b, rules=[sop_rule('r1', ['装备'])], segments=segs, phase='main', through_seq=1, phase_seal=True)
    assert res_b['coverage_rate'] == 1.0
    assert attempts_b[0] == 3
    assert len(sleeps) == 2

    # Case C: Two points in one batch BOTH fail INVALID_EVIDENCE then MODEL_INVALID_OUTPUT on 1st repair -> no key collision
    sleeps.clear()
    per_point_repairs: dict[str, int] = {}

    def dual_point_repair(payload):
        pts = [pt['name'] for r in payload['rules'] for pt in r['recognitionPoints']]
        if payload['operation'] == 'scan':
            return answer_each(payload, lambda _: judgment([ref(segs[0], '伪造引文')]))
        name = pts[0]
        per_point_repairs[name] = per_point_repairs.get(name, 0) + 1
        if per_point_repairs[name] == 1:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        return answer_each(payload, lambda n: judgment([ref(segs[0], n)]))

    rt_c = BudgetDouble(dual_point_repair)
    res_c = review(
        runtime=rt_c,
        rules=[sop_rule('r1', ['装备', '清单'], mode='all')],
        segments=segs,
        phase='main',
        through_seq=1,
        phase_seal=True,
    )
    assert res_c['coverage_rate'] == 1.0
    assert per_point_repairs == {'装备': 2, '清单': 2}

    # Case D: Remaining budget < 1.0s stops repair immediately without sleeping
    sleeps.clear()
    low_budget_calls = [0]

    def always_bad(_payload):
        low_budget_calls[0] += 1
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    rt_d = BudgetDouble(always_bad, rem=0.3)
    with pytest.raises(ExecutionError) as err_d:
        review(runtime=rt_d, rules=[sop_rule('r1', ['装备'])], segments=segs, phase='main', through_seq=1, phase_seal=True)
    assert err_d.value.code == 'MODEL_INVALID_OUTPUT'
    assert low_budget_calls[0] == 1
    assert sleeps == []


# ---------------------------------------------------------------------------
# 4. v08_final_evidence._recheck_point(): up to 3 repairs with feedback & backoff
# ---------------------------------------------------------------------------


def test_final_evidence_recheck_recovers_on_third_attempt_with_backoff(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.modules.sop_review.v07_review.sleep_with_cancel', lambda d, _c=None: (sleeps.append(d), False)[1])

    class BudgetDouble(ModelDouble):
        cancel_event = None

        def __init__(self, answer, *, rem: float = 30.0):
            super().__init__(answer)
            self._rem = rem

        def remaining(self) -> float:
            return self._rem

    rules = [sop_rule('r', ['交接'])]
    parts = [sop_segment(1, '由值班员当面交接。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'交接': [old]})
    final = wire(rules, 'final', 1, {})

    calls = [0]

    def flaky_recheck(_payload):
        calls[0] += 1
        if calls[0] == 1:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        if calls[0] == 2:
            return recheck_reply('covered', [ref(parts[0], '伪造引文')])
        return recheck_reply('covered', [old], why='第3次复核确认逐字引文。')

    rt = BudgetDouble(flaky_recheck)
    reconciled, summary = reconcile_final(runtime=rt, rules=rules, segments=parts, prior=prior, final=final)
    assert reconciled['coverage_rate'] == 1.0
    assert calls[0] == 3
    assert len(sleeps) == 2
    assert [k.split(':point:', 1)[-1].split(':', 1)[-1] for k, _ in rt.calls] == ['model', 'repair', 'repair:2']
    assert summary['rechecked_points'][0]['resolved_status'] == 'covered'
    # Verify persisted memo artifact marks repair_used=True
    assert any(isinstance(v, dict) and v.get('repair_used') is True for v in rt.artifacts.values())


# ---------------------------------------------------------------------------
# 5. v07_queue._rerun(): V0.8 main_final_review rerun + artifact reuse
# ---------------------------------------------------------------------------


def test_v08_main_final_review_reruns_reusing_verified_artifacts_then_succeeds(tmp_path):
    app = api(
        tmp_path,
        sop_group_max_points=1,
        v08_main_final_reruns=1,
        v08_main_final_rerun_delay_seconds=5,
        v07_model_retries=0,
    )
    store = app.state.service.store
    clock = [1000.0]
    store.clock = lambda: clock[0]

    rule1 = deepcopy(RULE)
    rule2 = {
        **deepcopy(RULE),
        'id': 'r2',
        'name': '资料清点',
        'recognitionPoints': [{'name': '清点', 'description': '确认清点'}],
    }

    fail_r2_once = [True]
    scanned_rules: list[str] = []

    def flaky_main_model(key, prompt, payload, schema, **limits):
        if payload.get('operation') == 'scan':
            rid = payload['rules'][0]['id']
            scanned_rules.append(rid)
            if rid == 'r2' and fail_r2_once[0]:
                fail_r2_once[0] = False
                raise TransportError('MODEL_UNAVAILABLE', status=503)
        return replay_model(key, prompt, payload, schema, **limits)

    worker = Worker(app.state.service, flaky_main_model)
    with TestClient(app, headers=TOKEN) as client:
        assert open_meeting(client, 'main-rerun', [rule1, rule2]).status_code == 201
        receipt = ingest(
            client,
            'main-rerun',
            [],
            final=True,
            segments=[v08_source(1, '已核对岗位，已完成清点。')],
        ).json()
        task_id = receipt['review_task_id']

        # 1st attempt: r1 artifact persists, r2 fails -> task re-queued with 5s delay, NO failed outbox event!
        assert worker.run_one()
        with store.engine.connect() as conn:
            queued = store.task(conn, task_id)
            events_mid = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all()
        assert queued['status'] == 'queued'
        assert queued['ready_at'] == 1005.0
        assert len(queued['plan']['reruns']) == 1
        assert queued['plan']['reruns'][0]['error_code'] == 'MODEL_UNAVAILABLE'
        assert events_mid == []

        # Before delay elapses -> not claimable
        clock[0] += 4.0
        assert worker.queue.claim('main-rerun') is None

        # After 5s delay -> rerun executes, REUSES r1 artifact (only scans r2!), succeeds & publishes once!
        clock[0] += 1.0
        r1_calls_before = scanned_rules.count('r1')
        assert worker.run_one()
        assert scanned_rules.count('r1') == r1_calls_before  # Reused verified artifact!
        assert scanned_rules.count('r2') == 2

        terminal = client.get(f'{BASE}/tasks/{task_id}').json()
        assert terminal['status'] == 'succeeded'
        assert terminal['result']['coverage_rate'] == 1.0
        with store.engine.connect() as conn:
            events_final = conn.scalars(select(outbox.c.body).where(outbox.c.task_id == task_id)).all()
        assert len(events_final) == 1 and events_final[0]['event_type'] == 'main.final'


# ---------------------------------------------------------------------------
# 6. Meeting minutes _route_window() & _draft_window(): 3 retries + backoff + budget
# ---------------------------------------------------------------------------


def test_minutes_route_and_draft_recover_on_third_attempt_and_respect_budget(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.modules.meeting_minutes.v07.sleep_with_cancel', lambda d, _c=None: (sleeps.append(d), False)[1])

    class BudgetReplay(Replay):
        cancel_event = None

        def __init__(self, respond, *, rem: float = 30.0):
            super().__init__(respond)
            self._rem = rem

        def remaining(self) -> float:
            return self._rem

    s1 = minutes_source('main', 1, '已明确舱门双人核对要求。')
    work = minutes_data([minutes_rule('door', '舱门核对')], [s1], claims={('door', '确认'): [s1]}, origins={'door': 'main'})

    route_attempts = [0]
    draft_attempts = [0]

    def flaky_minutes(key, payload):
        if payload['operation'] == 'minutes_route':
            route_attempts[0] += 1
            if route_attempts[0] == 1:
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            if route_attempts[0] == 2:
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
            return {'routes': [route_item('door', main_seqs=[1])]}
        draft_attempts[0] += 1
        if draft_attempts[0] == 1:
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        if draft_attempts[0] == 2:
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
        return {'blocks': [paragraph(s1, '会上明确舱门双人核对要求。')]}

    replay = BudgetReplay(flaky_minutes)
    doc = generate(runtime=replay, **work)
    assert doc['sections'][0]['topics'][0]['rule_id'] == 'door'
    assert route_attempts[0] == 3
    assert draft_attempts[0] == 3
    assert len(sleeps) == 4  # 2 route retries + 2 draft retries
    assert [k for k, _ in replay.calls if '/route/' in k] == [
        'minutes/v09/route/0/0',
        'minutes/v09/route/0/0/retry',
        'minutes/v09/route/0/0/retry:2',
    ]
    assert [k for k, _ in replay.calls if '/draft' in k] == [
        'minutes/v09/draft/0',
        'minutes/v09/draft-retry/0',
        'minutes/v09/draft-retry/0:2',
    ]

    # Budget < 2.0s aborts route retry immediately without sleeping
    sleeps.clear()
    low_calls = [0]

    def low_budget_fail(_key, _payload):
        low_calls[0] += 1
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    with pytest.raises(MinutesError) as err:
        generate(runtime=BudgetReplay(low_budget_fail, rem=1.0), **work)
    assert err.value.code == 'MODEL_INVALID_OUTPUT'
    assert low_calls[0] == 1
    assert sleeps == []


# ---------------------------------------------------------------------------
# 7. AI Risk Interpretation: 2x TransportError + 1x anti-hallucination -> 4th succeeds;
#    zero amplification on MODEL_INVALID_OUTPUT; strict budget guard
# ---------------------------------------------------------------------------


def test_risk_service_combined_transport_and_validation_retries_without_amplification(monkeypatch):
    sleeps: list[float] = []

    async def fake_asleep(delay: float, _cancel=None) -> bool:
        sleeps.append(delay)
        return False

    monkeypatch.setattr('preflight_ai.platform.retry.asleep_with_cancel', fake_asleep)
    monkeypatch.setattr('preflight_ai.modules.risk_interpretation.service.asleep_with_cancel', fake_asleep)

    req = RiskInterpretRequest.model_validate(risk_request_dict(with_knowledge=True))

    # 1) 2x TransportError + 1x anti-hallucination violation -> 4th call succeeds!
    calls: list[dict] = []

    async def combined_flaky_ainvoke(key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        calls.append({'idx': len(calls) + 1, 'has_violations': 'violations' in payload})
        if len(calls) == 1:
            raise TransportError('MODEL_UNAVAILABLE', status=503)
        if len(calls) == 2:
            raise TransportError('MODEL_TIMEOUT')
        if len(calls) == 3:
            # Returns hallucinated seat 51A -> fails validator -> triggers REPAIR_PROMPT
            return RiskModelOutput(
                risk_summary='AT9 负责 R2 门且 51A 旅客存在风险。',
                briefing_points=['核对 R2 门。'],
                references=[],
            )
        return risk_valid_output(with_knowledge=True)

    class _AsyncModel:
        async def ainvoke(self, *args, **kwargs):
            return await combined_flaky_ainvoke(*args, **kwargs)

    svc = RiskInterpretationService(
        risk_settings(risk_interpretation_model_retries=3, risk_interpretation_validation_retries=3),
        model=_AsyncModel(),
    )
    resp = asyncio.run(svc.interpret(req))
    assert resp.rule_id == 'rule-door-collab'
    assert len(calls) == 4
    assert calls[0]['has_violations'] is False
    assert calls[1]['has_violations'] is False
    assert calls[2]['has_violations'] is False
    assert calls[3]['has_violations'] is True
    assert len(sleeps) == 3  # 2 transport backoffs + 1 repair backoff

    # 2) Anti-amplification: MODEL_INVALID_OUTPUT must NOT be retried inside _invoke_model!
    #    With model_retries=3 and validation_retries=3, total calls must be 4 (1 + 3), NOT 16!
    sleeps.clear()
    invalid_calls = [0]

    class _AlwaysInvalidAsyncModel:
        async def ainvoke(self, *_a, **_kw):
            invalid_calls[0] += 1
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    svc_inv = RiskInterpretationService(
        risk_settings(risk_interpretation_model_retries=3, risk_interpretation_validation_retries=3),
        model=_AlwaysInvalidAsyncModel(),
    )
    with pytest.raises(RiskServiceError) as err_inv:
        asyncio.run(svc_inv.interpret(req))
    assert err_inv.value.code == 'VALIDATION_FAILED'
    assert invalid_calls[0] == 4
    assert len(sleeps) == 3  # Only the 3 repair-loop backoffs

    # 3) Retries HiAgent WorkflowError (MODEL_REQUEST_REJECTED, retryable=True) inside _invoke_model
    sleeps.clear()
    wf_calls = [0]

    class _WorkflowFlakyModel:
        async def ainvoke(self, *_a, **_kw):
            wf_calls[0] += 1
            if wf_calls[0] <= 2:
                raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)
            return risk_valid_output(with_knowledge=True)

    svc_wf = RiskInterpretationService(
        risk_settings(risk_interpretation_model_retries=3, risk_interpretation_validation_retries=3),
        model=_WorkflowFlakyModel(),
    )
    assert asyncio.run(svc_wf.interpret(req)).rule_id == 'rule-door-collab'
    assert wf_calls[0] == 3
    assert len(sleeps) == 2

    # 4) Low remaining budget (< 2.0s) stops transport retry immediately without exceeding deadline
    sleeps.clear()
    short_calls = [0]

    class _ShortTimeoutModel:
        async def ainvoke(self, *_a, **_kw):
            short_calls[0] += 1
            raise TransportError('MODEL_UNAVAILABLE', status=503)

    svc_short = RiskInterpretationService(
        risk_settings(
            risk_interpretation_timeout_seconds=1.5,
            risk_interpretation_model_retries=3,
            risk_interpretation_validation_retries=3,
        ),
        model=_ShortTimeoutModel(),
    )
    with pytest.raises(RiskServiceError) as err_short:
        asyncio.run(svc_short.interpret(req))
    assert (err_short.value.status, err_short.value.code) == (502, 'MODEL_CALL_FAILED')
    assert short_calls[0] == 1
    assert sleeps == []
