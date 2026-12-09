"""Comprehensive regression tests for v2.0.2 Meeting Minutes quality upgrades (M1-M11)."""
from __future__ import annotations

import inspect

import pytest

from preflight_ai.modules.meeting_minutes import _v07_content as content_mod
from preflight_ai.modules.meeting_minutes import v07 as minutes_mod
from preflight_ai.modules.meeting_minutes._v07_content import (
    DRAFT_PROMPT,
    Block,
    DraftOutput,
    MinutesError,
    Presented,
    RouteOutput,
    SourceRef,
    _extract_sentence_excerpt,
    _find_exact_span,
    _normalize_cn_numerals,
    _validate_qa_turns,
    find_ungrounded_facts,
    public_block,
)
from preflight_ai.modules.meeting_minutes._v07_coverage import (
    locked_sources,
    review_anchors,
    supplement_rule_ids,
)
from preflight_ai.modules.meeting_minutes.v07 import (
    _PREFIX,
    _MinutesBudget,
    _arbitrate_required_anchors,
    _minutes_retry_backoff,
    _topic_segments,
    _validate_draft_output,
    _validate_route_output,
    generate,
    verified_topic_key_for,
)
from test_sop_v07_api_contract import SCHEMAS, schema_accepts
from test_sop_v07_minutes import (
    Replay,
    case_block,
    coverage,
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


# ===========================================================================
# M1 (P0): Supplement release whenever final_coverage cites supplement evidence
# ===========================================================================


def test_m1_main_covered_rule_with_supplement_final_citations_releases_supplement_blocks():
    r_macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '重点风险研判'))
    r_main_only = rule('sop-base-09', '舱门风险防控', stage='安全必讲', points=('双人确认',))
    rules = [r_macro, r_main_only]

    m1 = source('main', 1, '今天航班执飞广州，客座率九成。')
    m2 = source('main', 2, '开关舱门前必须双人交叉核对滑梯预位状态。')
    s8 = source('supplement', 1, '补录人机环管研判：本班机型B737，存在阅读灯保留故障并停靠远机位。')
    s9 = source('supplement', 2, '补录再次强调舱门操作纪律。')
    segments = [m1, m2, s8, s9]

    # Both rules were covered in main_baseline (NOT omitted).
    main_baseline = coverage(
        rules, 2, scope='main',
        claims={('sop-base-07', '航班基础信息'): [m1], ('sop-base-09', '双人确认'): [m2]},
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )
    # Independent final_coverage cites supplement s8 for sop-base-07 (mixed main+supplement),
    # while sop-base-09 only cites main m2.
    final_coverage = coverage(
        rules, 2, scope='final',
        claims={
            ('sop-base-07', '航班基础信息'): [m1],
            ('sop-base-07', '重点风险研判'): [s8],
            ('sop-base-09', '双人确认'): [m2],
        },
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )

    assert supplement_rule_ids(main_baseline, final_coverage) == {'sop-base-07'}
    sources, through = locked_sources(segments, supplement_used=True)
    anchors = review_anchors(
        rules, sources, through,
        main_baseline=main_baseline, final_coverage=final_coverage, supplement_used=True,
    )
    assert {(r['phase'], r['seq']) for r in anchors['sop-base-07']} == {('main', 1), ('supplement', 1)}
    assert {(r['phase'], r['seq']) for r in anchors['sop-base-09']} == {('main', 2)}

    work = {
        'rules': rules,
        'segments': segments,
        'meeting_info': {'flight_no': 'CZ3003', 'flight_date': '2026-12-09', 'supplement_used': True},
        'main_baseline': main_baseline,
        'final_coverage': final_coverage,
    }
    draft_flags: dict[str, bool] = {}

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1], supplement_seqs=[1]),
                route_item('sop-base-09', main_seqs=[2], supplement_seqs=[2]),
            ]}
        ident = payload['rule']['id']
        draft_flags[ident] = payload['supplement_required']
        if ident == 'sop-base-07':
            assert ('supplement', 1) in {(s['phase'], s['seq']) for s in payload['segments']}
            return {'blocks': [
                paragraph(m1, '本班执飞广州，客座率九成。'),
                paragraph(s8, '补录结合人机环管明确B737存在阅读灯保留故障且停靠远机位。'),
            ]}
        assert [s['phase'] for s in payload['segments']] == ['main']
        return {'blocks': [paragraph(m2, '强调开关舱门须双人交叉核对滑梯预位状态。')]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert draft_flags == {'sop-base-07': True, 'sop-base-09': False}
    assert topic(doc['sections'], 'sop-base-07')['blocks'][0]['evidence'] == [ref(m1)]
    assert topic(doc['supplement_sections'], 'sop-base-07')['blocks'][0]['evidence'] == [ref(s8)]
    assert [t['rule_id'] for sec in doc['supplement_sections'] for t in sec['topics']] == ['sop-base-07']


# ===========================================================================
# M2 (P0): Real-answer QA validation & deterministic degradation (0 LLM calls)
# ===========================================================================


def test_m2_qa_prompt_and_deterministic_degradation_rules():
    assert '仅 1–2 段的简短主持-组员核查确认问答' not in DRAFT_PROMPT
    assert '三轮复习/抽查收口结构' not in DRAFT_PROMPT
    assert '真实应答' in DRAFT_PROMPT
    assert '未就……作答' in DRAFT_PROMPT

    q_purser = source('main', 1, '中度以上颠簸按几声呼唤铃提醒客舱？', speaker='purser')
    a_purser_mono = source('main', 2, '大家记住中度以上颠簸要及时通报驾驶舱并暂停热饮服务。', speaker='purser')
    a_crew = source('main', 3, '中度及以上颠簸按两声呼唤铃，并立即暂停热饮服务。', speaker='crew-1')
    q_oxy = source('main', 4, '手提式氧气瓶的数量、放行标准和使用时间分别是多少？', speaker='purser')
    a_oxy_crew = source('main', 5, '前后舱均有配备，压力指针在绿区即可放行。', speaker='crew-2')
    q_nospeaker = source('main', 6, '灭火瓶压力表怎么检查？', speaker=None)
    a_nospeaker_other_seq = source('main', 7, '确认指针处于绿区且铅封完好。', speaker=None)
    all_segs = [q_purser, a_purser_mono, a_crew, q_oxy, a_oxy_crew, q_nospeaker, a_nospeaker_other_seq]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}
    shown = Presented(all_segs, sources)

    # 1a) Same-speaker same-seq fake QA (dialogue) -> shrinks to single valid question (dialogue)
    fake_same_seq = public_block(Block.model_validate(qa(
        '颠簸呼唤铃同段',
        [
            turn('question', q_purser, '询问中度以上颠簸按几声呼唤铃？'),
            turn('answer', q_purser, '组员回应两声铃。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    degraded_same = _validate_qa_turns(fake_same_seq, sources)
    assert degraded_same['kind'] == 'qa'
    assert degraded_same['source_mode'] == 'dialogue'
    assert len(degraded_same['turns']) == 1 and degraded_same['turns'][0]['role'] == 'question'
    assert degraded_same['evidence'] == [ref(q_purser)]

    # 1b) SM-03: Same-speaker distinct-seq monologue (dialogue) -> converts to paragraph preserving [1, 2]
    fake_mono = public_block(Block.model_validate(qa(
        '颠簸呼唤铃',
        [
            turn('question', q_purser, '询问中度以上颠簸按几声呼唤铃？'),
            turn('answer', a_purser_mono, '组员回应两声铃并暂停热饮服务。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    degraded_mono = _validate_qa_turns(fake_mono, sources)
    assert degraded_mono['kind'] == 'paragraph'
    assert [c['seq'] for c in degraded_mono['evidence']] == [1, 2]

    # 2) Same-speaker monologue summarized QA -> degrades to paragraph preserving merged evidence
    fake_sum = public_block(Block.model_validate(qa(
        '颠簸归纳',
        [
            turn('question', q_purser, '询问中度以上颠簸呼唤铃要求。'),
            turn('answer', a_purser_mono, '要求中度以上颠簸及时通报驾驶舱并暂停热饮。'),
        ],
        mode='summarized', include_top_evidence=False,
    )), shown)
    degraded_sum = _validate_qa_turns(fake_sum, sources)
    assert degraded_sum['kind'] == 'paragraph'
    assert [c['seq'] for c in degraded_sum['evidence']] == [1, 2]

    # 3) Ungrounded / rewritten question (01-08: asks quantity/release/time, rewritten as storage location) -> paragraph!
    rewritten_q = public_block(Block.model_validate(qa(
        '氧气瓶抽查',
        [
            turn('question', q_oxy, '氧气瓶存放位置在哪里？'),
            turn('answer', a_oxy_crew, '说明前后舱配备情况及绿区放行标准。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    degraded_rewritten = _validate_qa_turns(rewritten_q, sources)
    assert degraded_rewritten['kind'] == 'paragraph'
    assert [c['seq'] for c in degraded_rewritten['evidence']] == [4, 5]

    # 4) Different speaker real answer with grounded question -> preserved unchanged as qa!
    real_qa = public_block(Block.model_validate(qa(
        '颠簸呼唤铃抽查',
        [
            turn('question', q_purser, '提问中度以上颠簸按几声呼唤铃提醒客舱？'),
            turn('answer', a_crew, '组员答复按两声呼唤铃并暂停热饮服务。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    kept_qa = _validate_qa_turns(real_qa, sources)
    assert kept_qa == real_qa

    # 5) Missing speaker_id fallback: same seq degrades, different seq preserved!
    nospeaker_same_seq = public_block(Block.model_validate(qa(
        '同段无发言人假答',
        [
            turn('question', q_nospeaker, '提问灭火瓶压力表怎么检查？'),
            turn('answer', q_nospeaker, '压力表在绿区。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert len(_validate_qa_turns(nospeaker_same_seq, sources)['turns']) == 1

    nospeaker_diff_seq = public_block(Block.model_validate(qa(
        '异段无发言人实答',
        [
            turn('question', q_nospeaker, '提问灭火瓶压力表怎么检查？'),
            turn('answer', a_nospeaker_other_seq, '确认指针处于绿区且铅封完好。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert len(_validate_qa_turns(nospeaker_diff_seq, sources)['turns']) == 2


def test_m2_degrades_fake_qa_in_generate_without_extra_llm_call():
    q = source('main', 1, '中度以上颠簸几声呼唤铃？', speaker='purser')
    work = data([rule('turb', '颠簸防控', stage='安全必讲')], [q], claims={('turb', '确认'): [q]}, origins={'turb': 'main'})
    draft_calls = [0]

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('turb', main_seqs=[1])]}
        draft_calls[0] += 1
        return {'blocks': [qa(
            '颠簸铃声',
            [
                turn('question', q, '提问中度以上颠簸几声呼唤铃？'),
                turn('answer', q, '组员回应需要及时提醒客舱。'),
            ],
            mode='dialogue', include_top_evidence=False,
        )]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert draft_calls[0] == 1  # NO extra retry LLM call!
    blk, = topic(doc['sections'], 'turb')['blocks']
    assert blk['kind'] == 'qa' and len(blk['turns']) == 1 and blk['turns'][0]['role'] == 'question'


# ===========================================================================
# M3 & M4 (P0/P1): Zero prompt/rule hallucination + factual anchoring check
# ===========================================================================


def test_m3_prompt_has_placeholders_and_factual_anchoring_catches_hallucinations():
    assert '三人灭火小组' not in DRAFT_PROMPT
    assert '【事件经过' in DRAFT_PROMPT and '【处置要求' in DRAFT_PROMPT
    assert 'recognitionPrompt' in DRAFT_PROMPT and '仅用于界定' in DRAFT_PROMPT

    s_fire = source('main', 1, '发生火情时三号位立即启动灾灭火小组，其他组员维持客舱秩序。')
    s_asr = source('main', 2, '今天执飞30R机型，全员九测合格，前舱确认两个灭火瓶，预计八点零五分登机。')
    sources = {('main', s['segment_id'], s['seq']): s for s in (s_fire, s_asr)}

    # Hallucinated "三人灭火小组" MUST be caught even though "三号位" has digit 3!
    blk_halluc = {
        'kind': 'paragraph',
        'text': '发生火情时立即成立三人灭火小组，执飞B737机型，二号位配合维持客舱秩序。',
        'evidence': [ref(s_fire)],
    }
    missing = find_ungrounded_facts(blk_halluc, sources)
    assert '3人' in missing
    assert 'B737' in missing
    assert '2号' in missing

    # Valid ASR normalization (30R -> 32R, 九测 -> 酒测), item unit paraphrase (两个 -> 2具), clock (八点零五分 -> 08:05) pass!
    blk_valid = {
        'kind': 'paragraph',
        'text': '本班执飞32R机型，全员酒测合格，前舱配备2具灭火瓶，预计08:05登机，第一时间落实检查。',
        'evidence': [ref(s_asr)],
    }
    assert find_ungrounded_facts(blk_valid, sources) == []


def test_m3_hallucination_triggers_retry_and_strips_offending_sentence_on_final_attempt(caplog):
    s_fire = source('main', 1, '发生火情时迅速启动灾灭火小组，其他组员做好客舱秩序维持工作。')
    work = data([rule('lithium', '锂电池风险管控', stage='安全必讲')], [s_fire],
                claims={('lithium', '确认'): [s_fire]}, origins={'lithium': 'main'})

    # Case 1: Retries with concrete feedback naming ungrounded token and recovers on retry 1
    seen_errors = []

    def recover(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('lithium', main_seqs=[1])]}
        if payload['operation'] == 'minutes_draft':
            return {'blocks': [paragraph(s_fire, '发生火情时立即成立三人灭火小组，其他组员维持客舱秩序。')]}
        seen_errors.extend(payload['validation_errors'])
        return {'blocks': [paragraph(s_fire, '发生火情时迅速启动灭火处置并做好客舱秩序维持。')]}

    doc1 = generate(runtime=Replay(recover), align_final_evidence=True, **work)
    assert any('3人' in msg for msg in seen_errors)
    assert '三人' not in topic(doc1['sections'], 'lithium')['blocks'][0]['text']

    # Case 2: Persistent hallucination in one sentence -> final attempt strips ONLY offending sentence!
    def stubborn(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('lithium', main_seqs=[1])]}
        return {'blocks': [paragraph(
            s_fire,
            '发生火情时立即成立三人灭火小组。其他组员做好客舱秩序维持工作。',
        )]}

    caplog.clear()
    with caplog.at_level('WARNING'):
        doc2 = generate(runtime=Replay(stubborn), align_final_evidence=True, **work)
    assert schema_accepts(doc2, SCHEMAS['MinutesDocument'])
    cleaned_text = topic(doc2['sections'], 'lithium')['blocks'][0]['text']
    assert '三人' not in cleaned_text
    assert '客舱秩序维持' in cleaned_text
    assert any('minutes_factual_hallucination_stripped' in rec.getMessage() for rec in caplog.records)


# ===========================================================================
# M5 (P1): Unreferenced substantive segment backfill into __other__
# ===========================================================================


def test_m5_unreferenced_substantive_segments_backfilled_and_chitchat_allowed_empty(caplog):
    r1 = rule('door', '舱门风险防控', stage='安全必讲')
    s1 = source('main', 1, '开关舱门必须双人交叉核对滑梯预位。')
    s_missed = source('main', 2, '另外通知大家，今天落地后协作室将进行消防设施例行巡检，请勿遗留私人物品在桌面上。')
    s_short = source('main', 3, '好的收到没问题。')
    assert len(s_missed['text']) >= 25 and len(s_short['text']) < 25

    work = data([r1], [s1, s_missed, s_short], claims={('door', '确认'): [s1]}, origins={'door': 'main'})
    other_payloads = []

    def respond_substantive(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1])]}
        if payload['rule'] is not None:
            return {'blocks': [paragraph(s1, '强调开关舱门须双人交叉核对滑梯预位。')]}
        other_payloads.append(payload)
        return {'blocks': [paragraph(s_missed, '通知落地后协作室将开展消防设施巡检，请勿遗留私人物品。')]}

    doc = generate(runtime=Replay(respond_substantive), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert len(other_payloads) == 1
    assert other_payloads[0]['routed_seqs']['main'] == [2]  # s_short (<25 chars) excluded!
    other_blk, = topic(doc['sections'], None)['blocks']
    assert other_blk['evidence'] == [ref(s_missed)]

    # Pure chitchat unreferenced segment (>=25 chars): returning blocks=[] is accepted cleanly (no retry waste) and logged!
    s_chitchat = source('main', 2, '各位同事大家好今天辛苦大家了我们先把茶杯收一收马上就准备正式开始今天的航前协作会吧。')
    work_chat = data([r1], [s1, s_chitchat], claims={('door', '确认'): [s1]}, origins={'door': 'main'})
    other_calls = [0]

    def respond_chitchat(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1])]}
        if payload['rule'] is not None:
            return {'blocks': [paragraph(s1, '强调开关舱门须双人交叉核对滑梯预位。')]}
        other_calls[0] += 1
        return {'blocks': []}

    caplog.clear()
    with caplog.at_level('INFO'):
        doc_chat = generate(runtime=Replay(respond_chitchat), align_final_evidence=True, **work_chat)
    assert other_calls[0] == 1
    assert all(t['rule_id'] is not None for sec in doc_chat['sections'] for t in sec['topics'])
    assert any('minutes_backfill_empty' in rec.getMessage() for rec in caplog.records)

    # Budget < 2 remaining skips backfill cleanly with warning
    class TightBudgetReplay(Replay):
        minutes_soft_budget = 3  # 1 route + 1 sop draft = 2 used, 1 remaining (<2) -> skip backfill!

    caplog.clear()
    with caplog.at_level('WARNING'):
        doc_budget = generate(runtime=TightBudgetReplay(respond_substantive), align_final_evidence=True, **work)
    assert all(t['rule_id'] is not None for sec in doc_budget['sections'] for t in sec['topics'])
    assert any('minutes_backfill_skipped_budget' in rec.getMessage() for rec in caplog.records)


# ===========================================================================
# M6 (P1): Macro overview (07) dedup against specialized rules
# ===========================================================================


def test_m6_macro_cross_topic_dedup_drops_specialized_duplicate_and_keeps_macro_fact(caplog):
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '重点风险'))
    lithium = rule('sop-base-11', '锂电池风险管控', stage='安全必讲', points=('锂电池防控',))
    s_flight = source('main', 1, '今天执飞深圳，预计起飞十点十分，客座率九成。')
    s_lith = source('main', 2, '强调客舱内严禁使用充电宝给手机充电，发现锂电池冒烟立即控制并报告。')

    eff_req, opt_anchors = _arbitrate_required_anchors(
        [macro, lithium],
        {'sop-base-07': [ref(s_flight), ref(s_lith)], 'sop-base-11': [ref(s_lith)]},
        routed_main={'sop-base-07': {1, 2}, 'sop-base-11': {2}},
        routed_supp={'sop-base-07': set(), 'sop-base-11': set()},
    )
    assert [r['seq'] for r in eff_req['sop-base-07']] == [1]
    assert [r['seq'] for r in opt_anchors['sop-base-07']] == [2]

    work = data(
        [macro, lithium], [s_flight, s_lith],
        claims={
            ('sop-base-07', '航班基础信息'): [s_flight],
            ('sop-base-07', '重点风险'): [s_lith],
            ('sop-base-11', '锂电池防控'): [s_lith],
        },
        origins={'sop-base-07': 'main', 'sop-base-11': 'main'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1, 2]),
                route_item('sop-base-11', main_seqs=[2]),
            ]}
        if payload['rule']['id'] == 'sop-base-07':
            return {'blocks': [
                paragraph(s_flight, '本班执飞深圳，预计十点十分起飞，客座率九成。'),
                # Duplicate expansion of lithium rule's fact on specialized-required s_lith -> MUST be deduped!
                paragraph(s_lith, '强调客舱内严禁使用充电宝给手机充电，发现锂电池冒烟立即控制并报告。'),
            ]}
        return {'blocks': [paragraph(s_lith, '要求客舱内严禁使用充电宝充电，发现锂电池冒烟立即控制并报告。')]}

    caplog.clear()
    with caplog.at_level('INFO'):
        doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    macro_blocks = topic(doc['sections'], 'sop-base-07')['blocks']
    assert len(macro_blocks) == 1 and macro_blocks[0]['evidence'] == [ref(s_flight)]
    assert any('minutes_macro_cross_topic_deduped' in rec.getMessage() for rec in caplog.records)


# ===========================================================================
# M7 (P1) & M8 (P1): Empty draft rejection, deterministic fallback & <=40 soft budget
# ===========================================================================


def test_m7_empty_draft_rejected_until_final_attempt_when_no_required_anchors(caplog):
    s1 = source('main', 1, '已确认核对事项。')
    s_other = source('main', 2, '散会后注意锁好协作室门窗。')
    work = data([rule('r1', '规则一')], [s1, s_other], claims={('r1', '确认'): [s1]}, origins={'r1': 'main'})
    other_attempts = [0]

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('r1', main_seqs=[1]),
                route_item(None, main_seqs=[2]),
            ]}
        if payload['rule'] is not None:
            return {'blocks': [paragraph(s1, '已确认核对事项。')]}
        other_attempts[0] += 1
        if other_attempts[0] == 1:
            return {'blocks': []}  # Must be rejected with EMPTY_DRAFT and retried!
        assert any('EMPTY_DRAFT' in err for err in payload['validation_errors'])
        return {'blocks': []}  # Still empty on retries -> accepted on final retry (attempt 4) with log!

    caplog.clear()
    with caplog.at_level('WARNING'):
        doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert other_attempts[0] == 4
    assert any('minutes_draft_empty_accepted' in rec.getMessage() for rec in caplog.records)
    assert '仅当本议题 segments 全部为寒暄/无关内容且 coverage_evidence 为空时' in DRAFT_PROMPT


def test_m8_soft_budget_strictly_caps_calls_at_40_and_succeeds_with_degraded_blocks():
    # 15 covered rules; mock returns invalid output on EVERY draft call -> MUST stay <= 40 calls and succeed!
    rules = [rule(f'r{i:02d}', f'必讲议题{i}', stage='安全必讲') for i in range(1, 16)]
    segs = [source('main', i, f'已完成第{i}项必讲安全内容确认与复核。') for i in range(1, 16)]
    claims = {(f'r{i:02d}', '确认'): [segs[i - 1]] for i in range(1, 16)}
    origins = {f'r{i:02d}': 'main' for i in range(1, 16)}
    work = data(rules, segs, claims=claims, origins=origins)

    class SoftBudgetReplay(Replay):
        minutes_soft_budget = 40

    def always_bad_draft(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item(f'r{i:02d}', main_seqs=[i]) for i in range(1, 16)]}
        return {'blocks': []}  # Invalid empty draft every single time!

    replay = SoftBudgetReplay(always_bad_draft)
    doc = generate(runtime=replay, align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert len(replay.calls) <= 40
    assert doc['summary']['degraded'] is True
    assert doc['summary']['degraded_topic_count'] == 15
    assert len(doc['summary']['degraded_topic_ids']) == 15
    # Every single covered topic has a deterministic grounded paragraph block covering its required anchor!
    rendered_ids = {t['rule_id'] for sec in doc['sections'] for t in sec['topics']}
    assert rendered_ids == {f'r{i:02d}' for i in range(1, 16)}

    # Verify _minutes_retry_backoff returns False when remaining <= pending_required
    budget = _MinutesBudget(10)
    budget.set_pending_required(5)
    for _ in range(5):
        assert budget.try_consume() is True
    assert budget.remaining() == 5
    assert _minutes_retry_backoff(Replay(always_bad_draft), 0, budget=budget) is False


# ===========================================================================
# M9 (P1): Exact match priority across citable_entries before fuzzy on declared seq
# ===========================================================================


def test_m9_exact_match_in_other_citable_segment_wins_over_fuzzy_declared_seq(caplog):
    s12 = source('main', 12, '灭火瓶在哪里')
    s13 = source('main', 13, '灭火瓶在前舱哪里')
    s14 = source('main', 14, '请大家核对客舱灭火瓶在哪里存放与检查')
    s15 = source('main', 15, '请大家核对客舱灭火瓶在前舱哪里存放与检查')
    all_segs = [s12, s13, s14, s15]
    shown = Presented(all_segs, {('main', s['segment_id'], s['seq']): s for s in all_segs})

    # Plan test case: declared 12, quotes exact text of 13 -> MUST resolve to 13 and log evidence_seq_corrected!
    caplog.clear()
    with caplog.at_level('INFO'):
        ev = shown.evidence([SourceRef(phase='main', seq=12, quote='灭火瓶在前舱哪里')], 'main')
    assert len(ev) == 1 and ev[0]['seq'] == 13 and ev[0]['quote'] == '灭火瓶在前舱哪里'
    assert any('evidence_seq_corrected' in rec.getMessage() for rec in caplog.records)

    # Fuzzy-shadowed longer pair: declared 14 would fuzzy-match >=0.82, but exact match exists uniquely in 15 -> 15 wins!
    caplog.clear()
    with caplog.at_level('INFO'):
        ev2 = shown.evidence([SourceRef(phase='main', seq=14, quote='客舱灭火瓶在前舱哪里存放与检查')], 'main')
    assert len(ev2) == 1 and ev2[0]['seq'] == 15
    assert any('evidence_seq_corrected' in rec.getMessage() for rec in caplog.records)


# ===========================================================================
# M10 (P2) a-h: Macro conversion, >260 clamp, retry overflow, multi-window, QA norm, shared excerpt
# ===========================================================================


def test_m10a_macro_rule_qa_and_case_deterministically_converted_to_paragraph():
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息')
    s1 = source('main', 1, '今天执飞成都，机型A320，预计飞行两小时。', speaker='leader')
    s2 = source('main', 2, '收到，已了解本班天气与备降场信息。', speaker='crew-1')
    work = data([macro], [s1, s2], claims={('sop-base-07', '确认'): [s1]}, origins={'sop-base-07': 'main'})

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('sop-base-07', main_seqs=[1, 2])]}
        return {'blocks': [
            qa('航班问答', [
                turn('question', s1, '今天执飞成都A320预计飞行两小时。'),
                turn('answer', s2, '组员确认了解本班天气与备降场信息。'),
            ], mode='dialogue', include_top_evidence=False),
            case_block('风险案例', text='重点关注本班天气变化。', evidence=[source_ref(s2)]),
        ]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    blocks = topic(doc['sections'], 'sop-base-07')['blocks']
    assert all(blk['kind'] == 'paragraph' for blk in blocks)
    assert [c['seq'] for c in blocks[0]['evidence']] == [1, 2]


def test_m10b_over_260_anchor_span_strictly_clamped_to_260():
    long_clause = '这是一段没有句号的超长连续口播内容' + '甲' * 320 + '末尾核对结束'
    assert len(long_clause) > 320
    excerpt = _extract_sentence_excerpt(long_clause, 0, len(long_clause))
    assert len(excerpt) <= 260
    assert excerpt in long_clause
    assert excerpt.startswith('这是一段没有句号的超长连续口播内容')


def test_m10c_retry_payload_context_overflow_falls_back_cleanly_instead_of_context_limit():
    s1 = source('main', 1, '已确认一号位负责前舱门双人核对。')
    work = data([rule('door', '舱门分工')], [s1], claims={('door', '确认'): [s1]}, origins={'door': 'main'})

    class RetryOverflowReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') == 'minutes_draft_retry':
                return False
            return super().fits(prompt, payload, schema)

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1])]}
        # Attempt 0 misses required anchor -> retry payload overflows context -> M10c falls back to M7 instead of raising!
        return {'blocks': []}

    doc = generate(runtime=RetryOverflowReplay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert doc['summary']['degraded'] is True
    assert topic(doc['sections'], 'door')['blocks'][0]['evidence'] == [ref(s1)]


def test_m10d_multi_window_filters_optional_and_routed_seqs_and_keeps_qa_pairs_together():
    s1 = source('main', 1, '开场强调岗位检查纪律。', speaker='leader')
    s2 = source('main', 2, '请说明前舱灭火瓶在哪里？', speaker='leader')
    s3 = source('main', 3, '前舱配备两具海伦灭火瓶，压力指针在绿区。', speaker='crew-1')
    # Add speaker_ref as _prepare_inputs does
    inp1 = {**s1, 'speaker_ref': 1}
    inp2 = {**s2, 'speaker_ref': 1}
    inp3 = {**s3, 'speaker_ref': 2}
    by_pos = {('main', 1): inp1, ('main', 2): inp2, ('main', 3): inp3}

    class TwoSegWindowReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
                return len(payload['segments']) <= 2
            return super().fits(prompt, payload, schema)

    # Without Q->A boundary preservation, [1, 2, 3] with window=2 would split [1, 2] | [3], splitting Q(2) from A(3)!
    # With M10d, it MUST split [1] | [2, 3] so Q(2) and A(3) stay together!
    windows, _ = _topic_segments(
        TwoSegWindowReplay(lambda k, p: {}),
        DRAFT_PROMPT,
        {'operation': 'minutes_draft', 'routed_seqs': {'main': [1, 2, 3], 'supplement': []}},
        [1, 2, 3], [], [ref(s1)], by_pos,
    )
    assert [[seg['seq'] for seg in w] for w in windows] == [[1], [2, 3]]

    # Per-window optional_anchors & routed_seqs filtering in generate()
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班', '风险'))
    door = rule('sop-base-09', '舱门风险防控', stage='安全必讲')
    work = data(
        [macro, door], [s1, s2, s3],
        claims={
            ('sop-base-07', '航班'): [s1],
            ('sop-base-07', '风险'): [s3],
            ('sop-base-09', '确认'): [s3],
        },
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )
    macro_win_payloads = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1, 2, 3]),
                route_item('sop-base-09', main_seqs=[3]),
            ]}
        if payload['rule']['id'] == 'sop-base-07':
            macro_win_payloads.append(payload)
            win_seqs = [s['seq'] for s in payload['segments']]
            assert payload['routed_seqs']['main'] == win_seqs
            if 3 not in win_seqs:
                assert 'optional_anchors' not in payload
            else:
                assert [c['seq'] for c in payload['optional_anchors']] == [3]
            first_seg = {1: s1, 2: s2, 3: s3}[win_seqs[0]]
            return {'blocks': [paragraph(first_seg, first_seg['text'])]}
        return {'blocks': [paragraph(s3, '确认前舱两具灭火瓶压力在绿区。')]}

    doc = generate(runtime=TwoSegWindowReplay(respond), align_final_evidence=True, **work)
    assert len(macro_win_payloads) == 2
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])


def test_m10e_m10f_m10g_qa_symmetric_norm_and_prompt_guards():
    assert '前后一致' in DRAFT_PROMPT and '保留原文主语' in DRAFT_PROMPT
    assert '不得过度归类为 case' in DRAFT_PROMPT

    q = source('main', 1, '灭火瓶位置在哪里？', speaker='leader')
    a = source('main', 2, '前舱两具、后舱三具。', speaker='crew-1')
    shown = Presented([q, a], {('main', q['segment_id'], 1): q, ('main', a['segment_id'], 2): a})

    # Missing source_mode defaults to 'dialogue'; redundant text alongside turns is dropped cleanly!
    rendered = public_block(Block.model_validate({
        'phase': 'main',
        'kind': 'qa',
        'title': '灭火瓶位置',
        'text': '多余顶层摘要文本',
        'turns': [turn('question', q, '灭火瓶位置在哪里？'), turn('answer', a, '前舱两具、后舱三具。')],
    }), shown)
    assert rendered['source_mode'] == 'dialogue'
    assert 'text' not in rendered
    assert len(rendered['turns']) == 2


def test_m10h_shared_segment_across_topics_prefers_focused_anchor_sentence_window():
    s_shared = source(
        'main', 1,
        '今天执飞上海虹桥，机型A321，客座率九成，天气晴朗无雷雨。另外开关舱门前必须由双人交叉核对滑梯预位状态，确认无误后再拉动操作手柄。',
    )
    assert len(s_shared['text']) <= 260
    r_macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息')
    r_door = rule('sop-base-09', '舱门风险防控', stage='安全必讲')
    work = data(
        [r_macro, r_door], [s_shared],
        claims={('sop-base-07', '确认'): [s_shared], ('sop-base-09', '确认'): [s_shared]},
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1]),
                route_item('sop-base-09', main_seqs=[1]),
            ]}
        if payload['rule']['id'] == 'sop-base-07':
            return {'blocks': [{
                'phase': 'main', 'kind': 'paragraph', 'text': '本班执飞上海虹桥，A321机型，客座率九成。',
                'evidence': [{'phase': 'main', 'seq': 1, 'quote': '今天执飞上海虹桥，机型A321，客座率九成'}],
            }]}
        return {'blocks': [{
            'phase': 'main', 'kind': 'paragraph', 'text': '强调开关舱门前须双人交叉核对滑梯预位状态。',
            'evidence': [{'phase': 'main', 'seq': 1, 'quote': '双人交叉核对滑梯预位状态，确认无误后再拉动操作手柄'}],
        }]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    macro_quote = topic(doc['sections'], 'sop-base-07')['blocks'][0]['evidence'][0]['quote']
    door_quote = topic(doc['sections'], 'sop-base-09')['blocks'][0]['evidence'][0]['quote']
    assert '上海虹桥' in macro_quote and '滑梯预位' not in macro_quote
    assert '滑梯预位' in door_quote and '上海虹桥' not in door_quote


# ===========================================================================
# M11 (P3): Cleanup, Stage 1.5 ellipsis block, route unknown salvage, topic key, CN numerals, v12
# ===========================================================================


def test_m11_cleanup_stage15_ellipsis_route_salvage_topic_key_cn_numerals_and_prefix(caplog):
    # 1) _PREFIX bumped to minutes/v12 & dead symbols removed
    assert _PREFIX == 'minutes/v12'
    for dead_v07 in ('_build_batch_payload', '_is_batch_eligible', '_BATCH_MAX_SEGMENTS', '_BATCH_MAX_TOPICS', 'pre_route_meeting'):
        assert not hasattr(minutes_mod, dead_v07)
    for dead_content in ('BatchDraftOutput', 'TopicDraft', '_BATCH_DRAFT_PROMPT_BASE', 'BATCH_DRAFT_PROMPT', 'build_batch_draft_prompt'):
        assert not hasattr(content_mod, dead_content)
    gen_params = inspect.signature(generate).parameters
    assert 'precomputed_routes' not in gen_params and 'prelaunched_drafts' not in gen_params

    # 2) Stage 1.5 neighbor path rejects ellipsis two-part anchors (while normal citable allows them)
    s1 = source('main', 1, '主议题段确认灭火瓶位置。')
    s2_neighbor = source('main', 2, '前舱海伦灭火瓶需拔出保险销，经过充分核对后对准火源根部喷射冷却。')
    all_sources = {('main', s['segment_id'], s['seq']): s for s in (s1, s2_neighbor)}
    assert _find_exact_span('前舱海伦灭火瓶...对准火源根部喷射', s2_neighbor['text'], allow_ellipsis=True) is not None
    assert _find_exact_span('前舱海伦灭火瓶...对准火源根部喷射', s2_neighbor['text'], allow_ellipsis=False) is None
    shown = Presented([s1], all_sources, context_segments=[s2_neighbor])
    with pytest.raises(MinutesError) as err_ellipsis:
        shown.evidence([SourceRef(phase='main', seq=2, quote='前舱海伦灭火瓶...对准火源根部喷射')], 'main')
    assert err_ellipsis.value.code == 'INVALID_EVIDENCE'

    # 3) Route final-retry salvage drops unknown rule_id alongside valid routes with hash-only warning log
    out_mixed = RouteOutput.model_validate({'routes': [
        route_item('r1', main_seqs=[1]),
        route_item('UNKNOWN_SECRET_RULE_ID', main_seqs=[1]),
    ]})
    cleaned_strict, errs_strict = _validate_route_output(out_mixed, {'r1'}, False, {1}, set(), salvage_invalid_seqs=False)
    assert errs_strict
    caplog.clear()
    with caplog.at_level('WARNING'):
        cleaned_salv, errs_salv = _validate_route_output(out_mixed, {'r1'}, False, {1}, set(), salvage_invalid_seqs=True)
    assert not errs_salv and [c['rule_id'] for c in cleaned_salv] == ['r1']
    assert any('minutes_route_salvaged_unknown_rule_ids' in r.getMessage() for r in caplog.records)
    assert all('UNKNOWN_SECRET_RULE_ID' not in r.getMessage() for r in caplog.records)

    # 4) verified_topic_key_for incorporates route_notes, sibling_covered_topics, and asr_glossary
    r1 = rule('r1', '舱门风险防控')
    base_entry = {'main_seqs': [1], 'supplement_seqs': [], 'notes': '提示A'}
    diff_notes = {'main_seqs': [1], 'supplement_seqs': [], 'notes': '提示B'}
    k0 = verified_topic_key_for('minutes/v12/aligned', r1, base_entry, [ref(s1)],
                                sibling_covered_topics=['议题甲'], asr_glossary={'甲': '乙'})
    k_notes = verified_topic_key_for('minutes/v12/aligned', r1, diff_notes, [ref(s1)],
                                     sibling_covered_topics=['议题甲'], asr_glossary={'甲': '乙'})
    k_sibs = verified_topic_key_for('minutes/v12/aligned', r1, base_entry, [ref(s1)],
                                    sibling_covered_topics=['议题乙'], asr_glossary={'甲': '乙'})
    k_gloss = verified_topic_key_for('minutes/v12/aligned', r1, base_entry, [ref(s1)],
                                     sibling_covered_topics=['议题甲'], asr_glossary={'甲': '丙'})
    assert len({k0, k_notes, k_sibs, k_gloss}) == 4

    # 5) CN numeral normalization symmetry & time/decimal accuracy
    assert _normalize_cn_numerals('一样')[0] == '一样'
    assert _normalize_cn_numerals('不一样')[0] == '不一样'
    assert _normalize_cn_numerals('第一时间逐一核对')[0] == '第一时间逐一核对'
    assert _normalize_cn_numerals('八点零五分')[0] == '8点05分'
    assert _normalize_cn_numerals('八点五分')[0] == '8点5分'
    assert _normalize_cn_numerals('八点十分')[0] == '8点10分'
    assert _normalize_cn_numerals('十点半')[0] == '10点半'
    assert _normalize_cn_numerals('三点五')[0] == '3.5'
    assert _normalize_cn_numerals('三点一四')[0] == '3.14'
    assert _normalize_cn_numerals('零点五米')[0] == '0.5米'
    assert _normalize_cn_numerals('十分重要，十分钟后出发')[0] == '十分重要，10分钟后出发'


# ===========================================================================
# Fix Round 1 Regression Tests (SM-03, SM-04, SM-05, SM-06, SM-07, SM-11, SM-13)
# ===========================================================================


def test_sm03_qa_validation_preserves_distinct_seq_and_validates_per_round_q():
    s1 = source('main', 1, '请问灭火瓶压力表如何检查？', speaker='purser')
    s2 = source('main', 2, '指针处于绿区且铅封完好即正常。', speaker='purser')
    s3 = source('main', 3, '那如果灭火瓶压力偏低需要怎么报修？', speaker='crew-1')
    s4 = source('main', 4, '发现压力偏低立即通知机务并记录在客舱记录本。', speaker='purser')
    s5 = source('main', 5, '后舱海伦灭火瓶存放位置在哪？', speaker=None)
    s6 = source('main', 6, '在后舱最后排右侧储物柜内。', speaker=None)
    s7 = source('main', 7, '氧气瓶压力放行标准是多少？', speaker=None)
    all_segs = [s1, s2, s3, s4, s5, s6, s7]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}
    shown = Presented(all_segs, sources, shared_positions={('main', 5)})

    # 1) Shared iPad mic (same speaker, distinct required seq=2) converts to paragraph -> ZERO retry / NO M7 degradation!
    work = data(
        [rule('r_ext', '灭火瓶检查', stage='安全必讲')],
        [s1, s2],
        claims={('r_ext', '确认'): [s1, s2]},
        origins={'r_ext': 'main'},
    )
    draft_calls = [0]

    def respond_shared_mic(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('r_ext', main_seqs=[1, 2])]}
        draft_calls[0] += 1
        return {'blocks': [qa(
            '灭火瓶检查问答',
            [
                turn('question', s1, '提问灭火瓶压力表如何检查？'),
                turn('answer', s2, '答复指针处于绿区且铅封完好即正常。'),
            ],
            mode='dialogue', include_top_evidence=False,
        )]}

    doc = generate(runtime=Replay(respond_shared_mic), align_final_evidence=True, **work)
    assert draft_calls[0] == 1
    assert 'summary' not in doc
    blk, = topic(doc['sections'], 'r_ext')['blocks']
    assert blk['kind'] == 'paragraph'
    assert [c['seq'] for c in blk['evidence']] == [1, 2]

    # 2) Multi-round: crew asks Q2, purser answers A2 -> validated against round_q (crew-1), MUST be preserved as QA!
    crew_followup = public_block(Block.model_validate(qa(
        '灭火瓶与报修多轮问答',
        [
            turn('question', s1, '提问灭火瓶压力表如何检查？'),
            turn('answer', s3, '组员回应并追问压力偏低如何报修。'),
            turn('question', s3, '询问灭火瓶压力偏低需要怎么报修？'),
            turn('answer', s4, '乘务长答复发现压力偏低立即通知机务并记录。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert _validate_qa_turns(crew_followup, sources)['kind'] == 'qa'
    assert len(_validate_qa_turns(crew_followup, sources)['turns']) == 4

    # 3) Multi-round with speaker_id=None: Round 2 fake same-seq answer [Q2(7), A2(7)] caught against Q2, not Q1!
    nospeaker_r2_fake = public_block(Block.model_validate(qa(
        '设备抽查',
        [
            turn('question', s5, '提问后舱海伦灭火瓶存放位置？'),
            turn('answer', s6, '答复在后舱最后排右侧储物柜内。'),
            turn('question', s7, '提问氧气瓶压力放行标准是多少？'),
            turn('answer', s7, '指针在绿区。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    fixed = _validate_qa_turns(nospeaker_r2_fake, sources, shared_positions={('main', 5)})
    assert fixed['kind'] == 'qa'
    assert [t['role'] for t in fixed['turns']] == ['question', 'answer', 'question']
    assert [c['seq'] for c in fixed['evidence']] == [5, 6, 7]


@pytest.mark.parametrize(
    ('spoken_src', 'short_quote', 'formal_q'),
    [
        (
            '哎，二号，那个水密瓶在你们后边哪块放着呢？怎么用？',
            '那个水密瓶在你们后边',
            '提问二号位后舱水灭火瓶的存放位置及使用方法。',
        ),
        (
            '四号你背一下布设水撤怎么喊。',
            '四号你背一下布设水撤怎么喊',
            '提问无准备水上撤离的撤离口令内容。',
        ),
        (
            '中度以上电波几声呼万灵？',
            '中度以上电波几声呼万灵',
            '提问中度以上颠簸时的呼唤铃信号要求。',
        ),
        (
            '三号你说说氧气瓶指针绿区是多少帕斯？',
            '氧气瓶指针绿区是多少帕斯',
            '提问三号位氧气瓶压力指针正常范围标准。',
        ),
        (
            '一号门滑梯怎么解除预位，操作步骤说一下。',
            '一号门滑梯怎么解除预位',
            '提问一号门滑梯解除预位的操作流程。',
        ),
        (
            '如果客舱出现充电宝冒烟起火，先干嘛？',
            '充电宝冒烟起火，先干嘛',
            '提问客舱充电宝冒烟起火的首要处置措施。',
        ),
    ],
)
def test_sm04_colloquial_to_formal_questions_stay_grounded(spoken_src, short_quote, formal_q):
    seg = source('main', 1, spoken_src, speaker='purser')
    sources = {('main', seg['segment_id'], 1): seg}
    q_turn = {
        'role': 'question',
        'text': formal_q,
        'evidence': [{'phase': 'main', 'segment_id': seg['segment_id'], 'seq': 1, 'quote': short_quote}],
    }
    glossary_pairs = content_mod._clean_glossary_pairs(None)
    assert content_mod._question_turn_grounded(q_turn, sources, glossary_pairs) is True


@pytest.mark.parametrize(
    ('spoken_src', 'fabricated_q'),
    [
        ('手提式氧气瓶的数量、放行标准和使用时间分别是多少？', '氧气瓶存放位置在哪里？'),
        ('海伦灭火瓶有效期和压力指针标准是什么？', '海伦灭火瓶存放位置在哪里？'),
        ('今天客座率九成，注意迎客服务。', '提问锂电池冒烟的应急处置流程。'),
        ('大家证件和手电筒都检查了吗？', '提问撤离口令及水上撤离程序。'),
    ],
)
def test_sm04_fabricated_topic_or_aspect_swap_questions_are_still_rejected(spoken_src, fabricated_q):
    seg = source('main', 1, spoken_src, speaker='purser')
    sources = {('main', seg['segment_id'], 1): seg}
    q_turn = {'role': 'question', 'text': fabricated_q, 'evidence': [ref(seg)]}
    glossary_pairs = content_mod._clean_glossary_pairs(None)
    assert content_mod._question_turn_grounded(q_turn, sources, glossary_pairs) is False


def test_sm05_factual_anchoring_eliminates_all_4_false_positive_classes_and_keeps_hallucination_guards():
    # Class 1: QA cross-turn seat reference + meeting_info flight/aircraft whitelist
    s_q = source('main', 1, '三号位，请确认应急手电筒和氧气瓶状态。', speaker='purser')
    s_a = source('main', 2, '已检查，全部在绿区无异常。', speaker='crew-3')
    s_gen = source('main', 3, '加强客舱巡视，落实双人核对，确保客舱安全。', speaker='purser')
    s_num = source(
        'main', 4,
        '目标关门时间十一点零五，氧气瓶一千八百帕斯，巡航高度一万米，航程一个半小时，准备一刻钟，三、四号位和一至四号位联动配合。',
        speaker='purser',
    )
    s_spoken = source('main', 5, '今天执飞南航三零零三，机型三二零，备机波音七三七，重点检查左一门滑梯。', speaker='purser')
    s_fire = source('main', 6, '发生火情时三号位立即启动灾灭火小组，其他组员维持客舱秩序。', speaker='purser')
    all_segs = [s_q, s_a, s_gen, s_num, s_spoken, s_fire]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}

    qa_blk = {
        'kind': 'qa',
        'title': '三号位设备核查',
        'source_mode': 'dialogue',
        'turns': [
            {'role': 'question', 'text': '提问三号位应急手电筒和氧气瓶状态。', 'evidence': [ref(s_q)]},
            {'role': 'answer', 'text': '三号位答复均已检查并在绿区。', 'evidence': [ref(s_a)]},
        ],
        'evidence': [ref(s_q), ref(s_a)],
    }
    assert find_ungrounded_facts(qa_blk, sources) == []

    # meeting_info flight_no / aircraft_type whitelist
    info_blk = {'kind': 'paragraph', 'text': '本班CZ3003（A320机型）加强客舱巡视并落实双人核对。', 'evidence': [ref(s_gen)]}
    assert find_ungrounded_facts(info_blk, sources, meeting_info={'flight_no': 'CZ3003', 'aircraft_type': 'A320'}) == []

    # Class 2: List ordinals, idioms, and 双人 -> 两人 / 2人
    for text in (
        '提出两项要求：1. 加强巡视；2. 落实核对。',
        '（1）加强巡视；（2）落实核对。',
        '一是加强巡视，二是落实核对。',
        '10. 落实核对工作。',
        '从两方面落实，确保每一个人万无一失，一一核对并再进行一次复核，强调两点要求。',
        '要求两人交叉核对，确保2人复核到位。',
    ):
        assert find_ungrounded_facts({'kind': 'paragraph', 'text': text, 'evidence': [ref(s_gen)]}, sources) == [], text

    # Class 3: Chinese time 点零X, 千/万, 一个半小时, 一刻钟, compound seat ranges
    num_blk = {
        'kind': 'paragraph',
        'text': '目标关门11:05，压力1800 PSI，高度10000米，航程1.5小时，准备15分钟，1号位、2号位、3号位、4号位联动配合。',
        'evidence': [ref(s_num)],
    }
    assert find_ungrounded_facts(num_blk, sources) == []

    # Class 4: Spoken airline / aircraft / cabin door normalization
    spoken_blk = {
        'kind': 'paragraph',
        'text': '本班执飞CZ3003，机型A320，备机B737，重点核查L1门滑梯。',
        'evidence': [ref(s_spoken)],
    }
    assert find_ungrounded_facts(spoken_blk, sources) == []

    # strip_ungrounded_sentences splits ONLY on 。！？\n, NEVER on ；!
    semi_blk = {
        'kind': 'paragraph',
        'text': '强调两点要求：1. 加强客舱巡视；2. 成立三人灭火小组。其他组员维持客舱秩序。',
        'evidence': [ref(s_fire)],
    }
    cleaned = content_mod.strip_ungrounded_sentences(semi_blk, sources)
    assert cleaned is not None
    assert cleaned['text'] == '其他组员维持客舱秩序。'
    assert '2.' not in cleaned['text']

    # Real hallucinations MUST STILL be caught!
    halluc_blk = {
        'kind': 'paragraph',
        'text': '立即成立三人灭火小组，本班停靠远机位，执飞B737机型。',
        'evidence': [ref(s_fire)],
    }
    missing = find_ungrounded_facts(halluc_blk, sources)
    assert '3人' in missing and '远机位' in missing and 'B737' in missing


def test_sm06_sop_dyn_04_is_never_misclassified_as_macro_overview():
    r_macro = {
        **rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班概况',)),
        'ruleType': 'base',
    }
    r_dyn04 = {
        **rule('sop-dyn-04', '设备故障专项服务动态覆盖', stage='航班信息', points=('故障与限制说明',)),
        'ruleType': 'dynamic',
    }
    assert minutes_mod._compact_rule(r_dyn04)['ruleType'] == 'dynamic'
    assert minutes_mod._is_macro_overview_rule(minutes_mod._compact_rule(r_macro)) is True
    assert minutes_mod._is_macro_overview_rule(minutes_mod._compact_rule(r_dyn04)) is False

    # End-to-end in generate(): sop-dyn-04 keeps QA blocks intact instead of being flattened by M10a!
    s1 = source('main', 1, '今天执飞成都，客座率九成。', speaker='purser')
    s2 = source('main', 2, '阅读灯保留故障怎么处理？', speaker='purser')
    s3 = source('main', 3, '受影响座位调换并向旅客做好解释安抚。', speaker='crew-1')
    work = data(
        [r_macro, r_dyn04], [s1, s2, s3],
        claims={('sop-base-07', '航班概况'): [s1], ('sop-dyn-04', '故障与限制说明'): [s2, s3]},
        origins={'sop-base-07': 'main', 'sop-dyn-04': 'main'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1]),
                route_item('sop-dyn-04', main_seqs=[2, 3]),
            ]}
        if payload['rule']['id'] == 'sop-base-07':
            return {'blocks': [paragraph(s1, '本班执飞成都，客座率九成。')]}
        return {'blocks': [qa(
            '阅读灯故障处置',
            [
                turn('question', s2, '提问阅读灯保留故障怎么处理？'),
                turn('answer', s3, '答复调换受影响座位并做好解释安抚。'),
            ],
            mode='dialogue', include_top_evidence=False,
        )]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    dyn_blk, = topic(doc['sections'], 'sop-dyn-04')['blocks']
    assert dyn_blk['kind'] == 'qa'


def test_sm07_budget_atomic_required_initial_prevents_concurrent_retry_starvation():
    """SM-07: _pending_required decrements atomically inside try_consume(is_required_initial=True)."""
    budget = _MinutesBudget(10)
    budget.set_pending_required(10)

    # Before any required topic consumes its initial call, NO retry call may steal from the 10 reserved slots!
    assert budget.can_retry() is False
    assert budget.try_consume(reserve_for_required=True) is False

    # Required topic 1 consumes its initial call atomically: used 0->1, pending_required 10->9; rem(9) == pending(9).
    assert budget.try_consume(is_required_initial=True) is True
    assert budget.used == 1 and budget.remaining() == 9
    assert budget.can_retry() is False  # Still cannot steal retries from the remaining 9 required topics!
    assert budget.try_consume(reserve_for_required=True) is False

    # All 10 required topics get their initial call guaranteed!
    for _ in range(9):
        assert budget.try_consume(is_required_initial=True) is True
    assert budget.used == 10 and budget.remaining() == 0


def test_sm11_cross_phase_exact_match_does_not_hijack_same_phase_fuzzy_match():
    """SM-11: M1 mixed-phase Presented scopes cross-segment exact matching to cand_phase == phase."""
    m5 = source('main', 5, '请大家确认客舱海伦灭火瓶压力指针处于绿区且铅封完好。')
    s1 = source('supplement', 1, '请大家确认客舱海伦灭火瓶压力指针处于绿区且铅封正常。')
    m6 = source('main', 6, '本班停靠近机位请提前做好登机准备。')
    s2 = source('supplement', 2, '本班停靠近机位请提前做好登机准备。')
    all_segs = [m5, m6, s1, s2]
    sources = {(s['phase'], s['segment_id'], s['seq']): s for s in all_segs}
    shown = Presented(all_segs, sources)

    # Stage 1: main block cites (main, 5) with 1-char deviation ("正常" vs "完好") that happens to match (supplement, 1) verbatim!
    # MUST resolve to (main, 5) fuzzy match instead of raising cross-phase INVALID_EVIDENCE!
    ev = shown.evidence([SourceRef(phase='main', seq=5, quote='客舱海伦灭火瓶压力指针处于绿区且铅封正常')], 'main')
    assert len(ev) == 1 and ev[0]['phase'] == 'main' and ev[0]['seq'] == 5

    # Stage 2: main block cites wrong seq=99, exact text exists in both (main, 6) and (supplement, 2) -> auto-corrects to unique (main, 6)!
    ev2 = shown.evidence([SourceRef(phase='main', seq=99, quote='本班停靠近机位请提前做好登机准备')], 'main')
    assert len(ev2) == 1 and ev2[0]['phase'] == 'main' and ev2[0]['seq'] == 6


def test_sm13_dedup_macro_blocks_does_not_mutate_cached_result_dict():
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班信息', '重点风险'))
    lithium = rule('sop-base-11', '锂电池风险管控', stage='安全必讲', points=('锂电池防控',))
    s1 = source('main', 1, '今天执飞深圳，客座率九成。')
    s2 = source('main', 2, '客舱内严禁使用充电宝给手机充电，冒烟立即控制报告。')

    cached_macro_res = {
        'blocks': [
            {'kind': 'paragraph', 'text': '本班执飞深圳，客座率九成。', 'evidence': [ref(s1)]},
            {'kind': 'paragraph', 'text': '客舱内严禁使用充电宝给手机充电，冒烟立即控制报告。', 'evidence': [ref(s2)]},
        ],
    }
    lithium_res = {
        'blocks': [
            {'kind': 'paragraph', 'text': '客舱内严禁使用充电宝给手机充电，发现冒烟立即控制报告。', 'evidence': [ref(s2)]},
        ],
    }
    sop_results = [cached_macro_res, lithium_res]
    minutes_mod._dedup_macro_blocks(
        [macro, lithium],
        {'sop-base-07': [ref(s1)], 'sop-base-11': [ref(s2)]},
        sop_results,
    )
    # List element updated to shallow copy with 1 block, original cached dict untouched (still 2 blocks)!
    assert len(sop_results[0]['blocks']) == 1
    assert len(cached_macro_res['blocks']) == 2


# ===========================================================================
# Review Round 2 regressions (SM2-01, SM2-02)
# ===========================================================================


def test_sm2_01_factual_anchoring_eliminates_all_6_real_data_false_positive_classes():
    # Class 1: N个人 -> N人 & 1个+角色 -> 1名+角色
    s1 = source('main', 1, '今天客舱机组一共六个人，旅客里有三十个人是团队，另外有一个党员。', speaker='purser')
    # Class 2: ASR letter-digit spacing (R 三版 / A 320 / CZ 3101) + _CABIN_DOOR_RE excludes 版本号 (R3版)
    s2 = source('main', 2, '按照R 三版手册执行，本班执飞CZ 3101，机型A 320，重点核查L 1门状态。', speaker='purser')
    # Class 3: Time adverbs 前一日/前一晚/前一天/上一班/下一班 must not normalize to bare digit 1
    s3 = source('main', 3, '前一日出现过一次延误，前一晚航班备降，上一班交接正常，下一班继续跟进。', speaker='purser')
    # Class 4: Indefinite singular 一名旅客 / 一位乘客 generalizing singular 乘客/旅客
    s4 = source('main', 4, '登机后乘客要求下机，乘务员立即报告机长并核查该旅客行李。', speaker='purser')
    # Class 5: Stand / date / door \d+号 only require bare numeric grounding in ev_nums
    s5 = source('main', 5, '十二月五号航班停靠二十六停机位，二门廊桥对接。', speaker='purser')
    # Class 6: Adjacent ascending dual digits 左右12门 / 12号位
    s6 = source('main', 6, '左右一二门由一二号位负责交叉检查。', speaker='purser')
    # Negated role guard: 无党员 / 没有党员 MUST still catch hallucinated 一名党员
    s7 = source('main', 7, '本班没有党员，全体组员按常规分工配合。', speaker='purser')
    # Real hallucination baseline
    s8 = source('main', 8, '三号位负责确认颠簸呼唤铃和客舱应急处置。', speaker='purser')

    all_segs = [s1, s2, s3, s4, s5, s6, s7, s8]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}

    # All 6 legitimate classes MUST pass with zero false positives!
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '机组共6人，团队旅客30人，另有1名党员。', 'evidence': [ref(s1)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '按R3版手册执行（R3要求），CZ3101（A320）核查L1门。', 'evidence': [ref(s2)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '前一日延误、前一晚备降，上一班交接正常、下一班继续跟进，某一天曾作复盘。', 'evidence': [ref(s3)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '一名旅客要求下机，一位乘务员随即核查并报告机长。', 'evidence': [ref(s4)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '12月5号停靠26号停机位，2号门廊桥对接。', 'evidence': [ref(s5)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '左右1、2门由1号位与2号位负责交叉检查。', 'evidence': [ref(s6)]},
        sources,
    ) == []

    # Negated role word MUST NOT allow indefinite singular hallucination!
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有一名党员带头开展工作。', 'evidence': [ref(s7)]},
        sources,
    )
    assert '1' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有一位党员带头开展工作。', 'evidence': [ref(s7)]},
        sources,
    )
    # >=2 plural counts, ungrounded stand/door, and all 3 real hallucinations MUST stay caught!
    assert '2名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '两名旅客要求下机。', 'evidence': [ref(s4)]},
        sources,
    )
    assert '28号' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '停靠28号停机位。', 'evidence': [ref(s5)]},
        sources,
    )
    missing_real = find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班停靠远机位，成立三人灭火小组，中度颠簸响2声呼唤铃，核查R3门。', 'evidence': [ref(s8)]},
        sources,
    )
    assert {'远机位', '3人', '2声', 'R3'} <= set(missing_real)


def test_sm2_02_multiturn_qa_followup_question_inherits_prior_aspect_context():
    s1 = source('main', 1, '三号位，抽查一下无准备陆地撤离的口令怎么喊？', speaker='purser')
    s2 = source('main', 2, '解开安全带，快速离开，不要拿行李。', speaker='crew-3')
    s3 = source('main', 3, '还有前半句呢？弯腰低头那句怎么说？', speaker='purser')
    s4 = source('main', 4, '防冲击姿势，弯腰低头紧抓脚踝。', speaker='crew-3')
    s5 = source('main', 5, '嗯，注意动作和声音到位。', speaker='purser')
    # Fake QA: monologue where purser talks alone without aspect/answer grounding
    s6 = source('main', 6, '今天客舱秩序总体平稳，大家注意巡视。', speaker='purser')
    all_segs = [s1, s2, s3, s4, s5, s6]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}

    # 5-turn follow-up QA: Q2 mentions "口令" while s3 itself is anaphoric ("还有前半句呢？弯腰低头那句怎么说？").
    # Because q0 (s1) already grounded "口令", Q2 inherits prior turns' evidence for _QA_ASPECT_GUARDS!
    five_turn_qa = {
        'kind': 'qa',
        'title': '无准备撤离口令抽查',
        'source_mode': 'dialogue',
        'turns': [
            {'role': 'question', 'text': '抽查三号位无准备陆地撤离口令。', 'evidence': [ref(s1)]},
            {'role': 'answer', 'text': '解开安全带、快速离开、不要拿行李。', 'evidence': [ref(s2)]},
            {'role': 'question', 'text': '追问防冲击弯腰低头前半句口令怎么说？', 'evidence': [ref(s3)]},
            {'role': 'answer', 'text': '防冲击姿势，弯腰低头紧抓脚踝。', 'evidence': [ref(s4)]},
            {'role': 'answer', 'text': '补充提醒动作和声音到位。', 'evidence': [ref(s4), ref(s5)]},
        ],
        'evidence': [ref(s1), ref(s2), ref(s3), ref(s4), ref(s5)],
    }
    validated = _validate_qa_turns(five_turn_qa, sources)
    assert validated['kind'] == 'qa'
    assert len(validated['turns']) == 5

    # Ungrounded q0 MUST still degrade to paragraph!
    bad_q0 = {
        'kind': 'qa',
        'title': '伪抽查口令',
        'source_mode': 'dialogue',
        'turns': [
            {'role': 'question', 'text': '抽查无准备撤离口令。', 'evidence': [ref(s6)]},
            {'role': 'answer', 'text': '答复保持巡视。', 'evidence': [ref(s2)]},
        ],
        'evidence': [ref(s6), ref(s2)],
    }
    assert _validate_qa_turns(bad_q0, sources)['kind'] == 'paragraph'

    # Follow-up question introducing a completely ungrounded NEW aspect ("使用时间") NOT in q0 or prior turns MUST still degrade!
    bad_followup_aspect = {
        'kind': 'qa',
        'title': '伪追问有效期',
        'source_mode': 'dialogue',
        'turns': [
            {'role': 'question', 'text': '抽查三号位无准备陆地撤离口令。', 'evidence': [ref(s1)]},
            {'role': 'answer', 'text': '解开安全带、快速离开。', 'evidence': [ref(s2)]},
            {'role': 'question', 'text': '追问弯腰低头那句的有效期和使用时间？', 'evidence': [ref(s3)]},
            {'role': 'answer', 'text': '弯腰低头紧抓脚踝。', 'evidence': [ref(s4)]},
        ],
        'evidence': [ref(s1), ref(s2), ref(s3), ref(s4)],
    }
    assert _validate_qa_turns(bad_followup_aspect, sources)['kind'] == 'paragraph'


# ===========================================================================
# Review Round 3 regression (R3-P3-3)
# ===========================================================================


def test_r3_p3_3_indefinite_singular_negation_blocks_modified_negated_roles_without_fp():
    """R3-P3-3: Negations separated by up to ~6 modifier chars (e.g. 没有轮椅旅客 / 无特殊旅客) do not ground 1名/1位."""
    s_no_wchr = source('main', 1, '本航班没有轮椅旅客，全体正常配合登机。', speaker='purser')
    s_no_spec = source('main', 2, '本航班无特殊旅客，按常规流程开展服务。', speaker='purser')
    s_mixed = source('main', 3, '今天没有轮椅旅客，全体旅客按序登机。', speaker='purser')
    s_zero_wchr = source('main', 4, '本班零轮椅旅客，后舱正常迎客。', speaker='purser')
    s_150_pax = source('main', 5, '本航班共有150名旅客，客舱秩序平稳。', speaker='purser')
    s_has_um = source('main', 6, '本航班有无陪旅客，三号位重点照看。', speaker='purser')
    s_no_um = source('main', 7, '本航班没有无陪旅客，常规巡舱即可。', speaker='purser')
    s_abnormal = source('main', 8, '非正常情况下乘务员立即报告机长，无准备陆地撤离时旅客应解开安全带。', speaker='purser')

    all_segs = [s_no_wchr, s_no_spec, s_mixed, s_zero_wchr, s_150_pax, s_has_um, s_no_um, s_abnormal]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}

    # Negated modified roles MUST NOT ground 1名 / 1位 hallucinations!
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名轮椅旅客需要协助。', 'evidence': [ref(s_no_wchr)]},
        sources,
    )
    assert '1' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1位轮椅旅客需要协助。', 'evidence': [ref(s_no_wchr)]},
        sources,
    )
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名特殊旅客。', 'evidence': [ref(s_no_spec)]},
        sources,
    )
    assert '1' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1位特殊旅客。', 'evidence': [ref(s_no_spec)]},
        sources,
    )
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名轮椅旅客。', 'evidence': [ref(s_mixed)]},
        sources,
    )
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名轮椅旅客。', 'evidence': [ref(s_zero_wchr)]},
        sources,
    )
    assert '1名' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名无陪旅客。', 'evidence': [ref(s_no_um)]},
        sources,
    )

    # Legitimate positive mentions (including 无陪, 非正常, 无准备, 150名 ending in 0) MUST NOT false-positive!
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '一名旅客按序登机。', 'evidence': [ref(s_mixed)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '一名旅客反馈客舱温度偏低。', 'evidence': [ref(s_150_pax)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '本班有1名无陪旅客由三号位照看。', 'evidence': [ref(s_has_um)]},
        sources,
    ) == []
    assert find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '一位乘务员立即报告机长，一名旅客解开安全带。', 'evidence': [ref(s_abnormal)]},
        sources,
    ) == []


