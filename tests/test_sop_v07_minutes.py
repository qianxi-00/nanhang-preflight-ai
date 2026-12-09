from copy import deepcopy
from datetime import datetime, timedelta
import json

import pytest
from pydantic import ValidationError

from preflight_ai.modules.meeting_minutes._v07_content import (
    Block,
    DraftOutput,
    MinutesError,
    Presented,
    public_block,
)
from preflight_ai.modules.meeting_minutes.v07 import generate
from test_sop_v07_api_contract import SCHEMAS, schema_accepts


class Replay:
    """Model boundary with an isolated JSON memo store."""

    def __init__(self, respond, *, window_parts=100):
        self.respond = respond
        self.window_parts = window_parts
        self.calls = []
        self.capabilities = []
        self.work = {}

    def fits(self, prompt, payload, schema):
        return payload.get('operation') != 'minutes_route' or len(payload['segments']) <= self.window_parts

    def call(self, key, prompt, payload, schema, *, capability=None):
        assert self.fits(prompt, payload, schema)
        self.calls.append((key, deepcopy(payload)))
        self.capabilities.append(capability)
        return schema.model_validate(self.respond(key, payload))

    def memo(self, key, compute, *, cache_if=None):
        if key not in self.work:
            value = compute()
            if cache_if is not None and not cache_if(value):
                return value
            self.work[key] = json.loads(json.dumps(value))
        return deepcopy(self.work[key])


def rule(ident, title, mode='any', points=('确认',), stage='协作确认'):
    return {
        'id': ident, 'name': title, 'sopStage': stage, 'riskLevel': '中', 'coverageMode': mode,
        'recognitionPoints': [{'name': point, 'description': f'明确{point}。'} for point in points],
    }


def source(phase, seq, text, speaker='anonymous-replay-id', **audio):
    return dict(phase=phase, segment_id=f'{phase}-{seq}', seq=seq, text=text, speaker_id=speaker, **audio)


def source_ref(segment, quote=None):
    return {
        'phase': segment['phase'],
        'segment_id': segment['segment_id'],
        'seq': segment['seq'],
        'quote': segment['text'] if quote is None else quote,
    }


def ref(segment, quote=None):
    return {
        'phase': segment['phase'],
        'segment_id': segment['segment_id'],
        'seq': segment['seq'],
        'quote': quote if quote is not None else segment['text'],
    }


def route_item(ident, *, main_seqs=(), supplement_seqs=(), notes=''):
    return {
        'rule_id': ident,
        'main_seqs': list(main_seqs),
        'supplement_seqs': list(supplement_seqs),
        'notes': notes,
    }


def rendered_paragraph(segment, text=None):
    return dict(kind='paragraph', text=text or segment['text'], evidence=[ref(segment)])


def rendered_turn(role, segment, text=None):
    return dict(role=role, text=text or segment['text'], evidence=[ref(segment)])


def coverage(rules, through, *, scope, claims, origins):
    # Coverage is frozen test input from the independent review, never produced by the fake model.
    items = []
    for current in rules:
        ident = current['id']
        points = []
        missing = []
        evidence = []
        for point in current['recognitionPoints']:
            sources = claims.get((ident, point['name']), [])
            points.append(dict(
                point_name=point['name'], point_description=point['description'],
                status='covered' if sources else 'uncovered',
                evidence_segment_ids=[seg['segment_id'] for seg in sources],
            ))
            if not sources:
                missing.append(point['name'])
            for seg in sources:
                cite = {**ref(seg), **{key: val for key, val in seg.items() if key.startswith('audio_')}}
                if cite not in evidence:
                    evidence.append(cite)
        origin = origins.get(ident)
        items.append(dict(
            rule_id=ident, rule_name=current['name'], sop_stage=current['sopStage'],
            risk_level=current['riskLevel'], coverage_mode=current['coverageMode'],
            status='covered' if origin else 'uncovered', covered_by=origin,
            explanation='合成回放结论。', point_results=points, missing_points=missing,
            evidence=evidence,
        ))
    return dict(
        phase_scope=scope, phase_final=True, through_seq=through,
        covered_rule_count=len(origins), total_rule_count=len(rules),
        coverage_rate=len(origins) / len(rules), rules=items,
        omitted_rule_ids=[item['rule_id'] for item in items if item['status'] == 'uncovered'],
    )


