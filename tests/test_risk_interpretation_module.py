import asyncio
import json
import logging
from pathlib import Path
import time

from fastapi.testclient import TestClient
import pytest

from preflight_ai.app.risk_api import create_risk_app
from preflight_ai.app.v07_api import create_app as create_v07_app
from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest, RiskModelOutput
from preflight_ai.modules.risk_interpretation import (
    InputTooLargeError,
    RiskInterpretationService,
    RiskServiceError,
    assemble_budgeted_context,
    truncate_knowledge,
    validate_risk_output,
)
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, TransportError


REPO_ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = REPO_ROOT / 'docs' / 'modules' / 'risk_interpretation' / 'openapi.json'


def _sample_request_dict(*, with_knowledge: bool = True) -> dict:
    rule = {
        'rule_id': 'rule-door-collab',
        'rule_name': '舱门操作双人协作提醒',
        'combination_logic': 'AND',
        'ai_prompt': '写明涉事号位、舱门编号与间隔天数，并给出航前双人复核与操作要点。',
    }
    if with_knowledge:
        rule['knowledge_content'] = (
            '依据《客舱乘务员手册》3.3.1.5 舱门正常打开与关闭：'
            '距上次操作当前舱门超过60天时，航前须安排双人交叉核对舱门预位与解除预位状态；起飞前15分钟完成号位复核。'
        )
    return {
        'request_id': 'risk-test-01',
        'flight': {
            'flight_no': 'SYN1203',
            'flight_date': '2026-12-07',
            'flight_id': 'FLT-SYN1203-01',
            'departure': '广州白云',
            'arrival': '东京成田',
            'aircraft_type': 'A330-300',
            'data_as_of': '2026-12-07T04:00:00Z',
        },
        'rule': rule,
        'factors': [
            {
                'factor_code': 'door_recency',
                'factor_name': '上次操作当前舱门时间',
                'matched_conditions': ['操作间隔 > 60天'],
                'source_data': [
                    {'号位': 'AT3', '负责舱门': 'L4', '间隔天数': 95, '姓名': '合成乘务员甲'},
                    {'号位': 'AT4', '负责舱门': 'R4', '间隔天数': 70, '姓名': '合成乘务员乙'},
                ],
            }
        ],
    }


def _valid_output(*, with_knowledge: bool = True) -> RiskModelOutput:
    return RiskModelOutput(
        risk_summary='本班 AT3（负责 L4 门，间隔 95 天）与 AT4（负责 R4 门，间隔 70 天）均超过 60 天未操作当前舱门，存在双人协作复核风险。',
        briefing_points=[
            '航前协作会重点提醒 AT3 与 AT4 复核 L4、R4 舱门正常开启、关闭与滑梯预位操作流程。',
            '起飞前 15 分钟完成双人交叉检查，确保门区预位与解除预位指令一致。'
            if with_knowledge
            else '航前明确双人交叉核对机制，操作舱门前相互复诵确认状态。',
        ],
        references=['《客舱乘务员手册》3.3.1.5 舱门正常打开与关闭'] if with_knowledge else [],
    )


def _settings(**overrides) -> Settings:
    base = {
        '_env_file': None,
        'database_url': 'sqlite:///:memory:',
        'service_token': 'sop-secret-token',
        'qa_service_token': 'qa-secret-token',
        'risk_service_token': 'risk-secret-token',
        'risk_interpretation_enabled': True,
        'risk_interpretation_timeout_seconds': 20,
        'risk_interpretation_max_concurrency': 4,
        'risk_interpretation_queue_wait_seconds': 0.2,
        'risk_interpretation_validation_retries': 1,
    }
    return Settings(**(base | overrides))


# --- Budget tests ---


def test_budget_rejects_oversized_fact_payload():
    payload = _sample_request_dict(with_knowledge=False)
    payload['factors'][0]['source_data'] = [{'明细': 'A' * 3000}]
    req = RiskInterpretRequest.model_validate(payload)
    with pytest.raises(InputTooLargeError):
        assemble_budgeted_context(req, context_budget_bytes=4000, fact_max_bytes=2000, knowledge_max_bytes=1000)


def test_budget_truncates_knowledge_at_paragraph_and_sentence_boundaries():
    para_text = '第一段客舱安全须知完整内容。\n第二段防滑清理要求完整内容。\n第三段较长附加说明将会超出预算。'
    # Limit allows paragraphs 1+2 but not paragraph 3
    p12_bytes = len('第一段客舱安全须知完整内容。\n第二段防滑清理要求完整内容。'.encode('utf-8'))
    truncated, flag = truncate_knowledge(para_text, p12_bytes + 6)
    assert flag is True
    assert truncated == '第一段客舱安全须知完整内容。\n第二段防滑清理要求完整内容。'
    assert len(truncated.encode('utf-8')) <= p12_bytes + 6

    single_para = '第一句要求门区保持干燥。第二句要求旅客通行时做好口头提示；第三句超出预算会被安全截断。'
    s12_bytes = len('第一句要求门区保持干燥。第二句要求旅客通行时做好口头提示；'.encode('utf-8'))
    truncated_sent, flag_sent = truncate_knowledge(single_para, s12_bytes + 6)
    assert flag_sent is True
    assert truncated_sent == '第一句要求门区保持干燥。第二句要求旅客通行时做好口头提示；'
    assert len(truncated_sent.encode('utf-8')) <= s12_bytes + 6

    # Context remaining budget caps knowledge even below knowledge_max_bytes
    req_dict = _sample_request_dict(with_knowledge=True)
    req_dict['rule']['knowledge_content'] = '第一段内容。\n' + ('补充说明句子。' * 100)
    req = RiskInterpretRequest.model_validate(req_dict)
    budgeted = assemble_budgeted_context(
        req,
        context_budget_bytes=1200,
        fact_max_bytes=1100,
        knowledge_max_bytes=2000,
    )
    assert budgeted.knowledge_truncated is True
    assert budgeted.total_bytes <= 1200


# --- 4-Level Validator tests ---


def test_validator_passes_all_openapi_example_pairs():
    spec = json.loads(OPENAPI_PATH.read_text(encoding='utf-8'))
    post_op = spec['paths']['/api/v1/risk/interpret']['post']
    req_examples = post_op['requestBody']['content']['application/json']['examples']
    resp_examples = post_op['responses']['200']['content']['application/json']['examples']

    for key in ('singleNumericFactor', 'compositeAndRule', 'withoutKnowledge'):
        req = RiskInterpretRequest.model_validate(req_examples[key]['value'])
        budgeted = assemble_budgeted_context(req)
        resp_val = resp_examples[key]['value']
        model_out = RiskModelOutput(
            risk_summary=resp_val['risk_summary'],
            briefing_points=resp_val['briefing_points'],
            references=resp_val['references'],
        )
        res = validate_risk_output(model_out, req, budgeted)
        assert res.ok, f'example {key} failed validation: {res.violations}'