# ===========================================================================
# Live OceanBase E2E Hotfix Regressions (Fixes 1-4)
# ===========================================================================


def test_live_hotfix_1a_m3_cross_segment_topic_grounding_and_paired_case_counts():
    # 01-04 pattern: S8 mentions 3号, S9 is 3号's reply (without repeating "3号").
    s8 = source('supplement', 1, '今天资料箱还是3号你来负责保管，单据和计数器再查一遍。', speaker='purser')
    s9 = source('supplement', 2, '好的，资料箱我拎着呢，单子和计数器都点过了，齐全正常。', speaker='crew-3')
    # 01-11 pattern: M63 enumerates two single cases ("有1个...另外还有1个..."), summarized as 两起/两例/两种/两者/第二起.
    m63 = source('main', 1, '新的案例是有1个321电子设备冒烟及时控制，另外还有1个公务舱座椅移动手机冒烟。', speaker='purser')
    m64 = source('main', 2, '小桌板小物品提前提醒，掉落不要盲目移动座椅，看到充电宝充电立即干预。', speaker='purser')
    m_single = source('main', 3, '近期发生1起充电宝冒烟事件，全员做好巡视防控。', speaker='purser')

    all_segs = [s8, s9, m63, m64, m_single]
    sources = {(s['phase'], s['segment_id'], s['seq']): s for s in all_segs}

    # Same-phase topic citable augmentation grounds 3号 from S8 when citing S9.
    blk_s9 = {'kind': 'paragraph', 'text': '3号确认资料箱内单据和计数器均齐全正常。', 'evidence': [ref(s9)]}
    assert find_ungrounded_facts(blk_s9, sources, extra_evidence=[ref(s8), ref(s9)]) == []

    # Enumerated pair ("有1个...另外还有1个...") grounds 两起 / 两例 / 两种 / 两类 / 两者 / 第一起、第二起!
    blk_pair = {
        'kind': 'case',
        'title': '电子设备冒烟案例',
        'turns': [
            {'role': 'question', 'text': '近期发生两起电子设备冒烟案例：第一起为321机型电子设备冒烟，第二起为公务舱手机冒烟，两者均须引以为戒。', 'evidence': [ref(m63)]},
            {'role': 'answer', 'text': '针对两种情况加强小桌板物品提醒并干预充电宝充电。', 'evidence': [ref(m64)]},
        ],
        'evidence': [ref(m63), ref(m64)],
    }
    assert find_ungrounded_facts(blk_pair, sources, extra_evidence=[ref(m63), ref(m64)]) == []

    # Real hallucinations MUST STILL be caught even with topic extra_evidence!
    assert '3' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '近期发生三起电子设备冒烟案例。', 'evidence': [ref(m63)]},
        sources, extra_evidence=[ref(m63), ref(m64)],
    )
    assert '2' in find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '近期发生两起充电宝冒烟事件。', 'evidence': [ref(m_single)]},
        sources, extra_evidence=[ref(m_single)],
    )
    assert {'3人', '远机位', '2声'} <= set(find_ungrounded_facts(
        {'kind': 'paragraph', 'text': '成立三人灭火小组，停靠远机位，颠簸按两声呼唤铃。', 'evidence': [ref(m63)]},
        sources, extra_evidence=[ref(m63), ref(m64)],
    ))

    # End-to-end in generate(): 01-04 cross-segment S9 block citing S8's 3号 succeeds with 0 retries & no degradation!
    r04 = rule('sop-base-04', '资料箱和个人准备确认', stage='准备环节')
    main_dummy = source('main', 1, '现在开始航前协作会。', speaker='purser')
    r05 = rule('sop-base-05', '身心健康确认', stage='准备环节')
    rules_04 = [r04, r05]
    work = {
        'rules': rules_04,
        'segments': [main_dummy, s8, s9],
        'meeting_info': {'flight_no': 'CZ3004', 'flight_date': '2026-12-09', 'supplement_used': True},
        'main_baseline': coverage(
            rules_04, 1, scope='main',
            claims={('sop-base-05', '确认'): [main_dummy]},
            origins={'sop-base-05': 'main'},
        ),
        'final_coverage': coverage(
            rules_04, 2, scope='final',
            claims={('sop-base-05', '确认'): [main_dummy], ('sop-base-04', '确认'): [s8, s9]},
            origins={'sop-base-05': 'main', 'sop-base-04': 'supplement'},
        ),
    }
    draft_calls = [0]

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-05', main_seqs=[1]),
                route_item('sop-base-04', supplement_seqs=[1, 2]),
            ]}
        if payload['rule']['id'] == 'sop-base-04':
            draft_calls[0] += 1
            return {'blocks': [
                paragraph(s8, '明确由3号负责保管资料箱并检查单据与计数器。'),
                paragraph(s9, '3号确认资料箱内单据和计数器均齐全正常。'),
            ]}
        return {'blocks': [paragraph(main_dummy, '航前协作会开始。')]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert draft_calls[0] == 1
    assert 'summary' not in doc


def test_live_hotfix_1b_degraded_fallback_never_leaks_rule_explanation():
    s_fire = source('main', 1, '新的案例是有1个321电子设备冒烟及时控制，做好信息传递与客舱秩序维持。', speaker='purser')
    sources = {('main', s_fire['segment_id'], 1): s_fire}
    leaked_expl = '未讲三人灭火小组、动态角色等基础应急要求；结合321电子设备冒烟案例识别威胁。'

    fb_blocks = minutes_mod._build_degraded_fallback_blocks(
        [ref(s_fire)],
        supplement_required=False,
        sources=sources,
        explanation=leaked_expl,
        topic_label='锂电池风险管控',
    )
    assert len(fb_blocks) == 1
    assert fb_blocks[0]['kind'] == 'paragraph'
    assert '三人灭火小组' not in fb_blocks[0]['text']
    assert '未讲' not in fb_blocks[0]['text']
    assert '321电子设备冒烟' in fb_blocks[0]['text']
    assert fb_blocks[0]['evidence'] == [ref(s_fire)]


def test_live_hotfix_2_qa_host_followup_answer_and_asr_digit_transposition():
    # 2A: Host clarification/wrap-up answer after crew answer MUST preserve QA (not degrade to paragraph)!
    m11 = source('main', 11, '请4号复习无准备陆撤和水撤口令。', speaker='purser')
    m12 = source('main', 12, '检查安全带，不要带行李，脱掉高跟鞋。', speaker='crew-4')
    m14 = source('main', 14, '你再回顾一下，先说陆撤口令。', speaker='purser')
    m17 = source('main', 17, '陆撤是解开安全带、不要带行李、脱掉高跟鞋到这边来跳坐；水撤加上穿上救生衣、脱掉所有鞋。', speaker='crew-4')
    m21 = source('main', 21, '无准备情况下要第一时间脱口而出指引旅客，大家记牢。', speaker='purser')
    m22 = source('main', 22, '请5号复习今天氧气瓶的规格以及最低的爆破压力。', speaker='purser')
    m23 = source('main', 23, '氧气瓶是十一立方英尺，最低放行标准750，最低使用标准150。', speaker='crew-5')
    m24 = source('main', 24, '充满气的氧气瓶在高低流量下大概使用多长时间会达到705？', speaker='purser')
    m27 = source('main', 27, '高流量大概使用45分钟到达705，低流量使用88分钟到达余量，坚持生命第一原则。', speaker='purser')
    m_mono_q = source('main', 1, '中度以上颠簸怎么处理？', speaker='purser')
    m_mono_a = source('main', 2, '中度以上颠簸及时报告机长并暂停热饮。', speaker='purser')

    all_segs = [m11, m12, m14, m17, m21, m22, m23, m24, m27, m_mono_q, m_mono_a]
    sources = {('main', s['segment_id'], s['seq']): s for s in all_segs}
    shown = Presented(all_segs, sources)

    # Case 1: Single-round Q(Host) -> A(Crew) -> A(Host wrap-up on distinct seq) -> stays QA!
    single_wrap = public_block(Block.model_validate(qa(
        '撤离口令抽查',
        [
            turn('question', m11, '请4号复习无准备陆撤和水撤口令。'),
            turn('answer', m17, '4号回答陆撤与水撤口令。'),
            turn('answer', m21, '乘务长补充强调无准备情况下须第一时间脱口而出指引旅客。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    res_single = _validate_qa_turns(single_wrap, sources)
    assert res_single['kind'] == 'qa' and len(res_single['turns']) == 3

    # Case 2: Multi-round 02-08 撤离口令 with host wrap-up A3(m21) -> stays 5-turn QA!
    multi_wrap = public_block(Block.model_validate(qa(
        '无准备撤离陆撤与水撤口令抽查',
        [
            turn('question', m11, '请4号复习无准备陆撤和水撤口令。'),
            turn('answer', m12, '4号首次作答。'),
            turn('question', m14, '乘务长提示重新回顾陆撤口令。'),
            turn('answer', m17, '4号更正回答完整陆撤与水撤口令。'),
            turn('answer', m21, '乘务长收口强调无准备情况须第一时间脱口而出。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    res_multi = _validate_qa_turns(multi_wrap, sources)
    assert res_multi['kind'] == 'qa' and len(res_multi['turns']) == 5

    # Case 3: Multi-round 02-08 氧气瓶 Q1(Host)->A1(Crew)->Q2(Host)->A2(Host distinct seq) -> stays 4-turn QA!
    oxy_qa = public_block(Block.model_validate(qa(
        '氧气瓶规格、压力标准及使用时间抽查',
        [
            turn('question', m22, '请5号复习氧气瓶规格及最低压力标准。'),
            turn('answer', m23, '5号答复11立方英尺，最低放行750、最低使用150。'),
            turn('question', m24, '乘务长追问高低流量下使用多长时间会达到余量？'),
            turn('answer', m27, '乘务长补充高流量45分钟、低流量88分钟，坚持生命第一。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    res_oxy = _validate_qa_turns(oxy_qa, sources)
    assert res_oxy['kind'] == 'qa' and len(res_oxy['turns']) == 4

    # Case 4: Host answer citing ONLY same seq as Q is dropped cleanly while keeping Q+Crew A!
    same_seq_wrap = public_block(Block.model_validate(qa(
        '同段收口去重',
        [
            turn('question', m11, '请4号复习无准备陆撤和水撤口令。'),
            turn('answer', m12, '4号作答。'),
            turn('answer', m11, '乘务长重复提问段。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    res_same = _validate_qa_turns(same_seq_wrap, sources)
    assert res_same['kind'] == 'qa' and len(res_same['turns']) == 2

    # Case 5: Zero-different-speaker monologue QA MUST STILL degrade to paragraph!
    mono_qa = public_block(Block.model_validate(qa(
        '独白假问答',
        [
            turn('question', m_mono_q, '中度以上颠簸怎么处理？'),
            turn('answer', m_mono_a, '及时报告机长并暂停热饮。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert _validate_qa_turns(mono_qa, sources)['kind'] == 'paragraph'

    # Case 6: Monologue Round 1 before Round 2 crew answer MUST STILL degrade!
    mono_r1 = public_block(Block.model_validate(qa(
        '首轮独白假问答',
        [
            turn('question', m_mono_q, '中度以上颠簸怎么处理？'),
            turn('answer', m_mono_a, '乘务长自答暂停热饮。'),
            turn('question', m11, '请4号复习无准备陆撤和水撤口令。'),
            turn('answer', m12, '4号作答。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert _validate_qa_turns(mono_r1, sources)['kind'] == 'paragraph'

    # 2B: Fuzzy declared-segment match tolerates 3+ digit ASR transposition ("750" <-> "705") at >=0.90 containment,
    # while still returning exact verbatim transcript quote and rejecting non-transposition mismatches ("150")!
    ev_m24 = shown.evidence([SourceRef(phase='main', seq=24, quote='高低流量下大概使用多长时间会达到750')], 'main')
    assert len(ev_m24) == 1 and ev_m24[0]['seq'] == 24 and '705' in ev_m24[0]['quote']
    with pytest.raises(MinutesError) as err_mismatch:
        shown.evidence([SourceRef(phase='main', seq=24, quote='高低流量下大概使用多长时间会达到150')], 'main')
    assert err_mismatch.value.code == 'INVALID_EVIDENCE'


def test_live_hotfix_3_route_prompt_and_per_phase_macro_arbitration_and_dedup():
    # 3A: ROUTE_PROMPT explicitly warns to put specialized case seqs into main_seqs (not only notes).
    assert '漏写 `main_seqs`' in content_mod.ROUTE_PROMPT
    assert 'coverage_anchors' in content_mod.ROUTE_PROMPT and '参考下限' in content_mod.ROUTE_PROMPT

    # 3B: Per-phase macro arbitration keeps earliest non-sole supplement anchor (02 sop-base-07 pattern: S2,S6,S7 vs 12 & 13),
    # while still demoting a sole colliding supplement anchor (test_p1_2 pattern)!
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '重点风险'))
    svc = rule('sop-base-12', '服务地图与近期高频投诉风险', stage='服务必讲', points=('服务地图',))
    close_r = rule('sop-base-13', '目标关门时间与特情报告', stage='运行必讲', points=('关门时间',))
    m5 = source('main', 5, '今天执飞广州至北京，客座率九成。')
    s2 = source('supplement', 2, '本周服务地图关注航延合规，另外今天有两名无陪儿童和一位轮椅旅客。')
    s3 = source('supplement', 3, '上次别的组因呼叫铃慢被投诉。')
    s6 = source('supplement', 6, '今天系统目标关门时间是十一点四十。')
    s7 = source('supplement', 7, '发现影响准点关门的特情第一时间报告。')

    eff_req, opt = _arbitrate_required_anchors(
        [macro, svc, close_r],
        {
            'sop-base-07': [ref(m5), ref(s2), ref(s6), ref(s7)],
            'sop-base-12': [ref(s2), ref(s3)],
            'sop-base-13': [ref(s6), ref(s7)],
        },
        routed_main={'sop-base-07': {5}, 'sop-base-12': set(), 'sop-base-13': set()},
        routed_supp={'sop-base-07': {2, 6, 7}, 'sop-base-12': {2, 3}, 'sop-base-13': {6, 7}},
    )
    assert [(r['phase'], r['seq']) for r in eff_req['sop-base-07']] == [('main', 5), ('supplement', 2)]
    assert [(r['phase'], r['seq']) for r in opt['sop-base-07']] == [('supplement', 6), ('supplement', 7)]

    # _dedup_macro_blocks deduplicates per phase: sole supplement block of macro rule MUST NOT be wiped to 0!
    macro_res = {
        'blocks': [
            {'kind': 'paragraph', 'text': '本班执飞广州至北京，客座率九成。', 'evidence': [ref(m5)]},
            {'kind': 'paragraph', 'text': '今日系统目标关门时间是十一点四十，发现影响准点关门的特情第一时间报告。', 'evidence': [ref(s6), ref(s7)]},
        ],
    }
    close_res = {
        'blocks': [
            {'kind': 'paragraph', 'text': '今日系统目标关门时间是十一点四十，发现影响准点关门的特情第一时间报告。', 'evidence': [ref(s6), ref(s7)]},
        ],
    }
    sop_results = [macro_res, {'blocks': []}, close_res]
    minutes_mod._dedup_macro_blocks(
        [macro, svc, close_r],
        {'sop-base-07': [ref(m5)], 'sop-base-12': [ref(s2), ref(s3)], 'sop-base-13': [ref(s6), ref(s7)]},
        sop_results,
    )
    # Main block kept AND sole supplement block kept (never wiped to 0)!
    assert len(sop_results[0]['blocks']) == 2
    assert any(b['evidence'][0]['phase'] == 'supplement' for b in sop_results[0]['blocks'])


def test_live_hotfix_4_other_backfill_clears_sibling_topics_and_names_unreferenced_seqs():
    r_door = rule('sop-base-09', '舱门风险防控', stage='安全必讲')
    s1 = source('main', 1, '开关舱门必须双人交叉核对滑梯预位。')
    s_missed = source('main', 2, '直接准备阶段由二号和一号负责餐车签封号核对，四号和五号负责储物柜签封核对，职责不可替代。')
    s_orig_other = source('main', 3, '提醒旅客将小件行李放于前方座椅下方。')
    work = data(
        [r_door], [s1, s_missed, s_orig_other],
        claims={('sop-base-09', '确认'): [s1]}, origins={'sop-base-09': 'main'},
    )
    other_payloads = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-09', main_seqs=[1, 2]),
                route_item(None, main_seqs=[3], notes='小件行李提醒'),
            ]}
        if payload['rule'] is not None:
            # sop-base-09 only cites seq=1, leaving seq=2 unreferenced!
            return {'blocks': [paragraph(s1, '强调开关舱门须双人交叉核对滑梯预位。')]}
        other_payloads.append(payload)
        return {'blocks': [
            paragraph(s_missed, '明确餐车与储物柜签封号核对分工，职责不可替代。'),
            paragraph(s_orig_other, '提醒旅客将小件行李放置于前方座椅下方。'),
        ]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(doc, SCHEMAS['MinutesDocument'])
    assert len(other_payloads) == 1
    assert other_payloads[0]['sibling_covered_topics'] == []
    assert other_payloads[0]['routed_seqs']['main'] == [2, 3]
    assert '[2]' in other_payloads[0]['route_notes']
    assert '均未被任何已覆盖SOP议题引用' in other_payloads[0]['route_notes']
    other_seqs = sorted(c['seq'] for b in topic(doc['sections'], None)['blocks'] for c in b['evidence'])
    assert other_seqs == [2, 3]