def topic(sections, ident):
    return next(item for stage in sections for item in stage['topics'] if item['rule_id'] == ident)


def paragraph(segment, text=None):
    return dict(phase=segment['phase'], kind='paragraph', text=text or segment['text'], evidence=[source_ref(segment)])


def turn(role, segment, text=None):
    return dict(role=role, text=text or segment['text'], evidence=[source_ref(segment)])


def qa(title, turns, *, mode='dialogue', include_top_evidence=True):
    block = dict(
        phase=turns[0]['evidence'][0]['phase'],
        kind='qa',
        title=title,
        source_mode=mode,
        turns=turns,
    )
    if include_top_evidence:
        block['evidence'] = [cite for line in turns for cite in line['evidence']]
    return block


def case_block(title, *, phase='main', text=None, turns=None, evidence=None):
    block = {'phase': phase, 'kind': 'case', 'title': title}
    if text is not None:
        block['text'] = text
    if turns is not None:
        block['turns'] = turns
    if evidence is not None:
        block['evidence'] = evidence
    return block


def data(rules, segments, *, used=False, claims=None, origins=None):
    main_seq = max((seg['seq'] for seg in segments if seg['phase'] == 'main'), default=0)
    last_phase = 'supplement' if used else 'main'
    last_seq = max((seg['seq'] for seg in segments if seg['phase'] == last_phase), default=0)
    return dict(
        rules=rules, segments=segments,
        meeting_info=dict(
            flight_no='REPLAY01', flight_date='2026-11-24', supplement_used=used,
            crew_leader_employee_no='replay-private-meta',
        ),
        main_baseline=coverage(rules, main_seq, scope='main', claims={}, origins={}),
        final_coverage=coverage(rules, last_seq, scope='final', claims=claims or {}, origins=origins or {}),
    )


