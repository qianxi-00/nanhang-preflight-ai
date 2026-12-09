"""Comprehensive regression tests for v2.0.0 Stage 2A:
- Meeting minutes 6-root-cause evidence grounding fix + batch drafting + arbitration
- SOP review stage-cohesive macro grouping, non-thinking fast-path, batched conflict recheck, and hardening
- AI Risk Interpretation relevance-scored budget truncation, 6 validator fixes, 32MB audit cap, max 5 points
- MySQL shared engine role pooling, optimal index upgrades, and loopback UDP wakeup
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
from threading import Event, Thread
from time import monotonic, sleep

from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker, _same_non_thinking_final_route, review_coverage
from preflight_ai.app.v08_sender import Sender
from preflight_ai.contracts.risk_interpretation import (
    RiskInterpretRequest,
    RiskInterpretResponse,
    RiskModelOutput,
)
from preflight_ai.modules.meeting_minutes._v07_content import (
    Block,
    DraftOutput,
    MinutesError,
    Presented,
    SourceRef,
    public_block,
)
from preflight_ai.modules.meeting_minutes.v07 import (
    _arbitrate_required_anchors,
    _assemble,
    _collect_citable_and_context,
    _verified_route_key,
    generate,
    pre_route_meeting,
    verified_topic_key_for,
)
from preflight_ai.modules.risk_interpretation.budget import (
    assemble_budgeted_context,
    truncate_knowledge,
)
from preflight_ai.modules.risk_interpretation.service import (
    _AUDIT_QUEUE_MAX_BYTES,
    SYSTEM_PROMPT,
    RiskInterpretationService,
)
from preflight_ai.modules.risk_interpretation.validator import validate_risk_output
from preflight_ai.modules.sop_review.v07_review import (
    _SHORT_SEGMENT_BACKFILL_MAX_CHARS,
    _Quote,
    _clean_public_explanation,
    _locked_segments,
    _pack_groups,
    _visible_refs,
    review,
)
from preflight_ai.modules.sop_review.v08_final_evidence import (
    _recheck_context,
    reconcile_final,
)
from preflight_ai.platform.config import Settings
from preflight_ai.platform.risk_store import RiskRunStore
from preflight_ai.platform.sop_v07_store import Store, metadata
from preflight_ai.platform.wakeup import allocate_wakeup_env
from test_risk_interpretation_module import _sample_request_dict as risk_request_dict
from test_sop_v07_minutes import (
    Replay,
    case_block,
    data,
    paragraph,
    qa,
    ref,
    route_item,
    rule,
    source,
    source_ref,
    topic,
    turn,
)
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref as sop_ref, rule as sop_rule, segment as sop_segment
from test_sop_v08_final_evidence import recheck_reply, wire
from test_sop_v08_runtime import BASE, RULE, TOKEN, api, ingest, open_meeting, replay_model, source as v08_source


# ===========================================================================
# 1. Meeting Minutes Evidence Grounding 6-Root-Cause Fix + Batch Drafting
# ===========================================================================


def test_source_ref_requires_nonempty_quote_and_preserves_it():
    valid = SourceRef.model_validate({'phase': 'main', 'seq': 1, 'quote': '双人交叉确认滑梯预位状态'})
    assert valid.quote == '双人交叉确认滑梯预位状态'
    assert 'quote' in SourceRef.model_json_schema()['required']

    for bad in (
        {'phase': 'main', 'seq': 1},
        {'phase': 'main', 'seq': 1, 'quote': ''},
        {'phase': 'main', 'seq': 1, 'quote': '   '},
    ):
        with pytest.raises(ValidationError):
            SourceRef.model_validate(bad)


def test_presented_three_stage_excerpt_autocorrect_and_strict_rejection(caplog):
    regular_vad = (
        '开场先核对一下今天的航班时刻和登机口变更情况，预计十点十分准时登机，请前舱做好迎客准备。'
        '接下来重点强调舱门安全，开关舱门前必须由双人交叉核对滑梯预位状态，确认无误后再拉动操作手柄，严禁单人盲目操作。'
    )
    assert 95 < len(regular_vad) <= 260
    ultra_long_vad = (
        '开场先核对一下今天的航班时刻、登机口变更、预计上客时间以及地面放行动态，预计十点十分准时开始组织旅客登机，'
        '请前舱各号位提前做好迎客引导、舱门口秩序维持与行李架巡视准备，重点留意超大随身行李安放并确保登机阶段秩序平稳顺畅。'
        '接下来重点强调舱门安全，开关舱门前必须由双人交叉核对滑梯预位状态，确认无误后再拉动操作手柄。'
        '另外关于午间热食配餐与特餐发放安排，今天经济舱增加了素食、儿童餐、无麸质餐和低脂餐，发餐前注意按座位号逐一核对特殊餐食清单，'
        '并与后舱及两舱及时同步剩余热食数量，避免用餐高峰期遗漏特殊旅客需求并做好餐车固定检查。'
    )
    assert len(ultra_long_vad) > 260
    s1 = source('main', 1, ultra_long_vad, audio_start_ms=1000, audio_end_ms=9000)
    s2 = source('main', 2, '本班重点关注前舱灭火瓶压力表与海伦灭火瓶铅封是否完好。')
    s3 = source('supplement', 1, '补录确认目标关门时间为起飞前十分钟，请乘务组协同推进。')
    s_dup_a = source('main', 4, '请各号位按分工落实检查。')
    s_dup_b = source('main', 5, '请各号位按分工落实检查。')
    s_regular = source('main', 7, regular_vad, audio_start_ms=2000, audio_end_ms=5000)
    neighbor_ctx = source('main', 6, '这是只读邻段上下文，绝对禁止被纪要引用。')

    citable = [s1, s2, s3, s_dup_a, s_dup_b, s_regular]
    all_sources = {('main', s['segment_id'], s['seq']): s for s in [s1, s2, s_dup_a, s_dup_b, s_regular, neighbor_ctx]}
    all_sources[('supplement', s3['segment_id'], s3['seq'])] = s3
    shown = Presented(citable, all_sources)

    # Stage 1A: <=260 char segment returns COMPLETE verbatim segment (never truncated at 95 chars!)
    ev_reg = shown.evidence([SourceRef(phase='main', seq=7, quote='双人交叉核对滑梯预位状态')], 'main')
    assert len(ev_reg) == 1
    assert ev_reg[0]['quote'] == regular_vad

    # Stage 1B: Exact/compact anchor inside >260 char multi-topic VAD extracts focused natural sentence,
    # NOT unrelated boarding-gate or catering topics!
    ev1 = shown.evidence([SourceRef(phase='main', seq=1, quote='双人交叉核对滑梯预位状态')], 'main')
    assert len(ev1) == 1
    assert ev1[0]['phase'] == 'main' and ev1[0]['seq'] == 1
    assert '双人交叉核对滑梯预位状态' in ev1[0]['quote']
    assert ev1[0]['quote'] in ultra_long_vad
    assert len(ev1[0]['quote']) <= 260
    assert '经济舱增加了素食' not in ev1[0]['quote']
    assert '登机口变更' not in ev1[0]['quote']
    assert ev1[0]['audio_start_ms'] == 1000 and ev1[0]['audio_end_ms'] == 9000

    # Stage 2A: LLM ±1 seq slip (declares seq=1 for quote uniquely in seq=2) -> auto-corrected & logged!
    caplog.clear()
    with caplog.at_level('INFO'):
        ev_slip = shown.evidence([SourceRef(phase='main', seq=1, quote='灭火瓶压力表与海伦灭火瓶铅封')], 'main')
    assert len(ev_slip) == 1
    assert (ev_slip[0]['phase'], ev_slip[0]['seq'], ev_slip[0]['segment_id']) == ('main', 2, 'main-2')
    assert '灭火瓶压力表' in ev_slip[0]['quote'] and ev_slip[0]['quote'] in s2['text']
    assert any('minutes_evidence_autocorrected' in rec.getMessage() for rec in caplog.records)

    # Stage 2B: LLM phase slip (declares main seq=1 for quote uniquely in supplement seq=1) -> auto-corrected!
    caplog.clear()
    with caplog.at_level('INFO'):
        ev_phase = shown.evidence([SourceRef(phase='main', seq=1, quote='目标关门时间为起飞前十分钟')], 'supplement')
    assert (ev_phase[0]['phase'], ev_phase[0]['seq'], ev_phase[0]['segment_id']) == ('supplement', 1, 'supplement-1')
    assert any('minutes_evidence_autocorrected' in rec.getMessage() for rec in caplog.records)

    # Stage 3A: Hallucinated quote rejected strictly as INVALID_EVIDENCE
    with pytest.raises(MinutesError) as err_halluc:
        shown.evidence([SourceRef(phase='main', seq=2, quote='完全捏造的不存在原文内容')], 'main')
    assert err_halluc.value.code == 'INVALID_EVIDENCE' and err_halluc.value.retryable is True

    # Stage 3B: Ambiguous quote appearing in multiple citable segments (declared wrong seq=1) -> rejected, never guesses
    with pytest.raises(MinutesError) as err_ambig:
        shown.evidence([SourceRef(phase='main', seq=1, quote='请各号位按分工落实检查')], 'main')
    assert err_ambig.value.code == 'INVALID_EVIDENCE'

    # Stage 3C: Neighbor context segment (seq=6) is NOT in Presented -> strictly rejected!
    with pytest.raises(MinutesError) as err_neighbor:
        shown.evidence([SourceRef(phase='main', seq=6, quote='这是只读邻段上下文，绝对禁止被纪要引用')], 'main')
    assert err_neighbor.value.code == 'INVALID_EVIDENCE'


def test_neighbor_context_segments_isolated_and_rejected_if_cited_during_generate(caplog):
    s1 = source('main', 1, '一号位明确前舱门检查分工。')
    s2 = source('main', 2, '邻段补充舱门双人交叉核对处置收尾。')
    s3 = source('main', 3, '三号位负责后舱应急设备巡检。')
    by_pos = {('main', s['seq']): s for s in (s1, s2, s3)}
    citable, ctx = _collect_citable_and_context([1], [], [], by_pos)
    assert [s['seq'] for s in citable] == [1]
    assert [s['seq'] for s in ctx] == [2]

    work = data([rule('door', '舱门分工')], [s1, s2, s3], claims={('door', '确认'): [s1]}, origins={'door': 'main'})
    attempts = [0]

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1])]}
        attempts[0] += 1
        assert [s['seq'] for s in payload['segments']] == [1]
        assert [s['seq'] for s in payload.get('context_segments', [])] == [2]
        if attempts[0] == 1:
            # Attempt 0 cites ±1 neighbor s2 with generic <6-char anchor -> MUST be rejected and trigger retry!
            return {'blocks': [
                paragraph(s1, '一号位明确前舱门检查分工。'),
                {'phase': 'main', 'kind': 'paragraph', 'text': '模糊邻段引用。',
                 'evidence': [{'phase': 'main', 'seq': 2, 'quote': '邻段补充'}]},
            ]}
        # Attempt 1 cites ±1 neighbor s2 with >=6-char verbatim exact anchor -> promoted cleanly!
        assert payload['operation'] == 'minutes_draft_retry'
        return {'blocks': [
            paragraph(s1, '一号位明确前舱门检查分工。'),
            paragraph(s2, '邻段补充舱门双人交叉核对处置收尾。'),
        ]}

    caplog.clear()
    with caplog.at_level('INFO'):
        result = generate(runtime=Replay(respond), **work)
    blocks = topic(result['sections'], 'door')['blocks']
    assert len(blocks) == 2
    assert blocks[0]['evidence'] == [ref(s1)]
    assert blocks[1]['evidence'] == [ref(s2)]
    assert attempts[0] == 2
    assert any('minutes_evidence_neighbor_promoted' in rec.getMessage() for rec in caplog.records)


def test_public_block_qa_interval_blocks_tail_smuggling_and_case_enforces_xor(caplog):
    segs = [source('main', i, f'第{i}段发言内容。') for i in range(1, 6)]
    s_tail = source('main', 40, '后段第40句跨议题回补点评内容。')
    all_segs = [*segs, s_tail]
    shown = Presented(all_segs, {('main', s['segment_id'], s['seq']): s for s in all_segs})

    # Pre-question smuggling: Q1 cites [4], A1 cites [2, 5] -> ans_start (2) < q_start (4) -> rejected!
    smuggled = Block.model_validate(qa(
        '防问前偷渡问答',
        [
            turn('question', segs[3], '提问一。'),
            {'role': 'answer', 'text': '答复一。', 'evidence': [source_ref(segs[1]), source_ref(segs[4])]},
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    with pytest.raises(MinutesError) as err_smuggle:
        public_block(smuggled, shown)
    assert err_smuggle.value.code == 'MODEL_INVALID_OUTPUT'

    # Ordered multi-segment turn keeps full turn['evidence'] preserved
    valid_qa = Block.model_validate(qa(
        '完整多段问答',
        [
            {'role': 'question', 'text': '完整提问。', 'evidence': [source_ref(segs[0]), source_ref(segs[1])]},
            {'role': 'answer', 'text': '完整答复。', 'evidence': [source_ref(segs[2]), source_ref(segs[3])]},
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    rendered_qa = public_block(valid_qa, shown)
    assert [c['seq'] for c in rendered_qa['turns'][0]['evidence']] == [1, 2]
    assert [c['seq'] for c in rendered_qa['turns'][1]['evidence']] == [3, 4]
    assert [c['seq'] for c in rendered_qa['evidence']] == [1, 2, 3, 4]

    # Case with BOTH text and turns normalizes to structured turns and drops redundant text + unrendered top evidence!
    mixed_case = Block.model_validate(case_block(
        '混并案例',
        text='顶层叙述。',
        turns=[turn('question', segs[0], '轮次背景。'), turn('answer', segs[1], '轮次处置。')],
        evidence=[source_ref(s_tail)],
    ))
    caplog.clear()
    with caplog.at_level('INFO'):
        norm_case = public_block(mixed_case, shown)
    assert 'text' not in norm_case
    assert [c['seq'] for c in norm_case['evidence']] == [1, 2]
    assert any('minutes_case_normalized_both_text_and_turns' in rec.getMessage() for rec in caplog.records)


def test_pre_route_reclaims_uncovered_rule_segments_to_other_and_deducts_claimed_from_other():
    rules = [
        rule('covered_r', '已覆盖规则', stage='协作确认'),
        rule('uncovered_r', '未覆盖规则', stage='安全必讲'),
    ]
    s1 = source('main', 1, '已确认核心岗位分工。')
    s2 = source('main', 2, '顺带讨论了客舱备品摆放位置。')
    s3 = source('main', 3, '散会后注意关好协作室空调。')
    segs = [s1, s2, s3]

    def pre_route_resp(key, payload):
        assert payload['operation'] == 'minutes_route'
        return {'routes': [
            route_item('covered_r', main_seqs=[1]),
            route_item('uncovered_r', main_seqs=[2]),
            # Simulate multi-batch overlap where __other__ also mentions seq 1 (claimed by covered_r) + seq 3
            route_item(None, main_seqs=[1, 3]),
        ]}

    pre = pre_route_meeting(runtime=Replay(pre_route_resp), rules=rules, segments=segs, supplement_used=False)
    work = data(rules, segs, claims={('covered_r', '确认'): [s1]}, origins={'covered_r': 'main'})
    draft_payloads = {}

    def draft_resp(key, payload):
        ident = payload['rule']['id'] if payload['rule'] else None
        draft_payloads[ident] = payload
        if ident == 'covered_r':
            # Verify lightweight coverage_evidence uses short_quote (not raw full quote duplication)
            assert 'short_quote' in payload['coverage_evidence'][0]
            assert 'quote' not in payload['coverage_evidence'][0]
            return {'blocks': [paragraph(s1, '已确认核心岗位分工。')]}
        # __other__ must reclaim s2 (from uncovered_r) AND keep s3, while deducting s1 (claimed by covered_r)!
        assert payload['routed_seqs']['main'] == [2, 3]
        return {'blocks': [
            paragraph(s2, '会上讨论了客舱备品摆放位置。'),
            paragraph(s3, '散会后注意关闭协作室空调。'),
        ]}

    doc = generate(runtime=Replay(draft_resp), precomputed_routes=pre, align_final_evidence=True, **work)
    all_rule_ids = [t['rule_id'] for sec in doc['sections'] for t in sec['topics']]
    assert 'covered_r' in all_rule_ids
    assert 'uncovered_r' not in all_rule_ids
    assert None in all_rule_ids
    other_seqs = [c['seq'] for blk in topic(doc['sections'], None)['blocks'] for c in blk['evidence']]
    assert other_seqs == [2, 3]

    # Verify _verified_route_key depends on batch_rule_ids, required_anchors, and retry_generation
    k_base = _verified_route_key('minutes/v10', 0, 0, [rules[0]], True, 1, required_anchors=[{'rule_id': 'covered_r', 'phase': 'main', 'seq': 1}], retry_generation=0)
    k_diff_rules = _verified_route_key('minutes/v10', 0, 0, rules, True, 1, required_anchors=[{'rule_id': 'covered_r', 'phase': 'main', 'seq': 1}], retry_generation=0)
    k_diff_anchor = _verified_route_key('minutes/v10', 0, 0, [rules[0]], True, 1, required_anchors=[{'rule_id': 'covered_r', 'phase': 'main', 'seq': 2}], retry_generation=0)
    k_diff_gen = _verified_route_key('minutes/v10', 0, 0, [rules[0]], True, 1, required_anchors=[{'rule_id': 'covered_r', 'phase': 'main', 'seq': 1}], retry_generation=1)
    assert len({k_base, k_diff_rules, k_diff_anchor, k_diff_gen}) == 4


def test_cross_rule_macro_anchor_arbitration_demotes_specialized_anchor_from_macro_rule():
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '安全风险'))
    door = rule('sop-base-09', '舱门风险防控', stage='安全必讲', points=('双人确认',))
    s_flight = source('main', 1, '今天执飞北京大兴，客座率九成，机型A321。')
    s_door = source('main', 2, '开关舱门必须双人交叉核对滑梯预位状态。')

    eff_req, opt_anchors = _arbitrate_required_anchors(
        [macro, door],
        {
            'sop-base-07': [ref(s_flight), ref(s_door)],
            'sop-base-09': [ref(s_door)],
        },
        routed_main={'sop-base-07': {1}, 'sop-base-09': {2}},
        routed_supp={'sop-base-07': set(), 'sop-base-09': set()},
    )
    assert [r['seq'] for r in eff_req['sop-base-07']] == [1]
    assert [r['seq'] for r in opt_anchors['sop-base-07']] == [2]
    assert [r['seq'] for r in eff_req['sop-base-09']] == [2]

    # End-to-end: sop-base-07 drafts ONLY s_flight without failing _missing_required_anchors on s_door!
    work = data(
        [macro, door],
        [s_flight, s_door],
        claims={
            ('sop-base-07', '航班基础信息'): [s_flight],
            ('sop-base-07', '安全风险'): [s_door],
            ('sop-base-09', '双人确认'): [s_door],
        },
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1]),
                route_item('sop-base-09', main_seqs=[2]),
            ]}
        ident = payload['rule']['id']
        if ident == 'sop-base-07':
            assert [c['seq'] for c in payload['coverage_evidence']] == [1]
            return {'blocks': [paragraph(s_flight, '本班执飞北京大兴，客座率九成。')]}
        return {'blocks': [paragraph(s_door, '强调开关舱门必须双人交叉核对滑梯预位状态。')]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert [c['seq'] for c in topic(doc['sections'], 'sop-base-07')['blocks'][0]['evidence']] == [1]
    assert [c['seq'] for c in topic(doc['sections'], 'sop-base-09')['blocks'][0]['evidence']] == [2]


def test_stage_batch_drafting_degrades_failed_topic_and_keeps_stable_vkey_and_median_order():
    r1 = rule('c1', '装具检查', stage='协作确认')
    r2 = rule('c2', '证照核对', stage='协作确认')
    r3 = rule('c3', '酒精测试', stage='协作确认')
    s1 = source('main', 1, '已检查飞行装具。')
    s2 = source('main', 2, '已核对证照有效期。')
    s3 = source('main', 3, '已完成酒测且结果正常。')
    work = data(
        [r1, r2, r3],
        [s1, s2, s3],
        claims={('c1', '确认'): [s1], ('c2', '确认'): [s2], ('c3', '确认'): [s3]},
        origins={'c1': 'main', 'c2': 'main', 'c3': 'main'},
    )
    ops = []

    def respond(key, payload):
        op = payload['operation']
        ops.append(op)
        if op == 'minutes_route':
            return {'routes': [
                route_item('c1', main_seqs=[1]),
                route_item('c2', main_seqs=[2]),
                route_item('c3', main_seqs=[3]),
            ]}
        assert op == 'minutes_draft'  # v2.0.1: every covered topic drafts independently (no multi-topic batching)
        tid = payload['rule']['id']
        if tid == 'c1':
            return {'blocks': [paragraph(s1, '已确认飞行装具完好。')]}
        if tid == 'c2':
            return {'blocks': [paragraph(s2, '已核对全员证照有效期。')]}
        return {'blocks': [paragraph(s3, '全员酒测正常。')]}

    replay = Replay(respond)
    doc = generate(runtime=replay, align_final_evidence=True, **work)
    assert ops == ['minutes_route', 'minutes_draft', 'minutes_draft', 'minutes_draft']
    assert [t['rule_id'] for t in doc['sections'][0]['topics']] == ['c1', 'c2', 'c3']
    assert topic(doc['sections'], 'c2')['blocks'][0]['text'] == '已核对全员证照有效期。'

    # Stable speculative vkey depends ONLY on the rule's own inputs (not sibling topics or positional index)
    vk_a = verified_topic_key_for(
        'minutes/v10/aligned', r1, {'main_seqs': [1], 'supplement_seqs': []}, [ref(s1)],
        {'status': 'covered', 'covered_by': 'main', 'missing_points': []}, False,
    )
    vk_b = verified_topic_key_for(
        'minutes/v10/aligned', r1, {'main_seqs': [1], 'supplement_seqs': []}, [ref(s1)],
        {'status': 'covered', 'covered_by': 'main', 'missing_points': []}, False,
    )
    vk_changed = verified_topic_key_for(
        'minutes/v10/aligned', r1, {'main_seqs': [1, 2], 'supplement_seqs': []}, [ref(s1)],
        {'status': 'covered', 'covered_by': 'main', 'missing_points': []}, False,
    )
    assert vk_a == vk_b and vk_a != vk_changed

    # Median block sorting: block with evidence [1, 10, 11] (median 10) sorts AFTER block with [4, 5] (median 4.5)
    b_wide = {'kind': 'paragraph', 'text': '跨段总结', 'evidence': [
        ref(source('main', 1, 'a')), ref(source('main', 10, 'b')), ref(source('main', 11, 'c')),
    ]}
    b_mid = {'kind': 'paragraph', 'text': '中段议题', 'evidence': [
        ref(source('main', 4, 'd')), ref(source('main', 5, 'e')),
    ]}
    assembled = _assemble([(r1, {'main_seqs': [1, 4, 5, 10, 11], 'supplement_seqs': []}, [])],
                          [{'blocks': [b_wide, b_mid]}], 'main', covered_ids={'c1'})
    assert [blk['text'] for blk in assembled[0]['topics'][0]['blocks']] == ['中段议题', '跨段总结']


# ===========================================================================
# 2. SOP Review 3x Speedup + Quality Hardening
# ===========================================================================


def test_sop_stage_cohesive_macro_grouping_short_backfill_empty_segment_id_and_explanation_cleaning():
    raw_rules = json.loads((Path(__file__).parents[1] / 'docs/静态SOP.json').read_text(encoding='utf-8'))
    base_rules = [r for r in raw_rules if r['enabled'] and r['ruleType'] == 'base']
    assert len(base_rules) == 13

    groups = _pack_groups(base_rules, max_points=16)
    assert 3 <= len(groups) <= 4
    assert all(sum(len(r['recognitionPoints']) for r in g) <= 16 for g in groups)

    groups_v201 = _pack_groups(base_rules)
    assert len(groups_v201) == 7
    assert all(sum(len(r['recognitionPoints']) for r in g) <= 8 for g in groups_v201)

    assert _SHORT_SEGMENT_BACKFILL_MAX_CHARS == 240

    # Empty string segment_id="" is treated as omitted and populated from authoritative segment
    seg = sop_segment(1, '已完成前舱门双人确认。')
    index, _ = _locked_segments([seg])
    resolved = _visible_refs([_Quote(phase='main', seq=1, segment_id='', quote='前舱门双人确认')], [seg], index)
    assert resolved[0]['segment_id'] == 'main-1' and resolved[0]['quote'] == '前舱门双人确认'

    # Public explanation strips synthetic P01/P02 codes (including adjacent to Chinese characters!)
    assert _clean_public_explanation('P01已覆盖，[P02] 均已完成核对；P12未提及。') == '已覆盖，均已完成核对；未提及。'


def test_recheck_context_empty_anchors_and_batched_rule_conflict_recheck_with_fallback():
    long_segs = [sop_segment(i, f'第{i}段转写讨论内容。') for i in range(1, 10)]
    # Empty anchors under tight budget MUST fall back to transcript_windows (never return []!)
    tight_rt = ModelDouble(lambda _: {}, budget=lambda payload: len(payload['segments']) <= 3)
    ctx = _recheck_context(tight_rt, long_segs, [], lambda w: {'segments': w})
    assert ctx and len(ctx) <= 3

    # Two conflicting points on the same rule merge into 1 final_conflict_recheck_batch call
    rules = [sop_rule('r1', ['要点甲', '要点乙'], mode='all')]
    parts = [sop_segment(1, '要点甲已落实。'), sop_segment(2, '要点乙已落实。')]
    q1, q2 = sop_ref(parts[0]), sop_ref(parts[1])
    prior = wire(rules, 'main', 2, {'要点甲': [q1], '要点乙': [q2]})
    final = wire(rules, 'final', 2, {})
    ops = []

    def batch_ok(payload):
        ops.append(payload['operation'])
        assert payload['operation'] == 'final_conflict_recheck_batch'
        codes = {pt['name']: pt['point_code'] for pt in payload['rules'][0]['recognitionPoints']}
        return {'points': [
            {'point_code': codes['要点甲'], **recheck_reply('covered', [q1], why='甲已确认。')},
            {'point_code': codes['要点乙'], **recheck_reply('covered', [q2], why='乙已确认。')},
        ]}

    reconciled, summary = reconcile_final(runtime=ModelDouble(batch_ok), rules=rules, segments=parts, prior=prior, final=final)
    assert ops == ['final_conflict_recheck_batch']
    assert reconciled['coverage_rate'] == 1.0
    assert summary['conflict_count'] == 2

    # When batch recheck returns invalid/missing point, automatically degrades to per-point final_conflict_recheck!
    fb_ops = []

    def batch_fallback(payload):
        fb_ops.append(payload['operation'])
        if payload['operation'] == 'final_conflict_recheck_batch':
            return {'points': []}  # invalid empty batch -> triggers per-point fallback
        pt = payload['rules'][0]['recognitionPoints'][0]['name']
        return recheck_reply('covered', [q1 if pt == '要点甲' else q2], why=f'{pt}降级单点复核通过。')

    reconciled_fb, _ = reconcile_final(runtime=ModelDouble(batch_fallback), rules=rules, segments=parts, prior=prior, final=final)
    assert fb_ops[0] == 'final_conflict_recheck_batch'
    assert fb_ops.count('final_conflict_recheck') == 2
    assert reconciled_fb['coverage_rate'] == 1.0


def test_same_non_thinking_route_skips_covered_rule_both_uncovered_rescan_but_keeps_uncovered_rule():
    # Identical non-thinking HiAgent route -> returns True
    s_same = Settings(_env_file=None, model_backend='hiagent_workflow', v07_model_thinking='disabled')
    assert _same_non_thinking_final_route(s_same) is True
    # Distinct thinking route on sop_final_review -> returns False
    s_think = Settings(
        _env_file=None, model_backend='openai', v07_model_thinking='disabled',
        sop_final_review_thinking='enabled',
    )
    assert _same_non_thinking_final_route(s_think) is False

    # End-to-end review_coverage: r_cov (mode='any', covered via 点A, missing 点B) skips deep rescan on 点B,
    # while r_uncov (entirely uncovered) STILL runs deep verification!
    r_cov = sop_rule('r_cov', ['点A', '点B'], mode='any')
    r_uncov = sop_rule('r_uncov', ['点C'], mode='all')
    segs = [sop_segment(1, '点A已确认。'), sop_segment(2, '点C已确认。')]
    prior = review(
        runtime=ModelDouble(lambda p: answer_each(p, lambda n: judgment([sop_ref(segs[0], '点A')]) if n == '点A' else judgment())),
        rules=[r_cov, r_uncov], segments=segs, phase='main', through_seq=2, phase_final=True, phase_seal=True,
    )
    deep_points = []

    class NonThinkingRuntime(ModelDouble):
        settings = s_same

        def call(self, key, prompt, payload, schema, **kwargs):
            if kwargs.get('capability') == 'sop_final_review' and payload.get('operation') == 'scan':
                deep_points.extend(pt['name'] for r in payload['rules'] for pt in r['recognitionPoints'])
            return super().call(key, prompt, payload, schema, **kwargs)

    def fast_and_deep(payload):
        if any(pt['name'] == '点C' for r in payload['rules'] for pt in r['recognitionPoints']) and len(payload['rules']) == 1:
            return answer_each(payload, lambda n: judgment([sop_ref(segs[1], '点C')]))
        return answer_each(payload, lambda n: judgment([sop_ref(segs[0], '点A')]) if n == '点A' else judgment())

    rt = NonThinkingRuntime(fast_and_deep)
    res = review_coverage(
        runtime=rt, rules=[r_cov, r_uncov], segments=segs, phase='final', through_seq=2,
        main_baseline=prior, phase_final=True, phase_seal=True,
    )
    assert deep_points == ['点C']  # 点B inside already-covered r_cov was NOT wastefully rescanned!
    assert res['covered_rule_count'] == 2


# ===========================================================================
# 3. AI Risk Interpretation Quality & Anti-False-Positive Hardening
# ===========================================================================


def test_risk_knowledge_relevance_truncation_prompt_and_contract_limit():
    filler = '【无关章节】常规客舱清洁和地面垃圾清运流程说明。' * 15
    target = '【核心条款 3.3.1.5】L4舱门双人交叉检查要求：AT3与AT4在滑梯预位前必须互查并口头确认。'
    full_text = f'{filler}\n\n{filler}\n\n{target}'
    truncated, was_truncated = truncate_knowledge(full_text, 400, keywords=['L4', '双人交叉', 'AT3', '滑梯预位'])
    assert was_truncated is True
    assert len(truncated.encode('utf-8')) <= 400
    assert '3.3.1.5' in truncated and '双人交叉检查' in truncated

    assert 'knowledge_truncated' in SYSTEM_PROMPT

    # briefing_points max_length unified to 5
    with pytest.raises(ValidationError):
        RiskInterpretResponse(
            request_id='r1', rule_id='rule-1', risk_summary='摘要',
            briefing_points=['1', '2', '3', '4', '5', '6'],
            references=[], knowledge_truncated=False,
        )


def test_risk_validator_six_precision_fixes():
    req_dict = risk_request_dict(with_knowledge=True)
    req_dict['rule']['ai_prompt'] = '重点结合舱门双人交叉检查与滑梯预位要求。请严格按要求输出JSON格式并逐条总结。'
    req_dict['flight']['departure_weather'] = '地面温度 20℃，巡航后预计 12℃，侧风 10m/s，能见度 1500m，航程 90分钟，共30名旅客。'
    req_dict['factors'].append({
        'factor_code': 'pax_ratio',
        'factor_name': '重点关注旅客比例',
        'matched_conditions': ['特殊旅客需重点关照'],
        'source_data': {'需协助旅客': 3, '重点关注旅客总数': 15},
    })
    req = RiskInterpretRequest.model_validate(req_dict)
    budgeted = assemble_budgeted_context(req)

    # Fixes 1–5 combined in one natural high-quality output -> MUST PASS!
    good = validate_risk_output(
        RiskModelOutput(
            risk_summary=(
                '本班航程 1.5小时、能见度 1.5km、侧风约 19.4kt，前后温差 8℃（重点旅客占比 20%）；'
                '3号位与 4号位须对左4门、右4门执行舱门双人交叉检查与滑梯预位确认，'
                '并在 12A登机口留意 5V/2A、3A快充及 1B类、2C级物品。'
            ),
            briefing_points=['左四门与右四门操作前由3号位和4号位交叉复核。'],
            references=['距上次操作当前舱门超过60天时，航前须安排双人交叉核对舱门预位与解除预位状态'],
        ),
        req,
        budgeted,
    )
    assert good.ok, f'unexpected violations: {good.violations}'

    # Fix 1 negative: echoing meta-instruction from ai_prompt MUST still fail!
    meta_echo = validate_risk_output(
        RiskModelOutput(
            risk_summary='请严格按要求输出JSON格式并逐条总结，关注 AT3 与 L4 门。',
            briefing_points=['复核 L4 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not meta_echo.ok and any('ai_prompt' in v for v in meta_echo.violations)

    # Fix 6 negative: dimensionless passenger count "30" MUST NOT whitelist fabricated 30kt / 30℃ / 30mm / 30%
    cross_unit = validate_risk_output(
        RiskModelOutput(
            risk_summary='AT3 关注 L4 门，现场侧风 30kt、温度 30℃、降雨 30mm、湿滑占比 30%。',
            briefing_points=['复核 L4 门。'],
            references=[],
        ),
        req,
        budgeted,
    )
    assert not cross_unit.ok
    joined = ' '.join(cross_unit.violations)
    assert '30kt' in joined and '30℃' in joined and '30mm' in joined and '30%' in joined


def test_risk_service_model_tag_and_32mb_audit_queue_byte_cap():
    settings = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        model_name='deepseek-v4-flash',
        v07_model_thinking='disabled',
        risk_interpretation_record_history=True,
    )

    class SlowStore:
        def record_run(self, **_kw):
            sleep(0.05)

    svc = RiskInterpretationService(settings, model=lambda *_a, **_kw: None, run_store=SlowStore())
    assert svc._model_tag
    assert 'hiagent_workflow' in svc._model_tag and 'deepseek-v4-flash' in svc._model_tag

    # Audit queue drops payload once cumulative queued bytes exceed 32MB cap
    async def _check_byte_cap():
        svc._ensure_audit_worker()
        svc._audit_queue_bytes = _AUDIT_QUEUE_MAX_BYTES - 10
        await svc.record_run_best_effort(
            request_id='r-overflow', rule_id='r1', rule_name='测试',
            flight_no='CZ1', flight_date='2026-12-08', status='succeeded',
            http_status=200, request_payload={'big': 'x' * 500},
        )
        assert svc._audit_queue.qsize() == 0
        assert svc._audit_queue_bytes == _AUDIT_QUEUE_MAX_BYTES - 10
        await svc.flush_audit_queue()

    asyncio.run(_check_byte_cap())


# ===========================================================================
# 4. MySQL Shared Engine Roles, Optimal Index Upgrade, and UDP Wakeup
# ===========================================================================


def test_mysql_shared_engine_roles_and_stale_index_upgrade(monkeypatch):
    from sqlalchemy.dialects import mysql

    url = 'mysql://u:p@127.0.0.1:3306/v200_pool_test'
    s_api = Store(url, role='api')
    r_api = RiskRunStore(s_api.engine, role='api')
    s_worker = Store(url, role='worker')
    s_sender = Store(url, role='sender')
    try:
        # Same process + same DSN + same role share ONE engine!
        assert s_api.engine is r_api.engine
        # Distinct roles get role-isolated engines with role quotas
        assert s_api.engine is not s_worker.engine
        assert s_worker.engine is not s_sender.engine
    finally:
        r_api.close()
        s_api.close()
        s_worker.close()
        s_sender.close()

    # Verify _drop_stale_mysql_index upgrades old column order to new optimal column order
    upgrade_store = Store('mysql://u:p@127.0.0.1:3306/v200_idx_upgrade', role='worker')
    executed = []
    existing_indexes = {
        'sop_v07_tasks': [{'name': 'ix_sop_v07_task_active_head', 'column_names': ['meeting_id', 'status', 'position']}],
        'sop_v08_outbox': [{'name': 'ix_sop_v08_outbox_unconfirmed', 'column_names': ['meeting_id', 'status', 'event_seq']}],
    }

    class FakeMySQLConn:
        dialect = mysql.dialect()

        def scalar(self, stmt, params=None):
            return 1

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append(sql)
            drop = re.match(r'DROP INDEX (\w+) ON (\w+)', sql)
            if drop:
                existing_indexes[drop.group(2)] = [
                    idx for idx in existing_indexes.get(drop.group(2), []) if idx['name'] != drop.group(1)
                ]
            create = re.match(r'CREATE INDEX (\w+) ON (\w+) \(([^)]+)\)', sql)
            if create:
                cols = [c.strip() for c in create.group(3).split(',')]
                existing_indexes.setdefault(create.group(2), []).append({'name': create.group(1), 'column_names': cols})

    class FakeInspector:
        def get_indexes(self, table_name):
            return list(existing_indexes.get(table_name, []))

    @contextmanager
    def fake_begin():
        yield FakeMySQLConn()

    monkeypatch.setattr(upgrade_store.engine, 'begin', fake_begin)
    monkeypatch.setattr(metadata, 'create_all', lambda _conn: None)
    monkeypatch.setattr('preflight_ai.platform.db_compat.inspect', lambda _conn: FakeInspector())
    monkeypatch.setattr('preflight_ai.platform.sop_v07_store.inspect', lambda _conn: FakeInspector())
    try:
        upgrade_store.setup()
        assert executed == [
            'DROP INDEX ix_sop_v07_task_active_head ON sop_v07_tasks',
            'CREATE INDEX ix_sop_v07_task_active_head ON sop_v07_tasks (status, meeting_id, position)',
            'DROP INDEX ix_sop_v08_outbox_unconfirmed ON sop_v08_outbox',
            'CREATE INDEX ix_sop_v08_outbox_unconfirmed ON sop_v08_outbox (meeting_id, event_seq, status)',
        ]
    finally:
        upgrade_store.close()


def test_udp_wakeup_drives_worker_and_sender_below_idle_poll_interval(tmp_path, monkeypatch):
    env_vars = allocate_wakeup_env()
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)

    app = api(tmp_path, v08_final_reruns=0)
    worker = Worker(app.state.service, replay_model)
    delivered = Event()

    def receive(_req):
        delivered.set()
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(app.state.service.store, http, 'https://receiver.test/results', 'tok')
        t_worker = Thread(target=worker.run, daemon=True)
        t_sender = Thread(target=sender.run, daemon=True)
        t_worker.start()
        t_sender.start()
        try:
            # Let worker and sender settle into idle backoff (>0.5s) first
            sleep(0.35)
            started = monotonic()
            with TestClient(app, headers=TOKEN) as client:
                assert open_meeting(client, 'udp-wake').status_code == 201
                assert ingest(client, 'udp-wake', [], final=True, segments=[v08_source(1, '已核对岗位。')]).status_code == 200
            assert delivered.wait(1.2), 'Worker + Sender did not wake promptly via UDP wakeup'
            elapsed = monotonic() - started
            assert elapsed < 1.2
        finally:
            worker.request_stop()
            sender.request_stop()
            t_worker.join(timeout=3.0)
            t_sender.join(timeout=3.0)
            worker.close()
            sender.close()
