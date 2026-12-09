"""Comprehensive regression tests for v2.0.1 backend quality upgrades (Modules 1-4):
- Module 1: Evidence grounding, <=260 full-segment completeness, >260 wide-window excerpts,
  same-segment deduplication/span merging, exact-span >=4 guard, Chinese/Arabic fuzzy numeral
  normalization, autocorrect >=10 guard, controlled verbatim ±1 neighbor promotion, retry context retention.
- Module 2: Post-review anchored routing (no t=0 blind pre-route / speculative drafting),
  dedicated single-topic drafting for all covered topics + __other__, macro arbitration without
  wiping sop-base-07 routed segments.
- Module 3: Non-thinking case/qa trigger prompts, shared-transition routing rule, anti-retreat
  retry instruction, harmless case/qa normalization and round-start monotonicity.
- Module 4: SOP 8-point grouping defaults, 240-char short-segment backfill, and high-risk /
  号位职责 / 安全必讲 deep-verify retention under same non-thinking route.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from preflight_ai.app.v07_worker import Worker, review_coverage
from preflight_ai.modules.meeting_minutes._v07_content import (
    DRAFT_PROMPT,
    DRAFT_RETRY_PROMPT,
    ROUTE_PROMPT,
    _AUTOCORRECT_MIN_ANCHOR_CHARS,
    _EXCERPT_MAX_CHARS,
    _EXCERPT_MIN_CHARS,
    _FULL_SEGMENT_MAX_CHARS,
    Block,
    MinutesError,
    Presented,
    SourceRef,
    _clause_spans,
    _find_exact_span,
    _find_fuzzy_span_in_segment,
    _merge_turn_evidence,
    _normalize_cn_numerals,
    _select_best_excerpt,
    public_block,
)
from preflight_ai.modules.meeting_minutes._v07_coverage import locked_sources, review_anchors
from preflight_ai.modules.meeting_minutes.v07 import (
    _PREFIX,
    _SHORT_ANCHOR_QUOTE_CHARS,
    _arbitrate_required_anchors,
    _light_coverage_evidence,
    _short_anchor_quote,
    generate,
    verified_topic_key_for,
)
from preflight_ai.modules.sop_review.v07_review import (
    _DEFAULT_FINAL_GROUP_MAX_POINTS,
    _DEFAULT_GROUP_MAX_POINTS,
    _SHORT_SEGMENT_BACKFILL_MAX_CHARS,
    _pack_groups,
    review,
)
from preflight_ai.platform.config import Settings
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
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref as sop_ref, rule as sop_rule, segment as sop_segment
from test_sop_v08_runtime import BASE, RULE, TOKEN, api, ingest, open_meeting, source as v08_source

REPO_ROOT = Path(__file__).resolve().parents[1]


# ===========================================================================
# Module 1: Evidence Grounding, Full-Segment Completeness & Deduplication
# ===========================================================================


def test_m1_full_segment_completeness_and_over_260_wide_window_dedup():
    assert _FULL_SEGMENT_MAX_CHARS == 260
    assert _EXCERPT_MAX_CHARS == 260
    assert _EXCERPT_MIN_CHARS == 40
    assert _AUTOCORRECT_MIN_ANCHOR_CHARS == 10
    assert _SHORT_ANCHOR_QUOTE_CHARS == 200

    # 1) Regular segment (<=260 chars, e.g. 210 chars) MUST return complete verbatim text and dedup repeated refs.
    seg_210 = (
        '本次航前重点核对灭火瓶位置与使用方法，前舱配备两具海伦灭火瓶，后舱配备三具海伦灭火瓶。'
        '使用前先拔出保险销，垂直握持瓶体，对准火焰根部左右扫射，使用后及时冷却火源并做好记录上报。'
        '另外上机后请各号位立即检查压力表指针是否处于绿区，确保应急设备处于良好可用状态。'
    )
    assert 120 < len(seg_210) <= 260
    s1 = source('main', 1, seg_210, audio_start_ms=100, audio_end_ms=900)

    # 2) Ultra-long segment (>260 chars): two close citations merge into 1 span; two far citations keep best single excerpt.
    p_a = (
        '第一段主题介绍本日航班预计起飞与落地时刻，航程约两小时三十分，预计客座率九成且含三名无陪儿童需要提前关注座位分布，'
        '前舱与中舱号位需在登机前提前沟通特殊旅客引导与手提行李安放分工安排。'
    )
    p_b = (
        '第二段主题重点强调前舱灭火瓶压力表与铅封检查要求，拔出保险销后对准火源根部扫射灭火，'
        '并确保使用后及时开展降温冷却及现场监控与客舱秩序维护工作。'
    )
    p_c = (
        '第三段主题补充说明后舱手电筒与便携式氧气瓶位置核查要点，起飞前逐一确认电池电量与氧气压力指示，'
        '同时复核应急撤离口令及出口座位旅客的地面简令告知流程。'
    )
    p_d = (
        '第四段主题最后安排下机阶段垃圾清理与客舱清舱交接事项，请各号位按顺序核对行李架并及时汇报清舱结果，'
        '落地后做好机上遗失物品检查与地面交接单双人签字复核确认。'
    )
    ultra_400 = p_a + p_b + p_c + p_d
    assert len(ultra_400) > 260
    assert len(p_b) + len(p_c) <= 260
    s2 = source('main', 2, ultra_400, audio_start_ms=1000, audio_end_ms=8000)

    sources = {('main', s['segment_id'], s['seq']): s for s in (s1, s2)}
    shown = Presented([s1, s2], sources)

    # Duplicate citations on <=260 segment collapse to 1 complete verbatim segment
    ev_dup = shown.evidence([
        SourceRef(phase='main', seq=1, quote='前舱配备两具海伦灭火瓶'),
        SourceRef(phase='main', seq=1, quote='检查压力表指针是否处于绿区'),
    ], 'main')
    assert len(ev_dup) == 1
    assert ev_dup[0]['quote'] == seg_210

    # Two close citations on >260 segment merge into 1 excerpt covering both anchors (<=260 chars)
    ev_merged = shown.evidence([
        SourceRef(phase='main', seq=2, quote='前舱灭火瓶压力表与铅封检查要求'),
        SourceRef(phase='main', seq=2, quote='后舱手电筒与便携式氧气瓶位置核查要点'),
    ], 'main')
    assert len(ev_merged) == 1
    assert '前舱灭火瓶压力表与铅封检查要求' in ev_merged[0]['quote']
    assert '后舱手电筒与便携式氧气瓶位置核查要点' in ev_merged[0]['quote']
    assert len(ev_merged[0]['quote']) <= 260
    assert ev_merged[0]['quote'] in ultra_400

    # Two far-apart citations (>260 span) on >260 segment still yield exactly 1 authoritative excerpt
    ev_far = shown.evidence([
        SourceRef(phase='main', seq=2, quote='预计起飞与落地时刻'),
        SourceRef(phase='main', seq=2, quote='下机阶段垃圾清理与客舱清舱交接事项'),
    ], 'main')
    assert len(ev_far) == 1
    assert ev_far[0]['quote'] in ultra_400
    assert len(ev_far[0]['quote']) <= 260

    # Turn-level aggregation in qa and case deduplicates by (phase, segment_id, seq): dup_same_seq_in_block == 0!
    qa_blk = Block.model_validate(qa(
        '同段跨轮问答去重',
        [
            {'role': 'question', 'text': '请说明前舱灭火瓶检查要点。',
             'evidence': [{'phase': 'main', 'seq': 2, 'quote': '前舱灭火瓶压力表与铅封检查要求'}]},
            {'role': 'answer', 'text': '核查压力表与铅封，同时核查后舱氧气瓶压力。',
             'evidence': [{'phase': 'main', 'seq': 2, 'quote': '后舱手电筒与便携式氧气瓶位置核查要点'}]},
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    rendered_qa = public_block(qa_blk, shown)
    assert len(rendered_qa['evidence']) == 1
    assert rendered_qa['evidence'][0]['seq'] == 2
    assert '前舱灭火瓶压力表与铅封检查要求' in rendered_qa['evidence'][0]['quote']
    assert '后舱手电筒与便携式氧气瓶位置核查要点' in rendered_qa['evidence'][0]['quote']

    # Far-apart turns referencing same >260 segment still dedup to 1 longest excerpt in block['evidence']
    case_blk = Block.model_validate(case_block(
        '同段远距案例去重',
        turns=[
            {'role': 'question', 'text': '航班背景。',
             'evidence': [{'phase': 'main', 'seq': 2, 'quote': '预计起飞与落地时刻'}]},
            {'role': 'answer', 'text': '清舱要求。',
             'evidence': [{'phase': 'main', 'seq': 2, 'quote': '下机阶段垃圾清理与客舱清舱交接事项'}]},
        ],
    ))
    rendered_case = public_block(case_blk, shown)
    assert len(rendered_case['evidence']) == 1
    assert rendered_case['evidence'][0]['seq'] == 2

    # _short_anchor_quote default restored to 200 chars (no 30-char truncation)
    anchor_140 = '会上围绕锂电池冒烟起火应急处置程序开展详细宣贯，要求发生冒烟时第一时间成立三人灭火小组并规范信息传递与客舱秩序管控，确保全流程协作到位。'
    assert 60 < len(anchor_140) <= 200
    assert _short_anchor_quote(anchor_140) == anchor_140
    light = _light_coverage_evidence([{'phase': 'main', 'seq': 1, 'quote': anchor_140}])
    assert light == [{'phase': 'main', 'seq': 1, 'short_quote': anchor_140}]


def test_m1_exact_span_guard_fuzzy_cn_numerals_and_autocorrect_min_10():
    long_seg = '颠簸。遇到中度及以上颠簸时请立即暂停热饮服务并系好安全带。'
    short_seg = '好的收到。'
    assert len(long_seg) >= 10 and len(short_seg) < 10

    # >=10 char segment requires >=4 content chars (blocks 2-3 char generic words like 颠簸 / 灭火瓶)
    assert _find_exact_span('颠簸', long_seg) is None
    assert _find_exact_span('安全带', long_seg) is None
    assert _find_exact_span('暂停热饮', long_seg) is not None

    # <10 char short segment still accepts >=2 content chars; 1-char full match passes
    assert _find_exact_span('好的', short_seg) is not None
    assert _find_exact_span('好', '好') is not None

    # Fuzzy numeral normalization: ASR 五格 -> 5个, 两个 -> 2个, 十分钟 -> 10分钟, 二十五 -> 25
    assert _find_fuzzy_span_in_segment('请确认5个灭火瓶压力表指针', '请确认五格灭火瓶压力表指针') is not None
    assert _find_fuzzy_span_in_segment('前舱2个灭火瓶压力在绿区', '前舱两个灭火瓶压力在绿区') is not None
    assert _find_fuzzy_span_in_segment('起飞前10分钟关闭舱门确认', '起飞前十分钟关闭舱门确认') is not None
    assert _find_fuzzy_span_in_segment('航前25分钟完成全员签到酒测', '航前二十五分钟完成全员签到酒测') is not None
    # Genuine numeral mismatch MUST still be rejected!
    assert _find_fuzzy_span_in_segment('本班有三名无陪儿童需要关注', '本班有四名无陪儿童需要关注') is None
    assert _find_fuzzy_span_in_segment('起飞前10分钟关闭舱门确认', '起飞前十五分钟关闭舱门确认') is None

    # Stage 2 autocorrect requires >=10 content chars (blocks 6-9 char generic phrases)
    s1 = source('main', 1, '开场完成全员签到酒测与执勤状态确认。')
    s2 = source('main', 2, '本段强调客舱应急设备位置检查及双人复核。')
    shown = Presented([s1, s2], {('main', s['segment_id'], s['seq']): s for s in (s1, s2)})

    # 8 content chars on wrong seq -> MUST NOT autocorrect (< 10 content chars)
    with pytest.raises(MinutesError) as err_short_ac:
        shown.evidence([SourceRef(phase='main', seq=1, quote='客舱应急设备位置')], 'main')
    assert err_short_ac.value.code == 'INVALID_EVIDENCE'

    # 11 content chars unique on s2 -> autocorrects cleanly from declared seq=1 to seq=2
    ev_ac = shown.evidence([SourceRef(phase='main', seq=1, quote='客舱应急设备位置检查及双人')], 'main')
    assert ev_ac[0]['seq'] == 2


def test_m1_controlled_neighbor_promotion_and_strict_boundaries(caplog):
    s1 = source('main', 1, '乘务长提问：海伦灭火瓶如何使用？')
    s2_neighbor = source('main', 2, '组员答复：先拔出保险销对准火源根部喷射，再做冷却监控。')
    s3_short_neighbor = source('main', 3, '好的明白。')
    s4_far = source('main', 4, '远处无关段落讨论配餐数量与登机口变化。')
    s_supp_neighbor = source('supplement', 1, '补录邻段说明目标关门时间提前五分钟。')

    all_sources = {
        ('main', s['segment_id'], s['seq']): s for s in (s1, s2_neighbor, s3_short_neighbor, s4_far)
    }
    all_sources[('supplement', s_supp_neighbor['segment_id'], s_supp_neighbor['seq'])] = s_supp_neighbor

    shown = Presented([s1], all_sources, context_segments=[s2_neighbor, s3_short_neighbor, s_supp_neighbor])

    # 1) Exact verbatim >=6 content-char anchor on declared ±1 neighbor -> PROMOTED & logged!
    caplog.clear()
    with caplog.at_level('INFO'):
        ev_prom = shown.evidence([SourceRef(phase='main', seq=2, quote='拔出保险销对准火源根部喷射')], 'main')
    assert len(ev_prom) == 1
    assert ev_prom[0]['seq'] == 2 and ev_prom[0]['quote'] == s2_neighbor['text']
    assert any('minutes_evidence_neighbor_promoted' in r.getMessage() for r in caplog.records)

    # 2) Short neighbor reply (<6 chars) with full-segment compact match -> PROMOTED!
    ev_short = shown.evidence([SourceRef(phase='main', seq=3, quote='好的明白')], 'main')
    assert ev_short[0]['seq'] == 3 and ev_short[0]['quote'] == '好的明白。'

    # 3) Long neighbor with <6 content-char partial quote -> REJECTED!
    with pytest.raises(MinutesError) as err_short_partial:
        shown.evidence([SourceRef(phase='main', seq=2, quote='组员答复')], 'main')
    assert err_short_partial.value.code == 'INVALID_EVIDENCE'

    # 4) Fuzzy-only mismatch (ASR typo) on neighbor -> REJECTED (no fuzzy match for neighbors)!
    with pytest.raises(MinutesError) as err_fuzzy_neighbor:
        shown.evidence([SourceRef(phase='main', seq=2, quote='先拔出保险销对准火源底部喷射')], 'main')
    assert err_fuzzy_neighbor.value.code == 'INVALID_EVIDENCE'

    # 5) Cross-phase neighbor citation -> REJECTED!
    with pytest.raises(MinutesError) as err_cross_phase:
        shown.evidence([SourceRef(phase='supplement', seq=1, quote='目标关门时间提前五分钟')], 'main')
    assert err_cross_phase.value.code == 'INVALID_EVIDENCE'

    # 6) Stage 2 cross-segment auto-correction MUST NEVER slip into context_segments!
    with pytest.raises(MinutesError) as err_no_ac_into_ctx:
        shown.evidence([SourceRef(phase='main', seq=1, quote='先拔出保险销对准火源根部喷射，再做冷却监控')], 'main')
    assert err_no_ac_into_ctx.value.code == 'INVALID_EVIDENCE'

    # 7) Non-neighbor segment (seq=4) -> REJECTED even with exact verbatim full quote!
    with pytest.raises(MinutesError) as err_non_neighbor:
        shown.evidence([SourceRef(phase='main', seq=4, quote='远处无关段落讨论配餐数量与登机口变化')], 'main')
    assert err_non_neighbor.value.code == 'INVALID_EVIDENCE'


# ===========================================================================
# Module 2: Post-Review Anchored Routing, Single-Topic Drafting, Macro Arbitration
# ===========================================================================


def test_m2_macro_arbitration_keeps_routed_segments_visible_as_citable_and_optional():
    macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('航班基础信息', '安全风险'))
    door = rule('sop-base-09', '舱门风险防控', stage='安全必讲', points=('双人确认',))
    s1 = source('main', 1, '今天执飞北京大兴，客座率九成，机型A321，且开关舱门必须双人交叉核对滑梯预位。')
    s2 = source('main', 2, '补充说明航路天气与预计落地时间。')

    routed_main = {'sop-base-07': {1, 2}, 'sop-base-09': {1}}
    routed_supp = {'sop-base-07': set(), 'sop-base-09': set()}
    eff_req, opt = _arbitrate_required_anchors(
        [macro, door],
        {'sop-base-07': [ref(s1), ref(s2)], 'sop-base-09': [ref(s1)]},
        routed_main,
        routed_supp,
    )
    assert [r['seq'] for r in eff_req['sop-base-07']] == [2]
    assert [r['seq'] for r in opt['sop-base-07']] == [1]
    assert routed_main['sop-base-07'] == {1, 2}  # NOT wiped out!

    # End-to-end: sop-base-07 STILL receives seq=1 in payload['segments'] AND payload['optional_anchors']!
    work = data(
        [macro, door],
        [s1, s2],
        claims={
            ('sop-base-07', '航班基础信息'): [s2],
            ('sop-base-07', '安全风险'): [s1],
            ('sop-base-09', '双人确认'): [s1],
        },
        origins={'sop-base-07': 'main', 'sop-base-09': 'main'},
    )
    macro_payloads = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('sop-base-07', main_seqs=[1, 2]),
                route_item('sop-base-09', main_seqs=[1]),
            ]}
        if payload['rule']['id'] == 'sop-base-07':
            macro_payloads.append(payload)
            return {'blocks': [paragraph(s1, '本班执飞北京大兴，A321机型，客座率九成。'),
                               paragraph(s2, '已通报航路天气与预计落地时间。')]}
        return {'blocks': [paragraph(s1, '强调开关舱门须双人交叉核对滑梯预位。')]}

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert len(macro_payloads) == 1
    assert [s['seq'] for s in macro_payloads[0]['segments']] == [1, 2]
    assert [c['seq'] for c in macro_payloads[0]['coverage_evidence']] == [2]
    assert [c['seq'] for c in macro_payloads[0]['optional_anchors']] == [1]
    assert len(topic(doc['sections'], 'sop-base-07')['blocks']) == 2


def test_m2_worker_runs_final_review_before_route_with_covered_only_and_full_anchors(tmp_path):
    r1 = {**RULE, 'id': 'r1', 'name': '舱门风险防控', 'sopStage': '安全必讲', 'riskLevel': '高',
          'coverageMode': 'all', 'recognitionPoints': [{'name': '舱门', 'description': '双人确认'}]}
    r2 = {**RULE, 'id': 'r2', 'name': '未覆盖动态规则', 'sopStage': '服务必讲', 'riskLevel': '中',
          'coverageMode': 'all', 'recognitionPoints': [{'name': '服务', 'description': '服务检查'}]}
    app = api(tmp_path, v08_final_reruns=0)
    call_order: list[str] = []
    route_payloads: list[dict] = []

    def scripted_model(key, prompt, payload, schema, **limits):
        op = payload.get('operation')
        call_order.append(f'{op}:{payload.get("phase", "")}')
        if op == 'scan':
            segs = payload['segments']
            points = []
            for rl in payload['rules']:
                for pt in rl['recognitionPoints']:
                    if rl['id'] == 'r1':
                        points.append({
                            'point_code': pt['point_code'], 'status': 'covered', 'explanation': '已覆盖',
                            'evidence': [{'phase': 'main', 'seq': 1, 'segment_id': segs[0]['segment_id'], 'quote': segs[0]['text']}],
                        })
                    else:
                        points.append({'point_code': pt['point_code'], 'status': 'uncovered', 'explanation': '未覆盖', 'evidence': []})
            return schema.model_validate({'points': points})
        if op == 'minutes_route':
            route_payloads.append(payload)
            return schema.model_validate({'routes': [{'rule_id': 'r1', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''}]})
        if op == 'minutes_draft':
            seg = payload['segments'][0]
            return schema.model_validate({
                'blocks': [{
                    'phase': 'main', 'kind': 'paragraph', 'text': '已完成舱门双人确认。',
                    'evidence': [{'phase': 'main', 'seq': 1, 'quote': seg['text']}],
                }],
            })
        raise AssertionError(f'unexpected op: {op}')

    worker = Worker(app.state.service, scripted_model)
    try:
        with TestClient(app, headers=TOKEN) as client:
            assert open_meeting(client, 'm2-order', [r1, r2]).status_code == 201
            assert ingest(client, 'm2-order', [], final=True, segments=[v08_source(1, '已完成舱门双人确认。')]).status_code == 200
            assert worker.run_one()  # main_final_review
            call_order.clear()
            resp = client.post(f'{BASE}/meetings/m2-order/minutes/generate', json={'supplement_used': False})
            assert resp.status_code == 202
            assert worker.run_one()  # minutes_generate
        # All final scans MUST finish strictly BEFORE minutes_route!
        route_idx = call_order.index('minutes_route:')
        final_scan_indices = [i for i, tag in enumerate(call_order) if tag == 'scan:final']
        assert final_scan_indices and max(final_scan_indices) < route_idx
        assert len(route_payloads) == 1
        assert [r['id'] for r in route_payloads[0]['rules']] == ['r1']
        assert route_payloads[0]['coverage_anchors'] == [{'rule_id': 'r1', 'main_seqs': [1], 'supplement_seqs': []}]
        assert 'minutes_draft_batch:' not in call_order
    finally:
        worker.close()


# ===========================================================================
# Module 3: Non-Thinking Prompts & Anti-Retreat Normalization
# ===========================================================================


def test_m3_prompts_and_public_block_anti_retreat_normalization(caplog):
    # Prompt checklists present for Non-Thinking model
    assert '【事件背景 + 防控/处置要求】' in ROUTE_PROMPT
    assert '属于双事实共享段，必须同时路由给前后两条规则' in ROUTE_PROMPT
    assert '【块类型识别优先级（严禁把案例与问答压扁为普通段落）】' in DRAFT_PROMPT
    assert '灭火瓶 vs 氧气瓶' in DRAFT_PROMPT
    assert '通信员报告要素 vs 火情可控性判断' in DRAFT_PROMPT
    assert '严禁将原有的 qa 或 case 降级改写为 paragraph' in DRAFT_RETRY_PROMPT

    segs = {seq: source('main', seq, f'第{seq}段详细会议原话内容。') for seq in (30, 33, 34, 37, 38, 40)}
    shown = Presented(list(segs.values()), {('main', s['segment_id'], s['seq']): s for s in segs.values()})

    # 1) case: blank text="" with turns -> ignored cleanly
    c_blank = public_block(Block.model_validate({
        'phase': 'main', 'kind': 'case', 'title': '二次开门案例', 'text': '   ',
        'turns': [turn('question', segs[33], '背景。'), turn('answer', segs[34], '处置。')],
    }), shown)
    assert 'text' not in c_blank and len(c_blank['turns']) == 2

    # 2) case: BOTH non-empty text and turns + accidental source_mode -> keeps turns, drops text & source_mode, logs!
    caplog.clear()
    with caplog.at_level('INFO'):
        c_both = public_block(Block.model_validate({
            'phase': 'main', 'kind': 'case', 'title': '冒烟案例', 'text': '多余摘要', 'source_mode': 'dialogue',
            'turns': [turn('question', segs[33], '背景一。'), turn('question', segs[34], '补充背景二。'),
                      turn('answer', segs[37], '处置要求。')],
        }), shown)
    assert 'text' not in c_both and 'source_mode' not in c_both
    assert [t['role'] for t in c_both['turns']] == ['question', 'question', 'answer']
    assert any('minutes_case_normalized_both_text_and_turns' in r.getMessage() for r in caplog.records)

    # 3) qa: blank text="" ignored; late purser wrap-up (seq=40 recapping after seq=37) ACCEPTED!
    qa_recap = public_block(Block.model_validate({
        'phase': 'main', 'kind': 'qa', 'title': '灭火瓶抽查', 'source_mode': 'dialogue', 'text': '',
        'turns': [
            turn('question', segs[33], '提问灭火瓶位置？'),
            {'role': 'answer', 'text': '组员答复并由乘务长在后段回补总结。',
             'evidence': [source_ref(segs[34]), source_ref(segs[40])]},
            turn('question', segs[37], '追问灭火瓶使用方法？'),
            turn('answer', segs[38], '答复拔保险对准根部喷射。'),
        ],
    }), shown)
    assert len(qa_recap['turns']) == 4
    assert [c['seq'] for c in qa_recap['evidence']] == [33, 34, 37, 38, 40]

    # 4) qa dialogue: pre-question smuggling STILL rejected!
    with pytest.raises(MinutesError) as err_pre_q:
        public_block(Block.model_validate(qa(
            '问前偷渡',
            [
                turn('question', segs[33], '提问。'),
                {'role': 'answer', 'text': '夹带问前段。', 'evidence': [source_ref(segs[30]), source_ref(segs[34])]},
            ],
            mode='dialogue',
            include_top_evidence=False,
        )), shown)
    assert err_pre_q.value.code == 'MODEL_INVALID_OUTPUT'


# ===========================================================================
# Module 4: SOP 8-Point Grouping & High-Risk / Case / QA Deep-Verify
# ===========================================================================


def test_m4_sop_defaults_8_point_packing_and_high_risk_deep_verify():
    assert _DEFAULT_GROUP_MAX_POINTS == 8
    assert _DEFAULT_FINAL_GROUP_MAX_POINTS == 8
    assert _SHORT_SEGMENT_BACKFILL_MAX_CHARS == 240

    for cfg in (
        Settings(_env_file=None),
        Settings(_env_file=None, config_file=REPO_ROOT / 'config.example.yaml'),
        Settings(_env_file=None, config_file=REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml'),
    ):
        assert cfg.sop_group_max_points == 8
        assert cfg.sop_final_group_max_points == 8
        assert cfg.v07_model_output_tokens == 16_384
        for cap in ('sop_live_review', 'sop_review', 'sop_final_review', 'minutes_route', 'minutes_compose', 'qa', 'risk_interpretation'):
            assert cfg.capability_route(cap).thinking == 'disabled'

    # 13 static base rules pack into 7 focused groups <= 8 points each
    raw_rules = json.loads((REPO_ROOT / 'docs/静态SOP.json').read_text(encoding='utf-8'))
    base_rules = [r for r in raw_rules if r['enabled'] and r['ruleType'] == 'base']
    groups = _pack_groups(base_rules)
    assert len(groups) == 7
    assert all(sum(len(r['recognitionPoints']) for r in g) <= 8 for g in groups)

    # Under same non-thinking route (skip_covered_rule_deep_verify=True):
    # - Medium/low covered 协作确认 rule skips both_uncovered deep verify;
    # - Covered solo <=4-pt high-risk rule (like sop-base-08 4-pt solo) skips redundant deep verify;
    # - Covered >4-pt high-risk rule with only a lone non-key point (e.g. "补充与确认") skips deep verify;
    # - Completely uncovered rule STILL runs deep verify;
    # - Covered high-risk / 号位职责 / 安全必讲 rules in >4-pt scan groups STILL run deep verify when >=2 points
    #   or any key point ('威胁'/'差错'/'抽查'/'督导'/'案例'/'风险') remains uncovered!
    r_low_cov = {**sop_rule('r_low', ['低A', '低B'], mode='any', stage='协作确认'), 'riskLevel': '中'}
    r_uncov = {**sop_rule('r_uncov', ['漏C', '漏D'], mode='all', stage='协作确认'), 'riskLevel': '中'}
    r_high_cov = {**sop_rule('r_high', ['高A', '高风险B'], mode='any', stage='航班信息'), 'riskLevel': '高'}
    r_duty_cov = {**sop_rule('r_duty', ['号A', '号抽查B'], mode='any', stage='号位职责'), 'riskLevel': '中'}
    r_safe_cov = {**sop_rule('r_safe', ['安A', '安B', '安C'], mode='any', stage='安全必讲'), 'riskLevel': '中'}
    r_safe_pair = {**sop_rule('r_safe2', ['安D', '补充与确认'], mode='any', stage='安全必讲'), 'riskLevel': '中'}
    r_solo_high = {**sop_rule('r_solo', ['独A', '独B', '独C', '独D'], mode='any', stage='专项抽查'), 'riskLevel': '高'}
    all_rules = [r_low_cov, r_uncov, r_high_cov, r_duty_cov, r_safe_cov, r_safe_pair, r_solo_high]
    assert [sum(len(r['recognitionPoints']) for r in g) for g in _pack_groups(all_rules, max_points=8)] == [8, 5, 4]

    segs = [
        sop_segment(1, '低A高A号A安A安D独A均已覆盖。'),
        sop_segment(2, '高风险B号抽查B安B安C补充与确认漏C漏D在深入复核中发现已覆盖。'),
    ]
    covered_a = {'低A', '高A', '号A', '安A', '安D', '独A'}
    prior = review(
        runtime=ModelDouble(lambda p: answer_each(p, lambda n: judgment([sop_ref(segs[0], n)]) if n in covered_a else judgment())),
        rules=all_rules, segments=segs, phase='main', through_seq=2, phase_final=True, phase_seal=True,
    )

    s_same = Settings(_env_file=None, model_backend='hiagent_workflow', v07_model_thinking='disabled')
    deep_points: list[str] = []

    class NonThinkingRuntime(ModelDouble):
        settings = s_same

        def call(self, key, prompt, payload, schema, **kwargs):
            if kwargs.get('capability') == 'sop_final_review' and payload.get('operation') == 'scan':
                deep_points.extend(pt['name'] for r in payload['rules'] for pt in r['recognitionPoints'])
            return super().call(key, prompt, payload, schema, **kwargs)

    def fast_and_deep(payload):
        # Fast scan sees only covered_a; deep scan (only uncovered points) recovers pending points!
        req_names = {pt['name'] for r in payload['rules'] for pt in r['recognitionPoints']}
        if req_names.isdisjoint(covered_a):
            return answer_each(payload, lambda n: judgment([sop_ref(segs[1], n)]))
        return answer_each(payload, lambda n: judgment([sop_ref(segs[0], n)]) if n in covered_a else judgment())

    res = review_coverage(
        runtime=NonThinkingRuntime(fast_and_deep),
        rules=all_rules, segments=segs, phase='final', through_seq=2,
        main_baseline=prior, phase_final=True, phase_seal=True,
    )
    assert '低B' not in deep_points  # skipped for medium-risk covered 协作确认 rule
    assert '独B' not in deep_points  # skipped for solo 4-pt (<=4) already-covered high-risk rule
    assert '补充与确认' not in deep_points  # skipped for lone non-key uncovered point on already-covered rule
    assert set(deep_points) == {'高风险B', '号抽查B', '安B', '安C', '漏C', '漏D'}
    assert res['covered_rule_count'] == len(all_rules)
    by_id = {r['rule_id']: r for r in res['rules']}
    assert by_id['r_low']['missing_points'] == ['低B']
    assert by_id['r_solo']['missing_points'] == ['独B', '独C', '独D']
    assert by_id['r_safe2']['missing_points'] == ['补充与确认']
    assert by_id['r_high']['missing_points'] == []
    assert by_id['r_duty']['missing_points'] == []
    assert by_id['r_safe']['missing_points'] == []
    assert by_id['r_uncov']['missing_points'] == []


# ===========================================================================
# Round 1 Audit Fixes (P1-1..P1-5 & P2-7/P2-8)
# ===========================================================================


def test_r1_p1_1_cn_numerals_exact_tokens_hundreds_decimals_and_idiom_exclusions():
    # 1) Exact numeric token set comparison (NOT substring tok in num_win)
    assert _find_fuzzy_span_in_segment('本班共有10名旅客需关注', '本班共有100名旅客需关注') is None
    assert _find_fuzzy_span_in_segment('安排2名乘务员负责前舱', '安排20名乘务员负责前舱') is None
    assert _find_fuzzy_span_in_segment('本班共有10名旅客需关注', '本班共有十名旅客需关注') is not None

    # 2) Hundreds (百) and decimals (点) normalization
    assert _normalize_cn_numerals('两百名旅客')[0] == '200名旅客'
    assert _normalize_cn_numerals('一百二十名旅客')[0] == '120名旅客'
    assert _normalize_cn_numerals('一百零五名旅客')[0] == '105名旅客'
    assert _normalize_cn_numerals('航程一点五小时')[0] == '航程1.5小时'
    assert _normalize_cn_numerals('间隔零点五米')[0] == '间隔0.5米'
    assert _normalize_cn_numerals('重量两点三五公斤')[0] == '重量2.35公斤'
    assert _normalize_cn_numerals('八点二十分起飞')[0] == '8点20分起飞'
    assert _normalize_cn_numerals('三点半到位')[0] == '3点半到位'
    assert _normalize_cn_numerals('百分之八十客座')[0] == '百分之80客座'
    assert _find_fuzzy_span_in_segment('本班共200名旅客登机确认', '本班共两百名旅客登机确认') is not None
    assert _find_fuzzy_span_in_segment('本班共120名旅客登机确认', '本班共一百二十名旅客登机确认') is not None
    assert _find_fuzzy_span_in_segment('本班共105名旅客登机确认', '本班共一百零五名旅客登机确认') is not None
    assert _find_fuzzy_span_in_segment('本次航程1.5小时完成服务', '本次航程一点五小时完成服务') is not None
    assert _find_fuzzy_span_in_segment('本班共100名旅客登机确认', '本班共两百名旅客登机确认') is None

    # 3) Common non-numeric idioms MUST NOT become hard digit gates or pollute win_digits
    assert _find_fuzzy_span_in_segment('大家检查一下灭火瓶压力表', '大家检查下灭火瓶压力表') is not None
    assert _find_fuzzy_span_in_segment('必须保持统一沟通标准执行', '必须保持统衣沟通标准执行') is not None
    assert _find_fuzzy_span_in_segment('1号位负责前舱门检查', '一定要负责前舱门检查') is None
    assert _find_fuzzy_span_in_segment('10号位负责客舱安全', '十分重视负责客舱安全') is None
    # Genuine 十分钟 (10 minutes) still converts to 10分钟!
    assert _find_fuzzy_span_in_segment('起飞前10分钟关闭舱门确认', '起飞前十分钟关闭舱门确认') is not None
    # All required non-numeric idioms stay intact (zero spurious Arabic digits introduced)
    for idiom in (
        '一下', '一定', '一起', '一般', '一直', '一致', '一些', '一切',
        '统一', '唯一', '万一', '十分重视', '再三', '一旦', '一方面', '不一样', '不一定',
    ):
        normalized, _ = _normalize_cn_numerals(idiom)
        assert normalized == idiom, f'idiom {idiom!r} unexpectedly normalized to {normalized!r}'


def test_r1_p1_2_cross_group_deep_verify_repacking_compresses_18_rule_remnants():
    raw_rules = json.loads((REPO_ROOT / 'docs/静态SOP.json').read_text(encoding='utf-8'))
    base_rules = [r for r in raw_rules if r['enabled'] and r['ruleType'] == 'base']
    # Build an 18-rule set (13 base + 5 dynamic high/medium rules across distinct stages) -> 8 scan groups.
    dyn_rules = [
        {**sop_rule('dyn-01', ['动1A', '动1B'], mode='any', stage='动态安全一'), 'riskLevel': '中'},
        {**sop_rule('dyn-02', ['动2A', '动2B'], mode='any', stage='动态安全一'), 'riskLevel': '中'},
        {**sop_rule('dyn-03', ['动3A', '动3B'], mode='any', stage='安全必讲'), 'riskLevel': '高'},
        {**sop_rule('dyn-04', ['动4A', '动4B'], mode='any', stage='动态风险二'), 'riskLevel': '高'},
        {**sop_rule('dyn-05', ['动5A', '动5B'], mode='any', stage='动态风险三'), 'riskLevel': '高'},
    ]
    rules_18 = [*base_rules, *dyn_rules]
    scan_groups = _pack_groups(rules_18, max_points=8)
    assert len(scan_groups) >= 8

    # First point of each base rule (plus dyn-03) is covered in main & fast-scan; dyn-01, dyn-02, dyn-04, dyn-05 are
    # completely uncovered in fast-scan -> remnants span 6+ distinct scan groups!
    covered_first = {
        r['recognitionPoints'][0]['name']
        for r in [*base_rules, dyn_rules[2]]
    }
    segs = [
        sop_segment(1, '基础覆盖原文。'),
        sop_segment(2, '深度复核补回原文。'),
    ]
    prior = review(
        runtime=ModelDouble(
            lambda p: answer_each(p, lambda n: judgment([sop_ref(segs[0], segs[0]['text'])]) if n in covered_first else judgment())
        ),
        rules=rules_18, segments=segs, phase='main', through_seq=2, phase_final=True, phase_seal=True,
    )

    s_same = Settings(_env_file=None, model_backend='hiagent_workflow', v07_model_thinking='disabled')
    deep_batches: list[list[str]] = []

    class TrackingRuntime(ModelDouble):
        settings = s_same

        def call(self, key, prompt, payload, schema, **kwargs):
            cap = kwargs.get('capability')
            if cap == 'sop_final_review' and payload.get('operation') == 'scan':
                deep_batches.append([
                    f"{r['id']}:{pt['name']}" for r in payload['rules'] for pt in r['recognitionPoints']
                ])
                return schema.model_validate(answer_each(payload, lambda n: judgment([sop_ref(segs[1], segs[1]['text'])])))
            return super().call(key, prompt, payload, schema, **kwargs)

    def fast_scan_only(payload):
        return answer_each(payload, lambda n: judgment([sop_ref(segs[0], segs[0]['text'])]) if n in covered_first else judgment())

    res = review_coverage(
        runtime=TrackingRuntime(fast_scan_only),
        rules=rules_18, segments=segs, phase='final', through_seq=2,
        main_baseline=prior, phase_final=True, phase_seal=True,
        group_max_points=8,
    )
    # Solo <=4-pt covered sop-base-08 skipped; all remaining remnants from 6+ scan groups re-packed into <=3 batches (each <=8 pts)!
    all_deep_items = [item for batch in deep_batches for item in batch]
    assert not any(item.startswith('sop-base-08:') for item in all_deep_items)
    assert any(item.startswith('sop-base-09:') for item in all_deep_items)
    assert any(item.startswith('sop-base-11:') for item in all_deep_items)
    assert any(item.startswith('dyn-01:') for item in all_deep_items)
    assert any(item.startswith('dyn-04:') for item in all_deep_items)
    assert any(item.startswith('dyn-05:') for item in all_deep_items)
    assert all(len(batch) <= 8 for batch in deep_batches)
    assert len(deep_batches) <= 3  # compressed from 6+ per-group calls into packed 8-pt batches!
    assert res['covered_rule_count'] == len(rules_18)


def test_r1_p1_3_and_p1_4_prefix_v11_optional_anchors_key_and_prompt_consistency():
    assert _PREFIX == 'minutes/v12'

    r_macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息')
    s1 = source('main', 1, '航班宏观信息。')
    s2 = source('main', 2, '补充信息。')
    route_entry = {'main_seqs': [1, 2], 'supplement_seqs': []}
    k_none = verified_topic_key_for(f'{_PREFIX}/aligned', r_macro, route_entry, [ref(s2)])
    k_empty = verified_topic_key_for(f'{_PREFIX}/aligned', r_macro, route_entry, [ref(s2)], optional_anchors=[])
    k_opt1 = verified_topic_key_for(f'{_PREFIX}/aligned', r_macro, route_entry, [ref(s2)], optional_anchors=[ref(s1)])
    k_opt2 = verified_topic_key_for(f'{_PREFIX}/aligned', r_macro, route_entry, [ref(s2)], optional_anchors=[ref(s2)])
    assert k_none == k_empty
    assert k_opt1 != k_none
    assert k_opt1 != k_opt2

    # P1-4: Zero contradictory "只读 context_segments" wording in DRAFT_PROMPT / DRAFT_RETRY_PROMPT
    assert '只读 context_segments' not in DRAFT_PROMPT
    assert '衔接处可按需精确引用的 ±1 邻段 context_segments' in DRAFT_PROMPT
    assert '所引原段 text' in DRAFT_PROMPT
    assert '所引 segments 原文 text' not in DRAFT_PROMPT


def test_r1_p1_5_excerpt_repeated_phrase_multiturn_cluster_and_cross_period_clause_split():
    # 1) _CLAUSE_SPLIT_RE splits cleanly at sentence periods (。！？；\n) instead of straddling across 。
    cross_sent = '第一句内容很长需要截断处理。第二句开头紧随其后，并且还有逗号分句。'
    clauses = _clause_spans(cross_sent, 0, len(cross_sent))
    clause_texts = [cross_sent[s:e] for s, e in clauses]
    assert clause_texts == ['第一句内容很长需要截断处理。', '第二句开头紧随其后，', '并且还有逗号分句。']

    # 2) Repeated phrase at index 0 vs late 2-span cluster in >260-char segment:
    # _select_best_excerpt MUST score exact (start, end) ranges and pick the 2-span cluster!
    repeated = '请各号位按标准完成复核确认工作。'
    filler_a = '甲' * 110 + '，' + '乙' * 110 + '。'
    late_b = '后舱灭火瓶压力表指针处于绿区且铅封完好无松动，须做好上机核验记录。'
    late_c = '同时复核便携式氧气瓶压力指示与应急撤离口令，确保全员掌握处置步骤。'
    text = repeated + filler_a + repeated + late_b + late_c
    assert len(text) > 260
    second_pos = text.index(repeated, len(repeated))
    b_pos = text.index(late_b)
    c_pos = text.index(late_c)
    span_early = (0, len(repeated))
    span_late_rep = (second_pos, second_pos + len(repeated))
    span_late_b = (b_pos, b_pos + len(late_b))
    span_late_c = (c_pos, c_pos + len(late_c))

    best = _select_best_excerpt(text, [span_early, span_late_rep, span_late_b, span_late_c])
    assert len(best) <= 260
    assert repeated in best and late_b in best and late_c in best

    # 3) Multi-turn >260 cluster preservation in _merge_turn_evidence (both via public_block & direct call)
    seg = source('main', 1, text)
    sources = {('main', seg['segment_id'], seg['seq']): seg}
    shown = Presented([seg], sources)
    qa_blk = Block.model_validate(qa(
        '长段多轮聚合',
        [
            {'role': 'question', 'text': '开场提醒。',
             'evidence': [{'phase': 'main', 'seq': 1, 'quote': '甲甲甲甲甲甲甲甲甲甲'}]},
            {'role': 'answer', 'text': '答复一：复核灭火瓶压力。',
             'evidence': [{'phase': 'main', 'seq': 1, 'quote': '后舱灭火瓶压力表指针处于绿区且铅封完好'}]},
            {'role': 'answer', 'text': '答复二：复核氧气瓶与撤离口令。',
             'evidence': [{'phase': 'main', 'seq': 1, 'quote': '便携式氧气瓶压力指示与应急撤离口令'}]},
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    rendered = public_block(qa_blk, shown)
    assert len(rendered['evidence']) == 1
    merged_quote = rendered['evidence'][0]['quote']
    assert len(merged_quote) <= 260
    assert '后舱灭火瓶压力表指针处于绿区' in merged_quote
    assert '便携式氧气瓶压力指示与应急撤离口令' in merged_quote

    # Direct _merge_turn_evidence call without turn_spans also preserves 2-turn cluster over far outlier
    direct_merged = _merge_turn_evidence(rendered['turns'], sources)
    assert len(direct_merged) == 1
    assert '后舱灭火瓶压力表指针处于绿区' in direct_merged[0]['quote']
    assert '便携式氧气瓶压力指示与应急撤离口令' in direct_merged[0]['quote']


def test_r1_p2_7_and_p2_8_tail_smuggling_blocked_and_retry_drops_neighbor_promotion():
    # P2-7: same-round Q1(1, 40) -> A1(2) tail smuggling MUST be rejected in dialogue mode!
    segs = {seq: source('main', seq, f'第{seq}段详细会议原话内容。') for seq in (1, 2, 3, 4, 33, 34, 37, 38, 40)}
    shown = Presented(list(segs.values()), {('main', s['segment_id'], s['seq']): s for s in segs.values()})

    with pytest.raises(MinutesError) as err_single:
        public_block(Block.model_validate(qa(
            '单轮尾段偷渡',
            [
                {'role': 'question', 'text': '提问偷渡尾段。', 'evidence': [source_ref(segs[1]), source_ref(segs[40])]},
                turn('answer', segs[2], '答复仅在第2段。'),
            ],
            mode='dialogue',
            include_top_evidence=False,
        )), shown)
    assert err_single.value.code == 'MODEL_INVALID_OUTPUT'

    with pytest.raises(MinutesError) as err_multi:
        public_block(Block.model_validate(qa(
            '多轮尾段偷渡',
            [
                {'role': 'question', 'text': '首轮提问偷渡尾段。', 'evidence': [source_ref(segs[1]), source_ref(segs[40])]},
                turn('answer', segs[2], '首轮答复。'),
                turn('question', segs[3], '二轮提问。'),
                turn('answer', segs[4], '二轮答复。'),
            ],
            mode='dialogue',
            include_top_evidence=False,
        )), shown)
    assert err_multi.value.code == 'MODEL_INVALID_OUTPUT'

    # Late purser recap A1=[34, 40] -> Q2=[37] -> A2=[38] STILL passes!
    ok_recap = public_block(Block.model_validate(qa(
        '后段回补合法',
        [
            turn('question', segs[33], '首轮提问。'),
            {'role': 'answer', 'text': '答复及后段回补。', 'evidence': [source_ref(segs[34]), source_ref(segs[40])]},
            turn('question', segs[37], '二轮追问。'),
            turn('answer', segs[38], '二轮答复。'),
        ],
        mode='dialogue',
        include_top_evidence=False,
    )), shown)
    assert len(ok_recap['turns']) == 4

    # P2-8: when context budget drops context_segments on retry, Stage 1.5 neighbor promotion MUST be disabled for that retry!
    s1 = source('main', 1, '主议题段确认灭火瓶位置。')
    s2 = source('main', 2, '相邻过渡段补充说明冷却监控要求。')
    work = data([rule('equip', '应急设备检查')], [s1, s2], claims={('equip', '确认'): [s1]}, origins={'equip': 'main'})

    class DropContextOnRetryReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') == 'minutes_draft_retry' and 'context_segments' in payload:
                return False
            return super().fits(prompt, payload, schema)

    retry_neighbor_rejected = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('equip', main_seqs=[1])]}
        if payload['operation'] == 'minutes_draft':
            # Trigger retry by omitting required anchor s1
            return {'blocks': []}
        assert 'context_segments' not in payload
        if not key.endswith(':2'):
            # Retry 1 attempts to cite dropped neighbor s2 verbatim -> MUST be rejected since retry_presented has no context_segments!
            return {'blocks': [
                paragraph(s1, '确认灭火瓶位置。'),
                {'phase': 'main', 'kind': 'paragraph', 'text': '引用被裁剪邻段。',
                 'evidence': [{'phase': 'main', 'seq': 2, 'quote': '相邻过渡段补充说明冷却监控要求'}]},
            ]}
        # Retry 2 receives validation_errors proving neighbor citation was rejected!
        retry_neighbor_rejected.extend(payload['validation_errors'])
        return {'blocks': [paragraph(s1, '确认灭火瓶位置。')]}

    doc = generate(runtime=DropContextOnRetryReplay(respond), align_final_evidence=True, **work)
    assert retry_neighbor_rejected and any('seq=2' in msg for msg in retry_neighbor_rejected)
    assert len(topic(doc['sections'], 'equip')['blocks']) == 1


# ===========================================================================
# Round 2 Benchmark Gap Fixes (Gaps 1-3)
# ===========================================================================


def test_r2_gap1_main_covered_rule_with_supplement_only_final_anchors_falls_back_to_main_baseline(caplog):
    """Updated for v2.0.2 M1: covered in main_baseline, supplement-only anchors in final_coverage.

    Under v2.0.2 M1, final_coverage supplement citations release supplement anchors and set
    supplement_required=True even for main-covered rules, while scoping pure_supplement_ids to
    originally-omitted rules so main-covered rules keep main routes and pure supplement rules
    still strip stray main routes.
    """
    r_gate = rule('sop-base-13', '目标关门时间与特情报告', stage='运行必讲', points=('目标关门时间', '特情报告'))
    r_macro = rule('sop-base-07', '航班信息与重点风险识别', stage='航班信息', points=('人的因素', '重点风险判断'))
    r_supp_only = rule('sop-base-01', '职业形象与飞行装具检查', stage='协作确认', points=('职业形象检查',))
    rules = [r_supp_only, r_macro, r_gate]

    m1 = source('main', 1, '今天航班客座率九成，关注雷雨天气和老年旅客。')
    m2 = source('main', 2, '目标关门时间为起飞前十五分钟，特情第一时间汇报。')
    s1 = source('supplement', 1, '补录核对职业形象和手表装具，组员确认无异常。')
    s2 = source('supplement', 2, '补录再次重申天气变化和重点风险提示。')
    s3 = source('supplement', 3, '补录再次确认目标关门时间及特情联动要求。')
    segments = [m1, m2, s1, s2, s3]

    # main_baseline covered sop-base-07 (m1) and sop-base-13 (m2), omitted sop-base-01.
    main_baseline = coverage(
        rules, 2, scope='main',
        claims={('sop-base-07', '人的因素'): [m1], ('sop-base-13', '目标关门时间'): [m2]},
        origins={'sop-base-07': 'main', 'sop-base-13': 'main'},
    )
    # Independent final_coverage anchored sop-base-07 and sop-base-13 SOLELY on supplement segments!
    final_coverage = coverage(
        rules, 3, scope='final',
        claims={
            ('sop-base-01', '职业形象检查'): [s1],
            ('sop-base-07', '重点风险判断'): [s2],
            ('sop-base-13', '目标关门时间'): [s3],
        },
        origins={'sop-base-01': 'supplement', 'sop-base-07': 'supplement', 'sop-base-13': 'supplement'},
    )

    # 1) Direct review_anchors check: v2.0.2 M1 releases supplement refs cited by final_coverage.
    sources, through = locked_sources(segments, supplement_used=True)
    caplog.clear()
    with caplog.at_level('INFO'):
        anchors = review_anchors(
            rules, sources, through,
            main_baseline=main_baseline, final_coverage=final_coverage, supplement_used=True,
        )
    assert [(r['phase'], r['seq']) for r in anchors['sop-base-13']] == [('supplement', 3)]
    assert [(r['phase'], r['seq']) for r in anchors['sop-base-07']] == [('supplement', 2)]
    assert [(r['phase'], r['seq']) for r in anchors['sop-base-01']] == [('supplement', 1)]
    assert not any(
        'minutes_coverage_anchor_fallback_main_baseline' in rec.getMessage()
        for rec in caplog.records
    )

    # 2) Full generate() check: main-covered rules retain main blocks + release supplement blocks,
    #    while originally-omitted sop-base-01 strips stray main routes.
    work = {
        'rules': rules,
        'segments': segments,
        'meeting_info': {
            'flight_no': 'CZ3002', 'flight_date': '2026-12-09', 'supplement_used': True,
        },
        'main_baseline': main_baseline,
        'final_coverage': final_coverage,
    }
    seen_route_anchors = []
    seen_drafts: dict[str, dict] = {}

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            seen_route_anchors.extend(payload['coverage_anchors'])
            return {'routes': [
                route_item('sop-base-01', main_seqs=[1], supplement_seqs=[1]),
                route_item('sop-base-07', main_seqs=[1], supplement_seqs=[2]),
                route_item('sop-base-13', main_seqs=[2], supplement_seqs=[3]),
            ]}
        ident = payload['rule']['id']
        seen_drafts[ident] = payload
        if ident == 'sop-base-01':
            assert payload['supplement_required'] is True
            assert [(s['phase'], s['seq']) for s in payload['segments']] == [('supplement', 1)]
            return {'blocks': [paragraph(s1, '补录完成职业形象与飞行装具确认。')]}
        if ident == 'sop-base-07':
            assert payload['supplement_required'] is True
            assert [(s['phase'], s['seq']) for s in payload['segments']] == [('main', 1), ('supplement', 2)]
            assert [(c['phase'], c['seq']) for c in payload['coverage_evidence']] == [('supplement', 2)]
            return {'blocks': [
                paragraph(m1, '本班客座率九成，重点关注雷雨天气与老年旅客风险。'),
                paragraph(s2, '补录再次重申天气变化和重点风险提示。'),
            ]}
        if ident == 'sop-base-13':
            assert payload['supplement_required'] is True
            assert [(s['phase'], s['seq']) for s in payload['segments']] == [('main', 2), ('supplement', 3)]
            assert [(c['phase'], c['seq']) for c in payload['coverage_evidence']] == [('supplement', 3)]
            return {'blocks': [
                paragraph(m2, '明确目标关门时间为起飞前十五分钟，特情第一时间汇报。'),
                paragraph(s3, '补录再次确认目标关门时间及特情联动要求。'),
            ]}
        raise AssertionError(f'unexpected topic {ident}')

    doc = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    # coverage_anchors sent to Stage 1 released supplement anchors for all three rules under M1.
    anchor_by_id = {row['rule_id']: row for row in seen_route_anchors}
    assert anchor_by_id['sop-base-13'] == {'rule_id': 'sop-base-13', 'main_seqs': [], 'supplement_seqs': [3]}
    assert anchor_by_id['sop-base-07'] == {'rule_id': 'sop-base-07', 'main_seqs': [], 'supplement_seqs': [2]}
    assert anchor_by_id['sop-base-01'] == {'rule_id': 'sop-base-01', 'main_seqs': [], 'supplement_seqs': [1]}

    # sop-base-13 and sop-base-07 keep main blocks AND emit released supplement blocks; sop-base-01 stays supplement-only.
    main_ids = [t['rule_id'] for sec in doc['sections'] for t in sec['topics']]
    supp_ids = [t['rule_id'] for sec in doc['supplement_sections'] for t in sec['topics']]
    assert main_ids == ['sop-base-07', 'sop-base-13']
    assert supp_ids == ['sop-base-01', 'sop-base-07', 'sop-base-13']
    assert topic(doc['sections'], 'sop-base-13')['blocks'][0]['evidence'] == [ref(m2)]
    assert topic(doc['sections'], 'sop-base-07')['blocks'][0]['evidence'] == [ref(m1)]
    assert topic(doc['supplement_sections'], 'sop-base-01')['blocks'][0]['evidence'] == [ref(s1)]
    assert topic(doc['supplement_sections'], 'sop-base-07')['blocks'][0]['evidence'] == [ref(s2)]
    assert topic(doc['supplement_sections'], 'sop-base-13')['blocks'][0]['evidence'] == [ref(s3)]


def test_r2_gap2_and_gap3_prompts_and_substantive_deep_verify_filter():
    # Gap 2: Specialized safety case routing + macro overview paragraph-only guard
    assert '二次开门' in ROUTE_PROMPT and '舱门风险防控' in ROUTE_PROMPT and 'sop-base-09' in ROUTE_PROMPT
    assert '锂电池风险管控' in ROUTE_PROMPT and 'sop-base-11' in ROUTE_PROMPT
    assert '宏观总览议题护栏' in DRAFT_PROMPT
    assert '严禁在宏观总览议题中展开专职安全规则的完整 kind="case" 案例块或 kind="qa" 抽查块' in DRAFT_PROMPT

    # Gap 3 (updated in v2.0.2 M2): real-answer QA guard replaces forced 1-2 segment confirmation Q&A; sop-base-11 2-subtopic split retained
    assert '仅 1–2 段的简短主持-组员核查确认问答' not in DRAFT_PROMPT
    assert '只有存在组员/他人的真实应答' in DRAFT_PROMPT
    assert '通信员报告要素' in DRAFT_PROMPT and '火情可控性判断' in DRAFT_PROMPT and '拆分为 2 个独立的 qa 块' in DRAFT_PROMPT

    # Gap 3: High-risk >4-pt covered rule skips lone non-key point ("补充与确认"),
    # retains lone key point ("威胁与差错识别"), retains >=2 non-key points, and NEVER skips uncovered rule!
    r_lone_confirm = {
        **sop_rule('r_lone_confirm', ['舱门责任确认', '补充与确认'], mode='any', stage='安全必讲'),
        'riskLevel': '高',
    }
    r_lone_threat = {
        **sop_rule('r_lone_threat', ['基础应急要求', '威胁与差错识别'], mode='any', stage='安全必讲'),
        'riskLevel': '高',
    }
    r_two_nonkey = {
        **sop_rule('r_two_nonkey', ['颠簸信息与服务决策', 'TEM防控措施', '补充与确认'], mode='any', stage='安全必讲'),
        'riskLevel': '高',
    }
    r_uncov_confirm = {
        **sop_rule('r_uncov_confirm', ['补充与确认'], mode='any', stage='安全必讲'),
        'riskLevel': '高',
    }
    test_rules = [r_lone_confirm, r_lone_threat, r_two_nonkey, r_uncov_confirm]
    # All 4 pack into a single 8-point (>4) group!
    assert [sum(len(r['recognitionPoints']) for r in g) for g in _pack_groups(test_rules, max_points=8)] == [8]

    segs = [
        sop_segment(1, '舱门责任确认、基础应急要求、颠簸信息与服务决策已覆盖。'),
        sop_segment(2, '威胁与差错识别、TEM防控措施、补充与确认均在深度复核中补回。'),
    ]
    covered_init = {'舱门责任确认', '基础应急要求', '颠簸信息与服务决策'}
    prior = review(
        runtime=ModelDouble(lambda p: answer_each(p, lambda n: judgment([sop_ref(segs[0], n)]) if n in covered_init else judgment())),
        rules=test_rules, segments=segs, phase='main', through_seq=2, phase_final=True, phase_seal=True,
    )

    s_same = Settings(_env_file=None, model_backend='hiagent_workflow', v07_model_thinking='disabled')
    deep_items: list[tuple[str, str]] = []

    class FilterTrackingRuntime(ModelDouble):
        settings = s_same

        def call(self, key, prompt, payload, schema, **kwargs):
            if kwargs.get('capability') == 'sop_final_review' and payload.get('operation') == 'scan':
                deep_items.extend((r['id'], pt['name']) for r in payload['rules'] for pt in r['recognitionPoints'])
                return schema.model_validate(answer_each(payload, lambda n: judgment([sop_ref(segs[1], n)])))
            return super().call(key, prompt, payload, schema, **kwargs)

    res = review_coverage(
        runtime=FilterTrackingRuntime(
            lambda p: answer_each(p, lambda n: judgment([sop_ref(segs[0], n)]) if n in covered_init else judgment())
        ),
        rules=test_rules, segments=segs, phase='final', through_seq=2,
        main_baseline=prior, phase_final=True, phase_seal=True, group_max_points=8,
    )
    assert ('r_lone_confirm', '补充与确认') not in deep_items
    assert ('r_lone_threat', '威胁与差错识别') in deep_items
    assert ('r_two_nonkey', 'TEM防控措施') in deep_items
    assert ('r_two_nonkey', '补充与确认') in deep_items
    assert ('r_uncov_confirm', '补充与确认') in deep_items
    assert res['covered_rule_count'] == len(test_rules)