def test_two_stage_map_reduce_reconciles_main_supplement_and_other_matters():
    rules = [
        rule('duty', '分工确认'),
        rule('equipment', '交接检查', 'all', ('清单', '交接')),
        rule('record', '档案确认', stage='安全协作'),
        rule('extra', '文本确认'),
    ]
    duty = source('main', 1, '二号位负责资料核对。', audio_start_ms=0, audio_end_ms=1800)
    check = source('main', 2, '已经核对交接清单。')
    other = source('main', 3, '散会后请关灯。')
    handover = source('supplement', 1, '现在确认已经完成装备交接。')
    repeat = source('supplement', 2, '再说一次，二号位负责资料核对。')
    irrelevant = source('supplement', 3, '还没有看到档案归档结果。')
    work = data(
        rules, [duty, check, other, handover, repeat, irrelevant], used=True,
        claims={('duty', '确认'): [duty], ('equipment', '清单'): [check], ('equipment', '交接'): [handover]},
        origins={'duty': 'main', 'equipment': 'supplement'},
    )
    drafted = {
        'duty': [paragraph(duty, '会上明确由二号位负责资料核对。')],
        'equipment': [
            paragraph(check, '主会已核对交接清单。'),
            paragraph(handover, '补录确认已完成装备交接。'),
        ],
        None: [paragraph(other, '散会后需关闭协作室照明。')],
    }

    def respond(key, payload):
        assert 'replay-private-meta' not in json.dumps(payload)
        if payload['operation'] == 'minutes_route':
            assert {row['rule_id'] for row in payload['coverage_anchors']} == {'duty', 'equipment'}
            return {'routes': [
                route_item('duty', main_seqs=[1], supplement_seqs=[2]),
                route_item('equipment', main_seqs=[2], supplement_seqs=[1]),
                route_item('record', supplement_seqs=[3]),
                route_item(None, main_seqs=[3], supplement_seqs=[2]),
            ]}
        if payload['operation'] == 'minutes_draft_batch':
            topics_out = []
            for item in payload['topics']:
                tid = item['topic_id']
                if tid == 'duty':
                    assert item['supplement_required'] is False
                    assert item['citable_seqs']['supplement'] == []
                if tid == 'equipment':
                    assert item['supplement_required'] is True
                    assert 2 in item['citable_seqs']['main'] and 1 in item['citable_seqs']['supplement']
                topics_out.append({'topic_id': tid, 'blocks': drafted.get(tid, [])})
            return {'topics': topics_out}
        ident = payload['rule']['id'] if payload['rule'] else None
        if ident == 'duty':
            # Duty was covered by main in final review -> supplement_required is False and no supplement segments shown.
            assert payload['supplement_required'] is False
            assert all(seg['phase'] == 'main' for seg in payload['segments'])
        if ident == 'equipment':
            assert payload['supplement_required'] is True
            assert {(seg['phase'], seg['seq']) for seg in payload['segments']} >= {('main', 2), ('supplement', 1)}
        return {'blocks': drafted.get(ident, [])}

    replay = Replay(respond)
    original = deepcopy(work)
    result = generate(runtime=replay, **work)

    assert work == original
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert set(result) == {'title', 'generated_at', 'meeting_info', 'sections', 'supplement_sections'}
    assert result['title'] == 'REPLAY01 航前协作会议纪要'
    assert datetime.fromisoformat(result['generated_at']).utcoffset() == timedelta(0)
    assert result['meeting_info'] == work['meeting_info']
    assert [group['sop_stage'] for group in result['sections']] == ['协作确认', '其他会议事项']
    assert [item['rule_id'] for item in result['sections'][0]['topics']] == ['duty', 'equipment']
    assert topic(result['sections'], 'duty')['blocks'] == [{
        'kind': 'paragraph',
        'text': '会上明确由二号位负责资料核对。',
        'evidence': [dict(ref(duty), audio_start_ms=0, audio_end_ms=1800)],
    }]
    assert topic(result['sections'], None)['blocks'][0]['evidence'] == [ref(other)]
    assert [item['rule_id'] for group in result['supplement_sections'] for item in group['topics']] == ['equipment']
    assert topic(result['supplement_sections'], 'equipment')['blocks'][0]['evidence'] == [ref(handover)]
    assert 'speaker_id' not in json.dumps(result) and 'anonymous-replay-id' not in json.dumps(result)
    assert work['final_coverage']['omitted_rule_ids'] == ['record', 'extra']
    # Single Stage 1 route call + dedicated single-topic Stage 2 draft calls (duty, equipment, other).
    assert [key for key, _ in replay.calls if '/route/' in key] == ['minutes/v12/route/0/0']
    assert len([key for key, _ in replay.calls if '/draft' in key]) == 3
    assert replay.capabilities == ['minutes_route', 'minutes_compose', 'minutes_compose', 'minutes_compose']