def test_validator_catches_all_four_levels():
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=True))
    budgeted = assemble_budgeted_context(req)

    # Level 1: empty summary / empty points / >5 points + dedupe cleaning
    r1 = validate_risk_output(RiskModelOutput(risk_summary='  ', briefing_points=[]), req, budgeted)
    assert not r1.ok and len(r1.violations) >= 2

    r1_too_many = validate_risk_output(
        RiskModelOutput(risk_summary='AT3 与 AT4 复核 L4、R4。', briefing_points=[f'要点{i}' for i in range(6)]),
        req,
        budgeted,
    )
    assert not r1_too_many.ok and any('5 条' in v for v in r1_too_many.violations)

    r1_five_ok = validate_risk_output(
        RiskModelOutput(risk_summary='AT3 与 AT4 复核 L4、R4。', briefing_points=[f'核对项 {i}' for i in range(1, 6)]),
        req,
        budgeted,
    )
    assert r1_five_ok.ok

    # Level 2b: rule-engine jargon ("命中...规则" / "命中...风险" / "触发...因子") must be rejected
    r2_jargon = validate_risk_output(
        RiskModelOutput(
            risk_summary='本班命中双人舱门操作协作规则，AT3 与 AT4 需复核 L4、R4。',
            briefing_points=['核对 L4 与 R4 状态。'],
        ),
        req,
        budgeted,
    )
    assert not r2_jargon.ok and any('规则引擎术语' in v for v in r2_jargon.violations)

    # Deduplication & whitespace cleanup on valid output
    dup_out = RiskModelOutput(
        risk_summary='  AT3 负责 L4 门间隔 95 天。 ',
        briefing_points=['  核对 L4 门状态。 ', '核对 L4 门状态。'],
        references=['《客舱乘务员手册》3.3.1.5', '《客舱乘务员手册》3.3.1.5'],
    )
    r1_clean = validate_risk_output(dup_out, req, budgeted)
    assert r1_clean.ok and r1_clean.cleaned is not None
    assert r1_clean.cleaned.briefing_points == ['核对 L4 门状态。']
    assert r1_clean.cleaned.references == ['《客舱乘务员手册》3.3.1.5']

    # Level 2: template placeholder / boilerplate / prompt echo
    r2_tpl = validate_risk_output(
        RiskModelOutput(risk_summary='本班 {{flight_no}} 存在风险。', briefing_points=['核对 L4 门。']),
        req,
        budgeted,
    )
    assert not r2_tpl.ok and any('模板占位符' in v for v in r2_tpl.violations)

    r2_echo = validate_risk_output(
        RiskModelOutput(
            risk_summary='写明涉事号位、舱门编号与间隔天数，并给出航前双人复核与操作要点。',
            briefing_points=['核对 L4 门。'],
        ),
        req,
        budgeted,
    )
    assert not r2_echo.ok and any('提示词回声' in v for v in r2_echo.violations)

    # Level 3: empty knowledge forbids references and fabricated clauses
    req_no_know = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))
    budgeted_no_know = assemble_budgeted_context(req_no_know)
    r3_empty = validate_risk_output(
        RiskModelOutput(
            risk_summary='依据 3.3.1.5 条款，AT3 需关注 L4 门（95天）。',
            briefing_points=['核对 L4 门状态。'],
            references=['《客舱乘务员手册》3.3.1.5'],
        ),
        req_no_know,
        budgeted_no_know,
    )
    assert not r3_empty.ok
    assert any('references 必须为空数组' in v for v in r3_empty.violations)
    assert any('3.3.1.5' in v for v in r3_empty.violations)

    # Level 3: non-empty knowledge catches untraceable clause
    r3_bad_ref = validate_risk_output(
        RiskModelOutput(
            risk_summary='AT3 关注 L4 门（95天）。',
            briefing_points=['参考 7.8.9.1 执行复核。'],
            references=['《客舱乘务员手册》7.8.9.1'],
        ),
        req,
        budgeted,
    )
    assert not r3_bad_ref.ok and any('7.8.9.1' in v for v in r3_bad_ref.violations)

    # Level 4: hallucinated seat, door, crew position, unit number
    r4_bad = validate_risk_output(
        RiskModelOutput(
            risk_summary='AT9 负责 R2 门且 51A 旅客周边降雨量达 12.5 mm。',
            briefing_points=['核对 R2 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not r4_bad.ok
    joined = ' '.join(r4_bad.violations)
    assert '51A' in joined
    assert 'R2' in joined
    assert 'AT9' in joined
    assert '12.5mm' in joined


# --- Service tests ---


def test_service_repair_retry_and_exhaustion(caplog):
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=True))
    calls: list[dict] = []

    def flaky_model(key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        calls.append({'key': key, 'capability': capability, 'output_tokens': output_tokens, 'payload': payload})
        if len(calls) == 1:
            return RiskModelOutput(
                risk_summary='AT9 负责 R2 门（95天）。',
                briefing_points=['核对 R2 门。'],
                references=[],
            )
        return _valid_output(with_knowledge=True)

    service = RiskInterpretationService(_settings(), model=flaky_model)
    with caplog.at_level(logging.INFO, logger='preflight.risk'):
        resp = asyncio.run(service.interpret(req))

    assert len(calls) == 2
    assert calls[0]['capability'] == 'risk_interpretation'
    assert calls[0]['output_tokens'] == 2048
    assert 'previous_output' in calls[1]['payload']
    assert 'violations' in calls[1]['payload']
    assert resp.request_id == 'risk-test-01'
    assert resp.rule_id == 'rule-door-collab'
    assert resp.knowledge_truncated is False

    # Desensitized logging: must NOT leak crew names, source_data, knowledge_content, or summary
    log_text = '\n'.join(caplog.messages)
    assert 'request_id=risk-test-01' in log_text
    assert 'outcome=ok' in log_text
    assert '合成乘务员甲' not in log_text
    assert '《客舱乘务员手册》' not in log_text

    # Always-invalid output exhausts retry -> 502 VALIDATION_FAILED
    def bad_model(*_args, **_kwargs):
        return RiskModelOutput(risk_summary='编造 51A 座位。', briefing_points=['核对。'], references=[])

    bad_service = RiskInterpretationService(_settings(risk_interpretation_validation_retries=1), model=bad_model)
    with pytest.raises(RiskServiceError) as exc_info:
        asyncio.run(bad_service.interpret(req))
    assert exc_info.value.status == 502
    assert exc_info.value.code == 'VALIDATION_FAILED'
    assert exc_info.value.retryable is True

    # Remaining time < 5s skips repair retry
    retry_calls = [0]

    def bad_fast_model(*_args, **_kwargs):
        retry_calls[0] += 1
        return RiskModelOutput(risk_summary='编造 51A 座位。', briefing_points=['核对。'], references=[])

    short_service = RiskInterpretationService(
        _settings(risk_interpretation_timeout_seconds=3.0, risk_interpretation_validation_retries=1),
        model=bad_fast_model,
    )
    with pytest.raises(RiskServiceError) as short_exc:
        asyncio.run(short_service.interpret(req))
    assert short_exc.value.code == 'VALIDATION_FAILED'
    assert retry_calls[0] == 1


def test_service_concurrency_limit_and_timeout_cancellation():
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))
    observed_cancel_events = []

    def slow_model(*_args, cancel_event=None, **_kwargs):
        observed_cancel_events.append(cancel_event)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return _valid_output(with_knowledge=False)
            time.sleep(0.02)
        return _valid_output(with_knowledge=False)

    # 1. Timeout sets cancel_event and maps to 504 MODEL_TIMEOUT
    timeout_svc = RiskInterpretationService(
        _settings(risk_interpretation_timeout_seconds=0.15, risk_interpretation_queue_wait_seconds=0.1),
        model=slow_model,
    )
    with pytest.raises(RiskServiceError) as timeout_exc:
        asyncio.run(timeout_svc.interpret(req))
    assert timeout_exc.value.status == 504
    assert timeout_exc.value.code == 'MODEL_TIMEOUT'
    assert timeout_exc.value.retryable is True
    assert observed_cancel_events and observed_cancel_events[-1].is_set()

    # 2. Semaphore saturation on distinct requests -> 429 RATE_LIMITED
    def blocking_model(*_args, **_kwargs):
        time.sleep(0.35)
        return _valid_output(with_knowledge=False)

    conc_svc = RiskInterpretationService(
        _settings(
            risk_interpretation_max_concurrency=1,
            risk_interpretation_queue_wait_seconds=0.05,
            risk_interpretation_timeout_seconds=5.0,
        ),
        model=blocking_model,
    )
    req2_dict = _sample_request_dict(with_knowledge=False)
    req2_dict['flight']['flight_no'] = 'SYN9999'
    req2 = RiskInterpretRequest.model_validate(req2_dict)

    async def _run_two():
        return await asyncio.gather(conc_svc.interpret(req), conc_svc.interpret(req2), return_exceptions=True)

    results = asyncio.run(_run_two())
    errors = [r for r in results if isinstance(r, RiskServiceError)]
    successes = [r for r in results if not isinstance(r, Exception)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0].status == 429
    assert errors[0].code == 'RATE_LIMITED'
    assert errors[0].retryable is True


