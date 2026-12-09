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

    # 1) Same-speaker monologue fake QA (dialogue) -> degrades to single valid question (dialogue)
    fake_mono = public_block(Block.model_validate(qa(
        '颠簸呼唤铃',
        [
            turn('question', q_purser, '询问中度以上颠簸按几声呼唤铃？'),
            turn('answer', a_purser_mono, '组员回应两声铃并暂停热饮服务。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    degraded_mono = _validate_qa_turns(fake_mono, sources)
    assert degraded_mono['kind'] == 'qa'
    assert degraded_mono['source_mode'] == 'dialogue'
    assert len(degraded_mono['turns']) == 1 and degraded_mono['turns'][0]['role'] == 'question'
    assert degraded_mono['evidence'] == [ref(q_purser)]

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