def test_stage1_windows_only_when_exceeding_context_budget_and_merges_routes():
    current = rule('duty', '分工确认')
    parts = [source('main', i, f'合成占位{i}。') for i in range(1, 12)]
    question = parts[0] = source('main', 1, '请复习本机型灭火瓶存放位置与使用方法。', 'leader')
    answer = parts[5] = source('main', 6, '前舱两个、后舱三个，拔保险对准火源根部喷射。', 'crew-1')
    closing = parts[8] = source('main', 9, '上机后请逐一检查本区域灭火瓶位置与压力表。', 'leader')
    case_bg = parts[9] = source('main', 10, '某航班巡航阶段旅客电子设备突发冒烟，机组迅速控制。', 'leader')
    case_act = parts[10] = source('main', 11, '发生火情立即成立三人灭火小组并做好信息传递。', 'leader')
    work = data([current], parts, claims={('duty', '确认'): [closing]}, origins={'duty': 'main'})

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            seqs = [s['seq'] for s in payload['segments'] if s['seq'] in (1, 6, 9, 10, 11)]
            return {'routes': [route_item('duty', main_seqs=seqs, notes='含三轮复习与冒烟案例')] if seqs else []}
        # Stage 2 puts routed citable segments in payload['segments'] and physically isolates ±1 neighbors into context_segments.
        assert {s['seq'] for s in payload['segments']} == {1, 6, 9, 10, 11}
        assert {s['seq'] for s in payload.get('context_segments', [])} == {2, 5, 7, 8}
        assert payload['routed_seqs'] == {'main': [1, 6, 9, 10, 11], 'supplement': []}
        return {'blocks': [
            qa('灭火瓶复习', [
                turn('question', question, '请复习本机型灭火瓶的位置及使用方法。'),
                turn('answer', answer, '组员说明前后舱存放数量与位置，并复述拔保险、对准火焰根部喷射等步骤。'),
                turn('question', closing, '上机后检查本区域灭火瓶位置与压力表，做好应急准备。'),
            ], mode='dialogue', include_top_evidence=False),
            case_block('电子设备冒烟案例', turns=[
                turn('question', case_bg, '某航班巡航阶段旅客电子设备突发冒烟，乘务组迅速控制设备。'),
                turn('answer', case_act, '发生火情时立即成立三人灭火小组，做好现场指挥与信息传递。'),
            ]),
        ]}

    replay = Replay(respond, window_parts=4)
    result = generate(runtime=replay, **work)

    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    windows = sorted(([s['seq'] for s in value['segments']] for key, value in replay.calls if '/route/' in key),
                     key=lambda w: w[0])
    assert len(windows) > 1 and set().union(*map(set, windows)) == set(range(1, 12))
    assert all(left[-2:] == right[:2] for left, right in zip(windows, windows[1:]))

    blocks = topic(result['sections'], 'duty')['blocks']
    assert [b['kind'] for b in blocks] == ['qa', 'case']
    assert [line['role'] for line in blocks[0]['turns']] == ['question', 'answer', 'question']
    assert [line['evidence'][0]['seq'] for line in blocks[0]['turns']] == [1, 6, 9]
    assert [cite['seq'] for cite in blocks[0]['evidence']] == [1, 6, 9]
    assert [line['role'] for line in blocks[1]['turns']] == ['question', 'answer']
    assert [cite['seq'] for cite in blocks[1]['evidence']] == [10, 11]
    assert result['supplement_sections'] == []