def test_service_error_mappings():
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))

    def not_configured(*_a, **_kw):
        raise ExecutionError('MODEL_NOT_CONFIGURED')

    def upstream_down(*_a, **_kw):
        raise TransportError('MODEL_UNAVAILABLE', status=503)

    def upstream_timeout(*_a, **_kw):
        raise TransportError('MODEL_TIMEOUT')

    with pytest.raises(RiskServiceError) as e503:
        asyncio.run(RiskInterpretationService(_settings(), model=not_configured).interpret(req))
    assert (e503.value.status, e503.value.code, e503.value.retryable) == (503, 'SERVICE_UNAVAILABLE', True)

    with pytest.raises(RiskServiceError) as e502:
        asyncio.run(RiskInterpretationService(_settings(), model=upstream_down).interpret(req))
    assert (e502.value.status, e502.value.code, e502.value.retryable) == (502, 'MODEL_CALL_FAILED', True)

    with pytest.raises(RiskServiceError) as e504:
        asyncio.run(RiskInterpretationService(_settings(), model=upstream_timeout).interpret(req))
    assert (e504.value.status, e504.value.code, e504.value.retryable) == (504, 'MODEL_TIMEOUT', True)


# --- FastAPI & Mounting tests ---


def test_v07_api_mount_flag_and_independent_token_auth():
    # Disabled by default -> 404
    disabled_app = create_v07_app(_settings(risk_interpretation_enabled=False))
    with TestClient(disabled_app) as client:
        resp = client.post('/api/v1/risk/interpret', json=_sample_request_dict())
        assert resp.status_code == 404

    # Enabled with fake model
    closed = [False]

    class FakeModel:
        def __call__(self, *_a, **_kw):
            return _valid_output(with_knowledge=True)

        def close(self):
            closed[0] = True

    enabled_app = create_v07_app(_settings(risk_interpretation_enabled=True), risk_model=FakeModel())
    with TestClient(enabled_app) as client:
        # 401 when missing or invalid token
        r401_missing = client.post('/api/v1/risk/interpret', json=_sample_request_dict())
        assert r401_missing.status_code == 401
        assert r401_missing.json()['code'] == 'UNAUTHENTICATED'
        assert r401_missing.json()['retryable'] is False
        assert r401_missing.headers.get('www-authenticate') == 'Bearer'

        r401_wrong = client.post(
            '/api/v1/risk/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer wrong-token'},
        )
        assert r401_wrong.status_code == 401
        assert r401_wrong.json()['code'] == 'UNAUTHENTICATED'

        # 403 when using SOP or QA token
        for other_token in ('sop-secret-token', 'qa-secret-token'):
            r403 = client.post(
                '/api/v1/risk/interpret',
                json=_sample_request_dict(),
                headers={'Authorization': f'Bearer {other_token}'},
            )
            assert r403.status_code == 403
            assert r403.json()['code'] == 'FORBIDDEN'
            assert r403.json()['retryable'] is False

        # 200 with independent RISK_SERVICE_TOKEN
        r200 = client.post(
            '/api/v1/risk/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r200.status_code == 200
        body = r200.json()
        assert body['request_id'] == 'risk-test-01'
        assert body['rule_id'] == 'rule-door-collab'
        assert body['flight_no'] == 'SYN1203'
        assert body['knowledge_truncated'] is False

        # Auto-generated request_id when omitted
        no_id_payload = _sample_request_dict()
        no_id_payload.pop('request_id')
        r200_auto = client.post(
            '/api/v1/risk/interpret',
            json=no_id_payload,
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r200_auto.status_code == 200
        assert r200_auto.json()['request_id'].startswith('req-')

        # 422 INVALID_REQUEST echoes client request_id
        bad_req = _sample_request_dict()
        bad_req['factors'] = []
        r422 = client.post(
            '/api/v1/risk/interpret',
            json=bad_req,
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r422.status_code == 422
        assert r422.json()['code'] == 'INVALID_REQUEST'
        assert r422.json()['request_id'] == 'risk-test-01'
        assert r422.json()['retryable'] is False

    # Injected model is NOT owned by service so it must not be closed by lifespan
    assert closed[0] is False


def test_validator_allows_realistic_chinese_outputs_without_false_positives():
    # Case 1: operational phrasing, dotted date, non-seat codes, book title without 《》 in knowledge
    req_dict = _sample_request_dict(with_knowledge=True)
    req_dict['rule']['knowledge_content'] = (
        '依据客舱乘务员手册 3.3.1.5 舱门正常打开与关闭：'
        'PS1 与 L1 号位督导检查，距上次操作超过60天须双人复核。'
    )
    req_dict['factors'].append(
        {
            'factor_name': '锂电池与旅客座位提示',
            'source_data': [
                {'座位号': '58A-58C', '说明': '担架旅客占用 58A-58C', '携带物品': '2节锂电池'},
                {'出发地温度': '23℃', '备注': '提前1小时核实'},
            ],
        }
    )
    req = RiskInterpretRequest.model_validate(req_dict)
    budgeted = assemble_budgeted_context(req)

    realistic = RiskModelOutput(
        risk_summary=(
            '2026.12.07 本班 33C机型 AT3（L4 门 95 天）与 AT4（R4 门 70 天）超 60 天未操作，'
            '58A、58B、58C 担架区及 2节锂电池（5G网络设备/2A电流充电宝）需重点关注，出发地约 23C。'
        ),
        briefing_points=[
            'PS1 与 L1 号位提前15分钟收餐并提前1小时核实，起飞前30分钟复核双人预位流程。',
            '每20分钟通报门区状况，距门1米内保持畅通，100%落实双人复核，第1节交接单须签字。',
            '提前2H准备担架与急救用品，确认 58B 周边通道无阻挡。',
        ],
        references=['《客舱乘务员手册》3.3.1.5'],
    )
    res = validate_risk_output(realistic, req, budgeted)
    assert res.ok, f'realistic Chinese output unexpectedly rejected: {res.violations}'

    # Real hallucinations in the same context must still be blocked
    hallucinated_rate = RiskModelOutput(
        risk_summary='本班订座率 100%，59A 旅客且侧风 35 kt。',
        briefing_points=['核对 L4 门。'],
        references=[],
    )
    bad_res = validate_risk_output(hallucinated_rate, req, budgeted)
    assert not bad_res.ok
    joined = ' '.join(bad_res.violations)
    assert '100%' in joined
    assert '59A' in joined
    assert '35kt' in joined

    # Case 2: weather/turbulence (OR) with wind kt/节, visibility m/米, operational minutes
    wx_req = RiskInterpretRequest.model_validate(
        {
            'request_id': 'risk-wx-check',
            'flight': {'flight_no': 'SYN6805', 'flight_date': '2026-12-07', 'aircraft_type': 'B737-800'},
            'rule': {
                'rule_id': 'rule-wx',
                'rule_name': '航路复杂天气与备降风险',
                'combination_logic': 'OR',
                'ai_prompt': '说明目的地雷雨强侧风与颠簸风险并给出处置要点。',
                'knowledge_content': '《客舱乘务员手册》4.2.3 颠簸等级识别；4.2.4 颠簸防护程序。',
            },
            'factors': [
                {
                    'factor_code': 'dest_wx',
                    'factor_name': '目的地雷雨与强侧风预警',
                    'matched_conditions': ['侧风 28 kt >= 25 kt', '能见度 1200 m <= 1600 m'],
                    'source_data': {'侧风_kt': 28, '能见度_m': 1200, '预计时段': '起飞后55分钟至落地前35分钟'},
                }
            ],
        }
    )
    wx_budget = assemble_budgeted_context(wx_req)
    wx_ok = validate_risk_output(
        RiskModelOutput(
            risk_summary='目的地侧风 28 节、能见度 1200 米，预计起飞后55分钟至落地前35分钟存在中重度颠簸风险。',
            briefing_points=[
                '提前15分钟收餐，将热饮改为常温饮品，起飞前30分钟与驾驶舱复核备降口令。',
                '颠簸时距门1米内保持通道畅通，100%落实旅客安全带检查。',
            ],
            references=['《客舱乘务员手册》4.2.3', '《客舱乘务员手册》4.2.4'],
        ),
        wx_req,
        wx_budget,
    )
    assert wx_ok.ok, f'weather realistic output rejected: {wx_ok.violations}'

    wx_bad = validate_risk_output(
        RiskModelOutput(
            risk_summary='目的地侧风 40 节、能见度 500 米。',
            briefing_points=['参考 9.9.9 处置。'],
            references=['《客舱乘务员手册》9.9.9'],
        ),
        wx_req,
        wx_budget,
    )
    assert not wx_bad.ok
    wx_joined = ' '.join(wx_bad.violations)
    assert '40节' in wx_joined and '500米' in wx_joined and '9.9.9' in wx_joined


def test_service_zero_queue_wait_allows_idle_and_rejects_saturated():
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))

    # Idle semaphore with queue_wait_seconds=0 must succeed (no spurious 429)
    idle_svc = RiskInterpretationService(
        _settings(risk_interpretation_max_concurrency=1, risk_interpretation_queue_wait_seconds=0),
        model=lambda *_a, **_kw: _valid_output(with_knowledge=False),
    )
    resp = asyncio.run(idle_svc.interpret(req))
    assert resp.request_id == 'risk-test-01'

    # Saturated semaphore with queue_wait_seconds=0 must immediately return 429 on distinct requests
    def slow(*_a, **_kw):
        time.sleep(0.25)
        return _valid_output(with_knowledge=False)

    busy_svc = RiskInterpretationService(
        _settings(risk_interpretation_max_concurrency=1, risk_interpretation_queue_wait_seconds=0),
        model=slow,
    )
    req2_dict = _sample_request_dict(with_knowledge=False)
    req2_dict['flight']['flight_no'] = 'SYN8888'
    req2 = RiskInterpretRequest.model_validate(req2_dict)

    async def _run_pair():
        return await asyncio.gather(busy_svc.interpret(req), busy_svc.interpret(req2), return_exceptions=True)

    results = asyncio.run(_run_pair())
    errors = [r for r in results if isinstance(r, RiskServiceError)]
    successes = [r for r in results if not isinstance(r, Exception)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert (errors[0].status, errors[0].code, errors[0].retryable) == (429, 'RATE_LIMITED', True)


def test_v07_parent_lifespan_closes_owned_risk_model_and_sop_primary_does_not_leak(monkeypatch, tmp_path):
    created: list[object] = []

    class TrackedModel:
        def __init__(self):
            self.closed = False

        def __call__(self, *_a, **_kw):
            return _valid_output(with_knowledge=False)

        def close(self):
            self.closed = True

    def _factory(_settings):
        m = TrackedModel()
        created.append(m)
        return m

    monkeypatch.setattr(
        'preflight_ai.modules.risk_interpretation.service.create_structured_model',
        _factory,
    )

    # 1. Mounted on v07_api with risk_model=None -> parent lifespan exit closes owned model
    app = create_v07_app(_settings(risk_interpretation_enabled=True))
    assert len(created) == 1
    assert created[0].closed is False
    with TestClient(app) as client:
        r = client.post(
            '/api/v1/risk/interpret',
            json=_sample_request_dict(with_knowledge=False),
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r.status_code == 200
    assert created[0].closed is True


def test_risk_api_returns_503_only_when_no_token_configured():
    app = create_risk_app(
        _settings(service_token='', risk_service_token=''),
        model=lambda *_a, **_kw: _valid_output(),
    )
    with TestClient(app) as client:
        resp = client.post(
            '/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer any-token'},
        )
        assert resp.status_code == 503
        body = resp.json()
        assert body['code'] == 'SERVICE_UNAVAILABLE'
        assert body['retryable'] is True


@pytest.mark.parametrize(
    ('token_overrides', 'bearer'),
    [
        ({'risk_service_token': ''}, 'sop-secret-token'),
        ({'risk_service_token': 'sop-secret-token'}, 'sop-secret-token'),
        ({'risk_service_token': 'qa-secret-token'}, 'qa-secret-token'),
    ],
)
def test_risk_api_allows_fallback_or_shared_service_token(token_overrides, bearer):
    app = create_risk_app(_settings(**token_overrides), model=lambda *_a, **_kw: _valid_output())
    with TestClient(app) as client:
        resp = client.post(
            '/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': f'Bearer {bearer}'},
        )
        assert resp.status_code == 200
        assert resp.json()['rule_id'] == 'rule-door-collab'


def test_risk_api_enforces_request_max_bytes_and_lifespan_closes_owned_model(monkeypatch):
    closed = [False]

    class OwnedFakeModel:
        def __call__(self, *_a, **_kw):
            return _valid_output(with_knowledge=False)

        def close(self):
            closed[0] = True

    monkeypatch.setattr(
        'preflight_ai.modules.risk_interpretation.service.create_structured_model',
        lambda _settings: OwnedFakeModel(),
    )

    app = create_risk_app(_settings(risk_interpretation_request_max_bytes=1024))
    with TestClient(app) as client:
        big = _sample_request_dict(with_knowledge=False)
        big['factors'][0]['source_data'] = {'大字段': 'X' * 2048}
        resp = client.post(
            '/interpret',
            json=big,
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert resp.status_code == 422
        assert resp.json()['code'] == 'INPUT_TOO_LARGE'
        assert resp.json()['retryable'] is False

    assert closed[0] is True


def test_risk_run_store_records_success_failure_and_ignores_write_errors(tmp_path):
    from sqlalchemy import create_engine, select
    from preflight_ai.platform.risk_store import RiskRunStore, risk_runs

    db_file = tmp_path / 'risk_runs.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    run_store = RiskRunStore(engine)
    run_store.setup()

    # 1) Records 200 success and 422 validation failure
    app = create_risk_app(
        _settings(risk_interpretation_record_history=True),
        model=lambda *_a, **_kw: _valid_output(),
        run_store=run_store,
    )
    with TestClient(app) as client:
        r_ok = client.post(
            '/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r_ok.status_code == 200

        bad = _sample_request_dict()
        bad['factors'] = []
        r_bad = client.post(
            '/interpret',
            json=bad,
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r_bad.status_code == 422

    with engine.connect() as conn:
        rows = conn.execute(select(risk_runs).order_by(risk_runs.c.created_at.asc())).mappings().all()
    assert len(rows) == 2
    assert rows[0]['status'] == 'succeeded'
    assert rows[0]['http_status'] == 200
    assert rows[0]['response_payload']['rule_id'] == 'rule-door-collab'
    assert rows[1]['status'] == 'failed'
    assert rows[1]['http_status'] == 422
    assert rows[1]['error_code'] == 'INVALID_REQUEST'

    # 2) record_history=False skips persistence
    app_off = create_risk_app(
        _settings(risk_interpretation_record_history=False),
        model=lambda *_a, **_kw: _valid_output(),
        run_store=run_store,
    )
    with TestClient(app_off) as client:
        assert client.post(
            '/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer risk-secret-token'},
        ).status_code == 200
    with engine.connect() as conn:
        assert len(conn.execute(select(risk_runs.c.run_id)).all()) == 2

    # 3) DB write failure NEVER blocks 200 OK
    class BrokenStore:
        def record_run(self, **_kw):
            raise RuntimeError('simulated db outage')

    app_broken = create_risk_app(
        _settings(risk_interpretation_record_history=True),
        model=lambda *_a, **_kw: _valid_output(),
        run_store=BrokenStore(),
    )
    with TestClient(app_broken) as client:
        r_still_ok = client.post(
            '/interpret',
            json=_sample_request_dict(),
            headers={'Authorization': 'Bearer risk-secret-token'},
        )
        assert r_still_ok.status_code == 200

    # Verify 422 failure did NOT persist full 256KB request_payload
    assert rows[1]['request_payload'] is None

    engine.dispose()


def test_risk_validator_p1_fixes_and_budget_prefix_order():
    # 1. Budget newline collapse fix: short title + \n + long body without newline retains full budget
    text = '标题行\n' + ('客舱安全检查要求' * 200)
    truncated, flag = truncate_knowledge(text, 600)
    assert flag is True
    assert len(truncated.encode('utf-8')) >= 300
    assert len(truncated.encode('utf-8')) <= 600

    # 2. Prefix cache ordering: rule precedes flight & factors in fact_payload
    req_dict = _sample_request_dict(with_knowledge=True)
    req_dict['rule']['ai_prompt'] = '如示例 12A 座位或 2R 舱门，写明风险点。'
    req = RiskInterpretRequest.model_validate(req_dict)
    budgeted = assemble_budgeted_context(req)
    assert list(budgeted.fact_payload.keys()) == ['rule', 'flight', 'factors']

    # 3. flight_date ('2026-12-07') must NOT whitelist fabricated 12℃ or 7kt
    bad_date_num = validate_risk_output(
        RiskModelOutput(risk_summary='AT3 关注 L4 门（95天），且温度 12℃、侧风 7kt。', briefing_points=['复核 L4 门。']),
        req,
        budgeted,
    )
    assert not bad_date_num.ok
    joined_date = ' '.join(bad_date_num.violations)
    assert '12℃' in joined_date and '7kt' in joined_date

    # 4. ai_prompt example 12A / 2R must NOT leak into fact anchor whitelist; hyphenated 12A-99K catches 99K;
    #    doors 1L / L6 / 2R, absent Chinese position 5号位 (while 3号位 maps to AT3), 2-level clause 第4.1条,
    #    and short ref ["手册"] are all caught.
    bad_anchors = validate_risk_output(
        RiskModelOutput(
            risk_summary='12A-99K 旅客邻近 1L 与 L6 门，由 5号位 依第4.1条处置。',
            briefing_points=['核对 2R 门状态。'],
            references=['手册'],
        ),
        req,
        budgeted,
    )
    assert not bad_anchors.ok
    j = ' '.join(bad_anchors.violations)
    assert '12A' in j and '99K' in j and '1L' in j and 'L6' in j and '2R' in j
    assert '5号位' in j and '4.1' in j and '手册' in j

    # 5. Exempt aviation codes 3C / 4E / 1F, Chinese equivalent 3号位/左4门, & natural phrasing "避免触发旅客投诉风险"
    ok_natural = validate_risk_output(
        RiskModelOutput(
            risk_summary='本班 3号位（左4门 95 天）与 AT4（R4 门 70 天）需双人复核，注意 3C 认证充电宝与 4E 机场保障，避免触发旅客投诉风险。',
            briefing_points=['1F 廊桥登机口与 L4 门区做好衔接，按流程交叉核对。'],
            references=['《客舱乘务员手册》3.3.1.5'],
        ),
        req,
        budgeted,
    )
    assert ok_natural.ok, f'unexpected violations: {ok_natural.violations}'


def test_risk_singleflight_lru_cache_native_async_and_retention(tmp_path):
    from sqlalchemy import create_engine, select
    from preflight_ai.app.risk_api import shutdown_risk_service
    from preflight_ai.platform.risk_store import RiskRunStore, risk_runs

    req_dict = _sample_request_dict(with_knowledge=True)
    req_a = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-sf-a'})
    req_b = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-sf-b'})
    req_c = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-sf-c'})

    invocations = {'ainvoke': 0, 'closed': False, 'payload_keys': None}

    class NativeAsyncModel:
        async def ainvoke(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
            invocations['ainvoke'] += 1
            invocations['payload_keys'] = list(payload.keys())
            await asyncio.sleep(0.08)
            return _valid_output(with_knowledge=True)

        async def aclose(self):
            invocations['closed'] = True

    db_file = tmp_path / 'risk_async.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    store = RiskRunStore(engine)
    store.setup()
    # Seed 5 expired rows to test retention pruning
    for i in range(5):
        store.record_run(
            request_id=f'old-{i}',
            rule_id='r-old',
            rule_name='旧规则',
            flight_no='SYN0001',
            flight_date='2025-01-01',
            status='succeeded',
            http_status=200,
            created_at=100.0 + i,
        )

    svc = RiskInterpretationService(
        _settings(
            risk_interpretation_cache_max_entries=64,
            risk_interpretation_cache_ttl_seconds=60.0,
            risk_interpretation_audit_retention_days=30,
            risk_interpretation_audit_max_rows=100,
        ),
        model=NativeAsyncModel(),
        run_store=store,
    )
    svc._owns_model = True

    async def _scenario():
        # Concurrent identical requests coalesce via Singleflight -> only 1 model call
        res_a, res_b = await asyncio.gather(svc.interpret(req_a), svc.interpret(req_b))
        assert res_a.request_id == 'req-sf-a'
        assert res_b.request_id == 'req-sf-b'
        assert invocations['ainvoke'] == 1
        # Prefix cache key order: rule + knowledge before flight + factors
        assert invocations['payload_keys'][:2] == ['rule', 'knowledge_content']

        # Subsequent identical request hits LRU cache -> 0 additional model calls
        res_c = await svc.interpret(req_c)
        assert res_c.request_id == 'req-sf-c'
        assert invocations['ainvoke'] == 1

        # Shutdown flushes async audit queue and calls model.aclose()
        await shutdown_risk_service(svc)

    asyncio.run(_scenario())
    assert invocations['closed'] is True

    with engine.connect() as conn:
        req_ids = [r[0] for r in conn.execute(select(risk_runs.c.request_id)).all()]
    # All 3 new runs flushed; 5 expired runs pruned by retention policy
    assert set(req_ids) == {'req-sf-a', 'req-sf-b', 'req-sf-c'}
    engine.dispose()


def test_risk_store_setup_creates_composite_index_on_existing_table(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from preflight_ai.platform.risk_store import RiskRunStore

    db_file = tmp_path / 'legacy_risk.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    # Simulate a pre-existing icc_ai_risk_run table created before IDX_AI_RISK_RULE_TIME existed
    with engine.begin() as conn:
        conn.execute(
            text(
                'CREATE TABLE icc_ai_risk_run ('
                'risk_run_id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'run_id VARCHAR(64) NOT NULL UNIQUE, request_id VARCHAR(128) NOT NULL, '
                'rule_id VARCHAR(128) NOT NULL, rule_name VARCHAR(200) NOT NULL, '
                'flight_no VARCHAR(64) NOT NULL, flight_date VARCHAR(32) NOT NULL, '
                'status VARCHAR(16) NOT NULL, http_status INTEGER NOT NULL, '
                'error_code VARCHAR(64), retryable BOOLEAN, knowledge_truncated BOOLEAN NOT NULL, '
                'processing_duration_ms INTEGER, request_payload JSON, response_payload JSON, '
                'created_at FLOAT NOT NULL, '
                "creator_staff_num VARCHAR(50) NOT NULL DEFAULT 'system', "
                "creator_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务', "
                'create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, '
                "update_staff_num VARCHAR(50) NOT NULL DEFAULT 'system', "
                "update_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务', "
                'update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, '
                'deleted BOOLEAN NOT NULL DEFAULT 0)'
            )
        )
    store = RiskRunStore(engine)
    store.setup()
    store.setup()  # idempotent
    idx_names = {idx['name'] for idx in inspect(engine).get_indexes('icc_ai_risk_run')}
    assert 'IDX_AI_RISK_RULE_TIME' in idx_names
    engine.dispose()


def test_risk_store_icc_ai_standard_schema_ddl_roundtrip_and_exc_logging(tmp_path, caplog):
    from datetime import datetime
    import re
    from sqlalchemy import UniqueConstraint, create_engine, select
    from sqlalchemy.dialects import mysql as mysql_dialect
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.schema import CreateTable

    from preflight_ai.platform.db_compat import AUDIT_COLUMN_NAMES
    from preflight_ai.platform.risk_store import RiskRunStore, risk_runs

    # 1. Table metadata compliance (icc_ai_risk_run, BIGINT surrogate PK, UK/IDX naming, Chinese comments, 0 FKs)
    assert risk_runs.name == 'icc_ai_risk_run'
    assert risk_runs.comment == '算法AI风险解读留痕表'
    assert len(risk_runs.foreign_keys) == 0

    pk_cols = list(risk_runs.primary_key.columns)
    assert [c.name for c in pk_cols] == ['risk_run_id']
    assert pk_cols[0].autoincrement is True

    uk_map = {
        c.name: tuple(col.name for col in c.columns)
        for c in risk_runs.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uk_map == {'UK_AI_RISK_RUN_UID': ('run_id',)}

    idx_map = {idx.name: tuple(col.name for col in idx.columns) for idx in risk_runs.indexes}
    assert idx_map == {
        'IDX_AI_RISK_REQ': ('request_id',),
        'IDX_AI_RISK_RULE_TIME': ('rule_id', 'created_at'),
        'IDX_AI_RISK_TIME': ('created_at',),
    }
    assert all(not name.startswith('ix_') for name in idx_map)

    assert tuple(c.name for c in risk_runs.columns)[-7:] == AUDIT_COLUMN_NAMES
    for col in risk_runs.columns:
        assert col.comment and re.search(r'[\u4e00-\u9fff]', col.comment), f'missing Chinese comment on {col.name}'
    assert 'succeeded成功' in (risk_runs.c.status.comment or '')
    assert 'failed失败' in (risk_runs.c.status.comment or '')

    # 2. MySQL / OceanBase compiled DDL checks
    my_ddl = str(CreateTable(risk_runs).compile(dialect=mysql_dialect.dialect()))
    assert "risk_run_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '风险解读留痕主键ID'" in my_ddl
    assert 'CONSTRAINT `UK_AI_RISK_RUN_UID` UNIQUE (run_id)' in my_ddl
    assert ") DEFAULT CHARSET=utf8mb4 COMMENT='算法AI风险解读留痕表'" in my_ddl
    assert not re.search(r'(?<!CURRENT_)TIMESTAMP', my_ddl, re.IGNORECASE), my_ddl

    # 3. Runtime SQLite roundtrip: record_run, record_runs_batch, audit defaults, UK uniqueness, prune_old_runs
    db_file = tmp_path / 'risk_std.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    store = RiskRunStore(engine)
    store.setup()

    r1 = store.record_run(
        run_id='risk-fixed-01',
        request_id='req-1',
        rule_id='rule-1',
        rule_name='规则一',
        flight_no='SYN1001',
        flight_date='2026-12-15',
        status='succeeded',
        http_status=200,
        created_at=1000.0,
    )
    assert r1 == 'risk-fixed-01'
    with pytest.raises(IntegrityError):
        store.record_run(
            run_id='risk-fixed-01',
            request_id='req-dup',
            rule_id='rule-1',
            rule_name='规则一',
            flight_no='SYN1001',
            flight_date='2026-12-15',
            status='succeeded',
            http_status=200,
            created_at=1001.0,
        )

    batch_ids = store.record_runs_batch(
        [
            {
                'request_id': 'req-2',
                'rule_id': 'rule-1',
                'rule_name': '规则一',
                'flight_no': 'SYN1002',
                'flight_date': '2026-12-15',
                'status': 'succeeded',
                'http_status': 200,
                'created_at': time.time(),
            },
            {
                'request_id': 'req-3',
                'rule_id': 'rule-2',
                'rule_name': '规则二',
                'flight_no': 'SYN1003',
                'flight_date': '2026-12-15',
                'status': 'failed',
                'http_status': 502,
                'error_code': 'MODEL_CALL_FAILED',
                'retryable': True,
                'created_at': time.time() + 1.0,
            },
        ]
    )
    assert len(batch_ids) == 2

    with engine.connect() as conn:
        all_rows = conn.execute(select(risk_runs).order_by(risk_runs.c.risk_run_id.asc())).mappings().all()
    assert len(all_rows) == 3
    assert [r['risk_run_id'] for r in all_rows] == [1, 2, 3]
    for row in all_rows:
        assert row['creator_staff_num'] == 'system'
        assert row['creator_staff_name'] == '算法服务'
        assert row['update_staff_num'] == 'system'
        assert row['update_staff_name'] == '算法服务'
        assert isinstance(row['create_time'], datetime)
        assert isinstance(row['update_time'], datetime)
        assert row['deleted'] is False

    pruned = store.prune_old_runs(retention_days=30, max_rows=1)
    assert pruned == 2
    with engine.connect() as conn:
        remaining = conn.execute(select(risk_runs.c.request_id)).scalars().all()
    assert remaining == ['req-3']
    engine.dispose()

    # 4. Unexpected exceptions in RiskInterpretationService log full stacktrace (exc_info)
    class ExplodingStore:
        def record_runs_batch(self, _items):
            raise RuntimeError('simulated batch failure')

    def exploding_model(*_a, **_kw):
        raise ValueError('unexpected model crash')

    svc = RiskInterpretationService(_settings(), model=exploding_model, run_store=ExplodingStore())
    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))
    with caplog.at_level(logging.WARNING, logger='preflight.risk'):
        with pytest.raises(RiskServiceError) as exc_info:
            asyncio.run(svc.interpret(req))
        assert exc_info.value.code == 'MODEL_CALL_FAILED'
        svc._flush_audit_batch_sync([{'request_id': 'req-err'}])

    model_err_recs = [r for r in caplog.records if 'risk_model_unexpected_error' in r.getMessage()]
    batch_err_recs = [r for r in caplog.records if 'risk_history_batch_write_failed' in r.getMessage()]
    assert model_err_recs and model_err_recs[0].exc_info is not None
    assert batch_err_recs and batch_err_recs[0].exc_info is not None


def test_drop_legacy_21_tables_sql_and_deploy_doc_v210_section():
    import re

    sql_path = REPO_ROOT / 'deploy' / 'intranet' / 'sql' / 'drop_legacy_21_tables.sql'
    raw = sql_path.read_bytes()
    assert b'\r' not in raw, 'drop_legacy_21_tables.sql must use pure LF line endings'
    sql_text = raw.decode('utf-8')
    assert 'SELECT *' not in sql_text.upper()
    assert 'sop_primary' not in sql_text.lower()
    assert 'dify' not in sql_text.lower()

    expected_legacy = {
        'sop_v07_meetings',
        'sop_v07_segments',
        'sop_v07_batches',
        'sop_v07_tasks',
        'sop_v07_artifacts',
        'sop_v07_attempts',
        'sop_v08_outbox',
        'qa_index_documents',
        'qa_index_versions',
        'qa_index_chunks',
        'qa_index_postings',
        'qa_index_outbox',
        'qa_faq_snapshots',
        'qa_faq_head',
        'qa_faq_current',
        'qa_sessions',
        'qa_index_snapshots',
        'qa_turns',
        'qa_sync_heads',
        'qa_sync_receipts',
        'risk_interpretation_runs',
    }
    dropped = re.findall(r'DROP TABLE IF EXISTS `([a-z0-9_]+)`;', sql_text)
    assert len(dropped) == 21
    assert set(dropped) == expected_legacy

    # Verify strict child -> parent FK drop order
    pos = {name: idx for idx, name in enumerate(dropped)}
    fk_edges = [
        ('sop_v08_outbox', 'sop_v07_tasks'),
        ('sop_v08_outbox', 'sop_v07_meetings'),
        ('sop_v07_attempts', 'sop_v07_tasks'),
        ('sop_v07_artifacts', 'sop_v07_tasks'),
        ('sop_v07_tasks', 'sop_v07_meetings'),
        ('sop_v07_batches', 'sop_v07_meetings'),
        ('sop_v07_segments', 'sop_v07_meetings'),
        ('qa_index_chunks', 'qa_index_versions'),
        ('qa_index_outbox', 'qa_index_versions'),
        ('qa_index_versions', 'qa_index_documents'),
        ('qa_turns', 'qa_sessions'),
        ('qa_turns', 'qa_faq_snapshots'),
    ]
    for child, parent in fk_edges:
        assert pos[child] < pos[parent], f'FK child {child} must be dropped before parent {parent}'

    assert "table_name LIKE 'icc_ai_%'" in sql_text
    assert 'COUNT(*) AS icc_ai_table_count' in sql_text

    doc_text = (REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md').read_text(encoding='utf-8')
    assert 'drop_legacy_21_tables.sql' in doc_text
    assert 'python -m tools.migrate_tables_to_icc_ai' in doc_text
    assert '--drop-old' in doc_text
    assert 'ccpwicc' in doc_text
    assert 'icc_ai_risk_run' in doc_text
    assert 'icc_ai_sop_meeting' in doc_text
    assert 'icc_ai_qa_document' in doc_text
    assert './deploy.sh' not in doc_text


def test_risk_singleflight_leader_cancel_preserves_follower_and_invalid_dict_retries():
    req_dict = _sample_request_dict(with_knowledge=False)
    req_leader = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-cancel-leader'})
    req_follower = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-cancel-follower'})
    req_after = RiskInterpretRequest.model_validate({**req_dict, 'request_id': 'req-cancel-after'})

    started = asyncio.Event()
    calls = {'n': 0}

    class SlowThenGoodModel:
        async def ainvoke(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
            calls['n'] += 1
            if calls['n'] == 1:
                started.set()
                await asyncio.sleep(5.0)
            return _valid_output(with_knowledge=False)

    svc = RiskInterpretationService(
        _settings(risk_interpretation_cache_max_entries=32, risk_interpretation_cache_ttl_seconds=60.0),
        model=SlowThenGoodModel(),
    )

    async def _run_cancel_scenario():
        leader_task = asyncio.create_task(svc.interpret(req_leader))
        await started.wait()
        follower_task = asyncio.create_task(svc.interpret(req_follower))
        await asyncio.sleep(0.02)
        leader_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader_task
        # Follower must receive a clean retryable RiskServiceError (NOT CancelledError)
        with pytest.raises(RiskServiceError) as follower_err:
            await follower_task
        assert follower_err.value.status == 503
        assert follower_err.value.code == 'SERVICE_UNAVAILABLE'
        assert follower_err.value.retryable is True
        assert follower_err.value.request_id == 'req-cancel-follower'
        # Singleflight map is cleaned up, so next request succeeds cleanly
        ok_resp = await svc.interpret(req_after)
        assert ok_resp.request_id == 'req-cancel-after'

    asyncio.run(_run_cancel_scenario())

    # Also verify malformed dict output triggers repair retry loop instead of uncaught ValidationError
    retry_calls = {'n': 0}

    def flaky_dict_model(key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        retry_calls['n'] += 1
        if retry_calls['n'] == 1:
            return {'risk_summary': 12345, 'briefing_points': 'invalid-type'}
        assert 'previous_output' in payload and 'violations' in payload
        return _valid_output(with_knowledge=False).model_dump(mode='json')

    svc_retry = RiskInterpretationService(
        _settings(risk_interpretation_validation_retries=1),
        model=flaky_dict_model,
    )
    resp = asyncio.run(svc_retry.interpret(req_after))
    assert retry_calls['n'] == 2
    assert resp.risk_summary

    # Foreign-loop flush_audit_queue must not raise RuntimeError
    asyncio.run(svc_retry.flush_audit_queue())