def test_three_turn_qa_and_case_card_contracts():
    q_open = source('main', 1, '请复习岗位职责。')
    a_mid = source('main', 2, '复述了舱门分工与撤离区域。')
    a_mid2 = source('main', 3, '补充复述了应急携带物品。')
    q_close = source('main', 4, '全航程牢记分工并落实。')
    unanswered = source('main', 5, '到站后谁跟进交接？')
    brief_case = source('main', 6, '另提及一例手机冒烟事件，本次不涉及，未展开。')
    all_segs = [q_open, a_mid, a_mid2, q_close, unanswered, brief_case]
    shown = Presented(all_segs, {('main', s['segment_id'], s['seq']): s for s in all_segs})

    # 3-turn Q -> A1, A2 -> Q (dialogue)
    qa3 = public_block(Block.model_validate(qa(
        '岗位职责复习',
        [turn('question', q_open), turn('answer', a_mid2), turn('answer', a_mid), turn('question', q_close)],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert [line['role'] for line in qa3['turns']] == ['question', 'answer', 'answer', 'question']
    assert [line['evidence'][0]['seq'] for line in qa3['turns']] == [1, 2, 3, 4]
    assert [cite['seq'] for cite in qa3['evidence']] == [1, 2, 3, 4]

    # 3-turn Q -> A -> Q (summarized)
    qa_sum = public_block(Block.model_validate(qa(
        '分工归纳',
        [turn('question', q_open), turn('answer', a_mid), turn('question', q_close)],
        mode='summarized', include_top_evidence=False,
    )), shown)
    assert qa_sum['source_mode'] == 'summarized'
    assert [line['role'] for line in qa_sum['turns']] == ['question', 'answer', 'question']

    # Unanswered real dialogue Q
    qa_unanswered = public_block(Block.model_validate(qa(
        '交接跟进', [turn('question', unanswered)], mode='dialogue', include_top_evidence=False,
    )), shown)
    assert [line['role'] for line in qa_unanswered['turns']] == ['question']

    # Brief unexpanded case (turn-only without top-level evidence)
    brief = public_block(Block.model_validate(case_block(
        '另一例手机冒烟事件', turns=[turn('question', brief_case, '会上提及一例手机冒烟事件，表示本次不涉及，未展开讲述。')],
    )), shown)
    assert brief['evidence'] == [ref(brief_case)]
    assert 'text' not in brief and 'source_mode' not in brief

    # Case with BOTH prose text and turns normalizes to structured turns (dropping redundant text),
    # and accidental source_mode on case is ignored instead of forcing paragraph retreat.
    normalized_case = public_block(Block.model_validate(case_block(
        '综合案例', text='会上提及相关事件。', turns=[turn('question', brief_case)], evidence=[source_ref(brief_case)],
    )), shown)
    assert 'text' not in normalized_case and 'source_mode' not in normalized_case
    assert len(normalized_case['turns']) == 1 and normalized_case['evidence'] == [ref(brief_case)]

    ignored_mode_case = public_block(Block.model_validate(
        {'phase': 'main', 'kind': 'case', 'title': '忽略误填source_mode', 'text': brief_case['text'],
         'source_mode': 'dialogue', 'evidence': [source_ref(brief_case)]}
    ), shown)
    assert ignored_mode_case['kind'] == 'case' and 'source_mode' not in ignored_mode_case

    # Multi-round Q -> A -> Q -> A and Q -> A -> Q -> A -> Q (valid in OpenAPI!)
    qa_multi = public_block(Block.model_validate(qa(
        '岗位与应急多轮抽查',
        [
            turn('question', q_open, '请复习岗位职责。'),
            turn('answer', a_mid, '复述舱门分工与撤离区域。'),
            turn('question', a_mid2, '请补充应急携带物品。'),
            turn('answer', q_close, '说明撤离携带物品清单。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert [line['role'] for line in qa_multi['turns']] == ['question', 'answer', 'question', 'answer']
    assert [cite['seq'] for cite in qa_multi['evidence']] == [1, 2, 3, 4]

    qa_multi_close = public_block(Block.model_validate(qa(
        '岗位与应急多轮抽查收口',
        [
            turn('question', q_open, '请复习岗位职责。'),
            turn('answer', a_mid, '复述舱门分工与撤离区域。'),
            turn('question', a_mid2, '应急设备怎么用？'),
            turn('answer', q_close, '说明灭火瓶使用方法。'),
            turn('question', unanswered, '要求全航程落实分工与检查。'),
        ],
        mode='dialogue', include_top_evidence=False,
    )), shown)
    assert [line['role'] for line in qa_multi_close['turns']] == ['question', 'answer', 'question', 'answer', 'question']
    assert [cite['seq'] for cite in qa_multi_close['evidence']] == [1, 2, 3, 4, 5]

    # M10e: qa with both turns and redundant text normalizes symmetrically with case (drops text, keeps turns).
    qa_with_text = public_block(Block.model_validate(
        {**qa('归一化多余text', [turn('question', q_open), turn('answer', a_mid)]), 'text': '多余正文'}
    ), shown)
    assert qa_with_text['kind'] == 'qa' and 'text' not in qa_with_text and len(qa_with_text['turns']) == 2

    # Invalid structures rejected as MODEL_INVALID_OUTPUT
    invalid_blocks = [
        qa('无效归纳未答', [turn('question', unanswered)], mode='summarized'),
        qa('无效连续两问', [turn('question', q_open), turn('question', q_close)], mode='dialogue'),
        qa('无效末尾连续两问', [turn('question', q_open), turn('answer', a_mid), turn('question', q_close), turn('question', unanswered)], mode='dialogue'),
        qa('无效倒序回答', [turn('question', q_close), turn('answer', a_mid)], mode='dialogue'),
        qa('无效跨轮倒序', [turn('question', a_mid2), turn('answer', q_close), turn('question', a_mid), turn('answer', unanswered)], mode='dialogue'),
        {'phase': 'main', 'kind': 'paragraph', 'text': q_open['text'], 'title': '禁止标题', 'evidence': [source_ref(q_open)]},
        {'phase': 'main', 'kind': 'case', 'title': '空案例', 'text': '', 'turns': []},
    ]
    for bad in invalid_blocks:
        with pytest.raises(MinutesError) as exc:
            public_block(Block.model_validate(bad), shown)
        assert exc.value.code == 'MODEL_INVALID_OUTPUT'


def test_strict_address_validation_and_authoritative_quote_attachment():
    s = source('main', 1, '先复核设备状态。', audio_start_ms=100, audio_end_ms=900)
    shown = Presented([s], {('main', s['segment_id'], 1): s})
    draft = dict(phase='main', kind='paragraph', text='会上要求先复核设备状态。',
                 evidence=[{'phase': 'main', 'seq': 1, 'quote': '先复核设备状态。'}])
    rendered = public_block(Block.model_validate(draft), shown)
    assert rendered == {
        'kind': 'paragraph',
        'text': '会上要求先复核设备状态。',
        'evidence': [dict(ref(s), audio_start_ms=100, audio_end_ms=900)],
    }
    # Quote field is strictly required on SourceRef!
    with pytest.raises(ValidationError):
        Block.model_validate({**draft, 'evidence': [{'phase': 'main', 'seq': 1}]})
    # Non-presented seq with hallucinated quote rejected
    with pytest.raises(MinutesError) as err:
        public_block(Block.model_validate({**draft, 'evidence': [{'phase': 'main', 'seq': 2, 'quote': '不存在的原话'}]}), shown)
    assert err.value.code == 'INVALID_EVIDENCE'
    # Mismatched segment_id rejected
    with pytest.raises(MinutesError) as err:
        public_block(Block.model_validate({**draft, 'evidence': [{'phase': 'main', 'seq': 1, 'segment_id': 'wrong-id', 'quote': '先复核设备状态。'}]}), shown)
    assert err.value.code == 'INVALID_EVIDENCE'
    # Cross-phase citation with non-matching quote rejected
    with pytest.raises(MinutesError) as err:
        public_block(Block.model_validate({**draft, 'evidence': [{'phase': 'supplement', 'seq': 1, 'quote': '补录不存在的原话'}]}), shown)
    assert err.value.code == 'INVALID_EVIDENCE'


def test_qa_and_turn_only_case_derive_top_level_evidence_while_prose_requires_it():
    q = source('main', 1, '发现手机冒烟怎么组织处置？')
    a = source('main', 2, '立即启动三人灭火小组并按程序报告。', speaker='other-speaker')
    shown = Presented([q, a], {('main', q['segment_id'], 1): q, ('main', a['segment_id'], 2): a})

    qa_no_ev = {
        'phase': 'main', 'kind': 'qa', 'title': '锂电池处置组织', 'source_mode': 'dialogue',
        'turns': [turn('question', q), turn('answer', a)],
    }
    qa_null_ev = {**qa_no_ev, 'evidence': None}
    case_no_ev = {
        'phase': 'main', 'kind': 'case', 'title': '手机冒烟案例',
        'turns': [turn('question', q), turn('answer', a)],
    }
    case_null_ev = {**case_no_ev, 'evidence': None}
    parsed = DraftOutput.model_validate({'blocks': [qa_no_ev, qa_null_ev, case_no_ev, case_null_ev]})
    assert all(blk.evidence is None for blk in parsed.blocks)
    for blk in parsed.blocks:
        rendered = public_block(blk, shown)
        assert rendered['evidence'] == [ref(q), ref(a)]

    for bad in (
        {'phase': 'main', 'kind': 'paragraph', 'text': q['text']},
        {'phase': 'main', 'kind': 'paragraph', 'text': q['text'], 'evidence': None},
        {'phase': 'main', 'kind': 'case', 'title': '案例', 'text': q['text']},
        {'phase': 'main', 'kind': 'case', 'title': '案例', 'text': q['text'], 'evidence': None},
    ):
        with pytest.raises(MinutesError) as error:
            public_block(Block.model_validate(bad), shown)
        assert error.value.code == 'INVALID_EVIDENCE'


def test_single_topic_targeted_retry_on_invalid_address_and_missing_anchor():
    current = rule('duty', '分工确认')
    check = source('main', 1, '清单已经核对。')
    handover = source('supplement', 1, '确认装备已完成交接。')
    work = data([current], [check, handover], used=True,
                claims={('duty', '确认'): [handover]}, origins={'duty': 'supplement'})

    def respond_recovers(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1], supplement_seqs=[1])]}
        if payload['operation'] == 'minutes_draft_retry':
            assert payload['validation_errors']
            assert any('99' in msg or 'supplement' in msg for msg in payload['validation_errors'])
            return {'blocks': [
                paragraph(check, '主会已核对清单。'),
                paragraph(handover, '补录确认装备已完成交接。'),
            ]}
        forged = dict(paragraph(handover), evidence=[{'phase': 'supplement', 'seq': 99, 'quote': '完全不存在的伪造锚点'}])
        return {'blocks': [paragraph(check, '主会已核对清单。'), forged]}

    replay = Replay(respond_recovers)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'][0]['text'] == '主会已核对清单。'
    assert topic(result['supplement_sections'], 'duty')['blocks'][0]['evidence'] == [ref(handover)]
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == 1

    # M7: When retries STILL miss required supplement anchor, emit deterministic degraded paragraph fallback
    # (never crash the entire minutes document) and record degraded metadata in summary!
    def respond_always_bad(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1], supplement_seqs=[1])]}
        return {'blocks': [paragraph(check)]}  # missing required supplement anchor

    bad_replay = Replay(respond_always_bad)
    degraded_doc = generate(runtime=bad_replay, **work)
    assert schema_accepts(degraded_doc, SCHEMAS['MinutesDocument'])
    assert degraded_doc['summary'] == {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['duty']}
    assert topic(degraded_doc['supplement_sections'], 'duty')['blocks'][0]['evidence'] == [ref(handover)]
    assert len([key for key, _ in bad_replay.calls if '/draft/' in key]) == 1
    assert [key for key, _ in bad_replay.calls if '/draft-retry/' in key] == [
        'minutes/v12/draft-retry/0',
        'minutes/v12/draft-retry/0:2',
        'minutes/v12/draft-retry/0:3',
    ]


def test_stage1_route_validation_retries_once_then_fails_cleanly():
    s = source('main', 1, '请按既定安排复查。')
    work = data([rule('duty', '分工')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})

    def recover_route(key, payload):
        if payload['operation'] == 'minutes_route':
            if key.endswith('/retry'):
                assert payload['validation_errors']
                return {'routes': [route_item('duty', main_seqs=[1])]}
            return {'routes': [route_item('duty', main_seqs=[99])]}
        return {'blocks': [paragraph(s, '会上要求按既定安排复查。')]}

    replay = Replay(recover_route)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'][0]['evidence'] == [ref(s)]
    assert any(key.endswith('/retry') for key, _ in replay.calls)

    # Always-invalid rule_id fails with MODEL_INVALID_OUTPUT after 3 retries
    bad = Replay(lambda key, payload: {'routes': [route_item('unknown-rule', main_seqs=[1])]})
    with pytest.raises(MinutesError) as err:
        generate(runtime=bad, **work)
    assert err.value.code == 'MODEL_INVALID_OUTPUT' and err.value.retryable is True
    assert len(bad.calls) == 4


def test_inconsistent_final_coverage_fails_before_routing():
    s = source('main', 1, '已经完成交接。')
    work = data([rule('duty', '核对交接')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})
    work['final_coverage']['rules'][0]['covered_by'] = 'supplement'
    replay = Replay(lambda key, payload: pytest.fail('inconsistent coverage reached the model'))
    with pytest.raises(MinutesError) as failure:
        generate(runtime=replay, **work)
    assert failure.value.code == 'INVALID_COVERAGE'


def test_insufficient_route_budget_fails_without_partial_publication():
    parts = [source('main', i, '例') for i in range(1, 5)]
    work = data([rule('duty', '核对交接')], parts)
    replay = Replay(lambda key, payload: pytest.fail('impossible route budget reached the model'), window_parts=2)
    with pytest.raises(MinutesError) as failure:
        generate(runtime=replay, **work)
    assert failure.value.code == 'MODEL_CONTEXT_LIMIT' and not failure.value.retryable


def test_section_order_uses_snapshot_and_skips_empty_topics():
    rules = [
        rule('empty', '未提及', stage='第一阶段'),
        rule('next', '后续', stage='第二阶段'),
        rule('first', '首次', stage='第一阶段'),
    ]
    first = source('main', 1, '首次确认。')
    second = source('main', 2, '后续确认。')
    work = data(
        rules,
        [first, second],
        claims={('first', '确认'): [first], ('next', '确认'): [second]},
        origins={'first': 'main', 'next': 'main'},
    )
    drafted = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('first', main_seqs=[1]), route_item('next', main_seqs=[2])]}
        ident = payload['rule']['id'] if payload['rule'] else None
        drafted.append(ident)
        return {'blocks': [paragraph({'first': first, 'next': second}[ident])]}

    result = generate(runtime=Replay(respond), **work)
    assert drafted == ['next', 'first']  # snapshot order; 'empty' and None skipped!
    assert [(stage['sop_stage'], [item['rule_id'] for item in stage['topics']]) for stage in result['sections']] == [
        ('第一阶段', ['first']), ('第二阶段', ['next']),
    ]


def test_main_question_with_supplement_answer_enforces_phase_isolation():
    q = source('main', 1, '最终由谁整理核对清单？', speaker='replay-asker')
    a = source('supplement', 1, '我补充确认，由三号位整理。', speaker='replay-speaker')
    work = data([rule('duty', '分工')], [q, a], used=True,
                claims={('duty', '确认'): [a]}, origins={'duty': 'supplement'})

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1], supplement_seqs=[1])]}
        assert {(s['phase'], s['seq']) for s in payload['segments']} == {('main', 1), ('supplement', 1)}
        assert all('speaker_id' not in s for s in payload['segments'])
        return {'blocks': [
            qa('清单分工', [turn('question', q, '询问核对清单的负责号位。')], include_top_evidence=False),
            paragraph(a, '补录确认核对清单由三号位负责整理。'),
        ]}

    result = generate(runtime=Replay(respond), **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    main_blk, = topic(result['sections'], 'duty')['blocks']
    supp_blk, = topic(result['supplement_sections'], 'duty')['blocks']
    assert main_blk['turns'] == [rendered_turn('question', q, '询问核对清单的负责号位。')]
    assert main_blk['evidence'] == [ref(q)]
    assert supp_blk == rendered_paragraph(a, '补录确认核对清单由三号位负责整理。')


def test_graph_resume_reuses_completed_route_and_topic_drafts():
    rules = [rule(f'r{i}', f'合成主题{i}', stage=f'阶段{i}') for i in range(1, 5)]
    parts = [source('main', i, f'已确认事项{i}。') for i in range(1, 5)]
    work = data(
        rules, parts,
        claims={(f'r{i}', '确认'): [s] for i, s in enumerate(parts, 1)},
        origins={f'r{i}': 'main' for i in range(1, 5)},
    )
    interrupted = False

    def respond(key, payload):
        nonlocal interrupted
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item(f'r{i}', main_seqs=[i]) for i in range(1, 5)]}
        if key.endswith('/draft/2') and not interrupted:
            interrupted = True
            raise ConnectionError('synthetic interruption during parallel draft')
        idx = int(payload['rule']['id'][1:]) - 1
        return {'blocks': [paragraph(parts[idx])]}

    replay = Replay(respond)
    with pytest.raises(ConnectionError, match='synthetic interruption'):
        generate(runtime=replay, **work)
    result = generate(runtime=replay, **work)
    assert sum(len(s['topics']) for s in result['sections']) == 4
    # Stage 1 route ran only once across crash recovery!
    assert len([key for key, _ in replay.calls if '/route/' in key]) == 1


def test_empty_transcript_produces_empty_sections_with_zero_model_calls():
    work = data([rule('duty', '分工')], [])
    replay = Replay(lambda key, payload: pytest.fail('empty transcript should not call model'))
    result = generate(runtime=replay, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert result['sections'] == [] and result['supplement_sections'] == []
    assert replay.calls == []
