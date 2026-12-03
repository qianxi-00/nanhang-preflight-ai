from copy import deepcopy
from datetime import datetime, timedelta
import json

import pytest
from langgraph.checkpoint.memory import InMemorySaver


class Replay:
    """Model boundary with a real LangGraph graph and an isolated JSON work store."""

    def __init__(self, respond, *, window_parts=100):
        self.respond = respond
        self.window_parts = window_parts
        self.calls = []
        self.work = {}
        self.saver = InMemorySaver()

    def fits(self, prompt, payload, schema):
        return 'include_other' not in payload or len(payload['segments']) <= self.window_parts

    def call(self, key, prompt, payload, schema):
        assert self.fits(prompt, payload, schema)
        self.calls.append((key, deepcopy(payload)))
        return schema.model_validate(self.respond(key, payload))

    def memo(self, key, compute, *, cache_if=None):
        if key not in self.work:
            value = compute()
            if cache_if is not None and not cache_if(value):
                return value
            self.work[key] = json.loads(json.dumps(value))
        return deepcopy(self.work[key])

    def run_graph(self, name, builder, initial):
        config = {'configurable': {'thread_id': name}}
        graph = builder.compile(checkpointer=self.saver)
        return graph.invoke(None if graph.get_state(config).next else initial, config)


def rule(ident, title, mode='any', points=('确认',), stage='协作确认'):
    return {
        'id': ident, 'name': title, 'sopStage': stage, 'riskLevel': '中', 'coverageMode': mode,
        'recognitionPoints': [{'name': point, 'description': f'明确{point}。'} for point in points],
    }


def source(phase, seq, text, speaker='anonymous-replay-id', **audio):
    return dict(phase=phase, segment_id=f'{phase}-{seq}', seq=seq, text=text, speaker_id=speaker, **audio)


def source_ref(segment):
    return {'phase': segment['phase'], 'segment_id': segment['segment_id'], 'seq': segment['seq']}


def ref(segment, quote=None):
    return {**source_ref(segment), 'quote': quote if quote is not None else segment['text']}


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
            points.append(dict(point_name=point['name'], point_description=point['description'],
                               status='covered' if sources else 'uncovered',
                               evidence_segment_ids=[seg['segment_id'] for seg in sources]))
            if not sources:
                missing.append(point['name'])
            for seg in sources:
                cite = {**ref(seg), **{key: val for key, val in seg.items() if key.startswith('audio_')}}
                if cite not in evidence:
                    evidence.append(cite)
        origin = origins.get(ident)
        items.append(dict(rule_id=ident, rule_name=current['name'], sop_stage=current['sopStage'],
                          risk_level=current['riskLevel'], coverage_mode=current['coverageMode'],
                          status='covered' if origin else 'uncovered', covered_by=origin,
                          explanation='合成回放结论。', point_results=points, missing_points=missing,
                          evidence=evidence))
    return dict(phase_scope=scope, phase_final=True, through_seq=through,
                covered_rule_count=len(origins), total_rule_count=len(rules),
                coverage_rate=len(origins) / len(rules), rules=items,
                omitted_rule_ids=[item['rule_id'] for item in items if item['status'] == 'uncovered'])


def topic(sections, ident):
    return next(item for stage in sections for item in stage['topics'] if item['rule_id'] == ident)


def candidate(ident, kind, segment):
    return dict(rule_id=ident, kind=kind, evidence=[ref(segment)])


def paragraph(segment, text=None):
    return dict(phase=segment['phase'], kind='paragraph', text=text or segment['text'], evidence=[source_ref(segment)])


def turn(role, segment, text=None):
    return dict(role=role, text=text or segment['text'], evidence=[source_ref(segment)])


def qa(title, turns, *, mode='dialogue'):
    return dict(phase=turns[0]['evidence'][0]['phase'], kind='qa', title=title,
                source_mode=mode, turns=turns, evidence=[cite for line in turns for cite in line['evidence']])


def data(rules, segments, *, used=False, claims=None, origins=None):
    main_seq = max((seg['seq'] for seg in segments if seg['phase'] == 'main'), default=0)
    last_phase = 'supplement' if used else 'main'
    last_seq = max((seg['seq'] for seg in segments if seg['phase'] == last_phase), default=0)
    return dict(rules=rules, segments=segments,
                meeting_info=dict(flight_no='REPLAY01', flight_date='2026-11-24', supplement_used=used,
                                  crew_leader_employee_no='replay-private-meta'),
                main_baseline=coverage(rules, main_seq, scope='main', claims={}, origins={}),
                final_coverage=coverage(rules, last_seq, scope='final', claims=claims or {}, origins=origins or {}))


def test_reconciles_main_correction_real_supplement_and_final_omission():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    rules = [rule('duty', '分工确认'), rule('equipment', '交接检查', 'all', ('清单', '交接')),
             rule('record', '档案确认', stage='安全协作'), rule('extra', '文本确认')]
    duty = source('main', 1, '二号位负责资料核对。', audio_start_ms=0, audio_end_ms=1800)
    check = source('main', 2, '已经核对交接清单。')
    other = source('main', 3, '散会后请关灯。')
    handover = source('supplement', 1, '现在确认已经完成装备交接。')
    repeat = source('supplement', 2, '再说一次，二号位负责资料核对。')
    irrelevant = source('supplement', 3, '还没有看到档案归档结果。')
    work = data(rules, [duty, check, other, handover, repeat, irrelevant], used=True,
                claims={('duty', '确认'): [duty], ('equipment', '清单'): [check],
                        ('equipment', '交接'): [handover]},
                origins={'duty': 'main', 'equipment': 'supplement'})
    candidates = [('duty', duty), ('equipment', check), (None, other), ('equipment', handover),
                  ('duty', repeat), ('record', irrelevant)]
    drafted = {'duty': [paragraph(duty)], 'equipment': [paragraph(check), paragraph(handover)],
               None: [paragraph(other)]}

    def respond(key, payload):
        assert 'replay-private-meta' not in json.dumps(payload)
        if '/scan/' in key:
            return {'candidates': [candidate(ident, 'statement', s) for ident, s in candidates]}
        ident = payload['rule']['id'] if payload['rule'] else None
        return {'blocks': drafted.get(ident, [])}

    replay = Replay(respond)
    original = deepcopy(work)
    result = generate(runtime=replay, **work)

    assert work == original
    assert set(result) == {'title', 'generated_at', 'meeting_info', 'sections', 'supplement_sections'}
    assert result['title'] == 'REPLAY01 航前协作会议纪要'
    assert datetime.fromisoformat(result['generated_at']).utcoffset() == timedelta(0)
    assert result['meeting_info'] == work['meeting_info']
    assert [group['sop_stage'] for group in result['sections']] == ['协作确认', '其他会议事项']
    assert [item['rule_id'] for item in result['sections'][0]['topics']] == ['duty', 'equipment']
    assert topic(result['sections'], 'duty')['blocks'] == [{
        'kind': 'paragraph', 'text': duty['text'],
        'evidence': [dict(ref(duty), audio_start_ms=0, audio_end_ms=1800)],
    }]
    assert topic(result['sections'], None)['blocks'][0]['evidence'] == [ref(other)]
    assert [item['rule_id'] for group in result['supplement_sections'] for item in group['topics']] == ['equipment']
    assert topic(result['supplement_sections'], 'equipment')['blocks'][0]['evidence'] == [ref(handover)]
    assert 'speaker_id' not in json.dumps(result) and 'anonymous-replay-id' not in json.dumps(result)
    assert work['final_coverage']['omitted_rule_ids'] == ['record', 'extra']
    assert '二号位负责资料核对。' not in repr(list(replay.saver.list(None)))


def test_cross_window_draft_rereads_distant_turns_and_retains_unanswered_question_and_cases():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    current = rule('duty', '分工确认')
    parts = [source('main', i, f'合成占位{i}。') for i in range(1, 12)]
    question = parts[0] = source('main', 1, '谁核对清单？', 'asker')
    standalone = parts[2] = source('main', 3, '何时汇报？', 'asker')
    answer = parts[5] = source('main', 6, '我看到一号位核对。', 'first-voice')
    correction = parts[8] = source('main', 9, '更正，应该由二号位核对。', 'second-voice')
    case = parts[9] = source('main', 10, '上次标签混用，发现后两套分开。')
    mention = parts[10] = source('main', 11, '另有旧箱案例，今天不展开。')
    found = {1: 'question', 3: 'question', 6: 'answer', 9: 'correction', 10: 'case', 11: 'case'}
    work = data([current], parts, claims={('duty', '确认'): [correction]}, origins={'duty': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', found[s['seq']], s) for s in payload['segments']
                                   if s['seq'] in found]}
        assert {s['seq'] for s in payload['segments']} >= {1, 2, 3, 5, 6, 8, 9, 10, 11}
        assert [c['evidence'][0]['seq'] for c in payload['candidates']] == [1, 3, 6, 9, 10, 11]
        return {'blocks': [
            dict(phase='main', kind='case', title='旧箱案例', turns=[turn('answer', mention)],
                 evidence=[source_ref(mention)]),
            qa('谁负责核对', [turn('question', question), turn('answer', correction), turn('answer', answer)]),
            qa('安排', [turn('question', correction, '本次如何分工？'), turn('answer', correction)],
               mode='summarized'),
            qa('汇报时间', [turn('question', standalone)]),
            dict(phase='main', kind='case', title='标签混用', text=case['text'], evidence=[source_ref(case)]),
        ]}

    replay = Replay(respond, window_parts=4)
    result = generate(runtime=replay, **work)
    windows = sorted(([s['seq'] for s in value['segments']] for key, value in replay.calls if '/scan/' in key),
                     key=lambda window: window[0])
    unique = [window for index, window in enumerate(windows) if index == 0 or window != windows[index - 1]]
    assert len(unique) > 1 and set().union(*map(set, unique)) == set(range(1, 12))
    assert all(left[-2:] == right[:2] for left, right in zip(unique, unique[1:]))
    blocks = topic(result['sections'], 'duty')['blocks']
    assert [block['title'] for block in blocks] == ['谁负责核对', '汇报时间', '安排', '标签混用', '旧箱案例']
    assert [line['evidence'][0]['seq'] for line in blocks[0]['turns']] == [1, 6, 9]
    assert [line['role'] for line in blocks[1]['turns']] == ['question']
    assert blocks[2]['source_mode'] == 'summarized'
    assert result['supplement_sections'] == []


def test_repair_replaces_invalid_evidence_and_keeps_the_valid_fact():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    current = rule('duty', '分工确认')
    check = source('main', 1, '清单已经核对。')
    handover = source('supplement', 1, '确认装备已完成交接。')
    work = data([current], [check, handover], used=True,
                claims={('duty', '确认'): [handover]}, origins={'duty': 'supplement'})
    forged = dict(paragraph(handover), evidence=[{**source_ref(handover), 'seq': 99}])
    optional = dict(phase='main', kind='case', title='虚构案例', text='伪造句子不能进入暂存。',
                    evidence=[{**source_ref(check), 'seq': 99}])

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'statement', check), candidate('duty', 'statement', handover)]}
        if '/repair/' in key:
            assert any(s['text'] == handover['text'] for s in payload['segments'])
            return {'blocks': [paragraph(handover)]}
        return {'blocks': [paragraph(check), optional, forged]}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'] == [rendered_paragraph(check)]
    assert topic(result['supplement_sections'], 'duty')['blocks'][0]['evidence'] == [ref(handover)]
    assert '伪造句子不能进入暂存。' not in repr(replay.work)
    assert len([key for key, _ in replay.calls if '/repair/' in key]) == 1


def test_critical_missing_content_fails_after_two_three_location_repairs():
    from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate

    rules = [rule(f'r{i}', f'合成主题{i}') for i in range(1, 8)]
    parts = [source('supplement', i, f'原文佐证{i}。') for i in range(1, 8)]
    work = data(rules, parts, used=True,
                claims={(f'r{i}', '确认'): [s] for i, s in enumerate(parts, 1)},
                origins={f'r{i}': 'supplement' for i in range(1, 8)})
    repairs = []

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': []}
        if '/repair/' in key:
            repairs.append((key, payload['locations']))
        return {'blocks': []}

    replay = Replay(respond)
    with pytest.raises(MinutesError) as failure:
        generate(runtime=replay, **work)
    assert failure.value.code == 'INVALID_EVIDENCE'
    for round_no in ('1', '2'):
        positions = [location for key, addresses in repairs if f'/repair/{round_no}/' in key for location in addresses]
        assert len(positions) == 3
    assert len(repairs) == 6


def test_verified_quotes_are_preserved_when_structured_minutes_cannot_be_repaired():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    current = rule('duty', '分工确认')
    question = source('main', 1, '请问应急设备是否已经核查？')
    answer = source('main', 2, '已经核查。', speaker='another-replay-id')
    added = source('supplement', 1, '补充确认装备已交接。')
    unrelated = source('supplement', 2, '这是无关的闲聊。')
    parts = [question, answer, added, unrelated]
    work = data([current], parts, used=True, claims={('duty', '确认'): parts[:3]},
                origins={'duty': 'supplement'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', kind, seg) for kind, seg in zip(
                ('question', 'answer', 'statement', 'statement'), parts)]}
        return {'blocks': [{'kind': 'invalid'}]}

    result = generate(runtime=Replay(respond), **work)
    main = topic(result['sections'], 'duty')['blocks']
    supplement = topic(result['supplement_sections'], 'duty')['blocks']
    assert [(row['text'], row['evidence']) for row in main] == [
        ('提问原文：' + question['text'], [ref(question)]),
        ('原文摘录：' + answer['text'], [ref(answer)]),
    ]
    assert supplement == [rendered_paragraph(added, '原文摘录：' + added['text'])]
    assert all(set(row) == {'kind', 'text', 'evidence'} for row in main)


def test_extraction_preserves_verified_main_anchor_omitted_by_minutes_scan():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    current = rule('duty', '交接确认')
    confirmed = source('main', 1, '确认装备已交接。')
    work = data([current], [confirmed], claims={('duty', '确认'): [confirmed]}, origins={'duty': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': []}
        return {'blocks': [{'kind': 'invalid'}]}

    result = generate(runtime=Replay(respond), **work)
    assert topic(result['sections'], 'duty')['blocks'] == [
        rendered_paragraph(confirmed, '原文摘录：' + confirmed['text'])]


def test_extraction_discards_rejected_draft_when_all_anchors_are_already_represented():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    current = rule('duty', '分工确认')
    confirmation = source('supplement', 1, '确认装备已交接。')
    optional = source('supplement', 2, '随口提到其他安排。')
    work = data([current], [confirmation, optional], used=True,
                claims={('duty', '确认'): [confirmation]}, origins={'duty': 'supplement'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'statement', seg) for seg in (confirmation, optional)]}
        if '/repair/' in key:
            return {'blocks': []}
        invalid = dict(paragraph(optional), evidence=[{**source_ref(optional), 'seq': 99}])
        return {'blocks': [paragraph(confirmation), invalid]}

    result = generate(runtime=Replay(respond), **work)
    assert topic(result['supplement_sections'], 'duty')['blocks'] == [rendered_paragraph(confirmation)]


def test_inconsistent_final_coverage_fails_before_scanning():
    from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate

    s = source('main', 1, '已经完成交接。')
    work = data([rule('duty', '核对交接')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})
    work['final_coverage']['rules'][0]['covered_by'] = 'supplement'
    replay = Replay(lambda key, payload: pytest.fail('inconsistent coverage reached the model'))
    with pytest.raises(MinutesError) as failure:
        generate(runtime=replay, **work)
    assert failure.value.code == 'INVALID_COVERAGE'


def test_insufficient_scan_budget_fails_without_partial_publication():
    from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate

    parts = [source('main', i, '例') for i in range(1, 5)]
    work = data([rule('duty', '核对交接')], parts)
    replay = Replay(lambda key, payload: pytest.fail('impossible scan budget reached the model'), window_parts=2)
    with pytest.raises(MinutesError) as failure:
        generate(runtime=replay, **work)
    assert failure.value.code == 'MODEL_CONTEXT_LIMIT' and not failure.value.retryable


def test_section_order_uses_the_snapshot_even_when_first_topic_has_no_blocks():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    rules = [rule('empty', '未提及', stage='第一阶段'), rule('next', '后续', stage='第二阶段'),
             rule('first', '首次', stage='第一阶段')]
    first = source('main', 1, '首次确认。')
    second = source('main', 2, '后续确认。')
    work = data(rules, [first, second])

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('first', 'statement', first), candidate('next', 'statement', second)]}
        return {'blocks': [paragraph({'first': first, 'next': second}[payload['rule']['id']])]}

    result = generate(runtime=Replay(respond), **work)
    assert [(stage['sop_stage'], [item['rule_id'] for item in stage['topics']]) for stage in result['sections']] == [
        ('第一阶段', ['first']), ('第二阶段', ['next'])]


def test_repair_rereads_one_distant_missing_answer_and_preserves_other_turns():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    parts = [source('main', i, f'合成占位{i}。') for i in range(1, 12)]
    q = parts[0] = source('main', 1, '谁整理资料？')
    a1 = parts[3] = source('main', 4, '我来整理。')
    a2 = parts[10] = source('main', 11, '我也参与整理。')
    work = data([rule('duty', '分工')], parts)

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'question', q), candidate('duty', 'answer', a1),
                                   candidate('duty', 'answer', a2)]}
        if '/repair/' in key:
            assert [loc['seq'] for loc in payload['locations']] == [11]
            assert {s['seq'] for s in payload['segments']} == {10, 11}
            return {'blocks': [qa('资料分工', [turn('question', q), turn('answer', a2)])]}
        return {'blocks': [qa('资料分工', [turn('question', q), turn('answer', a1)])]}

    result = generate(runtime=Replay(respond), **work)
    assert [[turn['evidence'][0]['seq'] for turn in block['turns']]
            for block in topic(result['sections'], 'duty')['blocks']] == [[1, 4, 11]]


def test_scan_cannot_inject_a_fabricated_quote_into_published_minutes():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    segment = source('main', 1, '本次请按既定安排复查。')
    work = data([rule('duty', '分工')], [segment])

    def respond(key, payload):
        if '/scan/' in key:
            wrong = dict(candidate('duty', 'statement', segment), evidence=[ref(segment, '会议从未说过的话')])
            return {'candidates': [wrong]}
        if '/repair/' in key:
            return {'blocks': [paragraph(segment)]}
        return {'blocks': []}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'] == [rendered_paragraph(segment)]
    assert '会议从未说过的话' not in repr(replay.work)
    assert any('/repair/' in key for key, _ in replay.calls)


def test_a_main_question_can_have_a_supplement_answer_without_cross_phase_public_evidence():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    q = source('main', 1, '最终由谁整理核对清单？', speaker='replay-asker')
    a = source('supplement', 1, '我补充确认，由三号位整理。', speaker='replay-speaker')
    work = data([rule('duty', '分工')], [q, a], used=True,
                claims={('duty', '确认'): [a]}, origins={'duty': 'supplement'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'question', q), candidate('duty', 'answer', a)]}
        assert {(s['phase'], s['seq']) for s in payload['segments']} == {('main', 1), ('supplement', 1)}
        assert all('speaker_id' not in s for s in payload['segments'])
        return {'blocks': [qa('清单分工', [turn('question', q)]), paragraph(a)]}

    result = generate(runtime=Replay(respond), **work)
    main, = topic(result['sections'], 'duty')['blocks']
    supplement, = topic(result['supplement_sections'], 'duty')['blocks']
    assert main['turns'] == [rendered_turn('question', q)] and main['evidence'] == [ref(q)]
    assert supplement == rendered_paragraph(a)


def test_graph_resume_reuses_completed_repairs_and_counts_previous_locations():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    rules = [rule(f'r{i}', f'合成主题{i}') for i in range(1, 5)]
    parts = [source('main', i, f'已确认事项{i}。') for i in range(1, 5)]
    work = data(rules, parts, claims={(f'r{i}', '确认'): [s] for i, s in enumerate(parts, 1)},
                origins={f'r{i}': 'main' for i in range(1, 5)})
    interrupted = False

    def respond(key, payload):
        nonlocal interrupted
        if '/scan/' in key:
            return {'candidates': []}
        if '/draft/' in key:
            return {'blocks': []}
        if key.endswith('/repair/1/1') and not interrupted:
            interrupted = True
            raise ConnectionError('synthetic interruption between repairs')
        idx = int(payload['rule']['id'][1:]) - 1
        return {'blocks': [paragraph(parts[idx])]}

    replay = Replay(respond)
    with pytest.raises(ConnectionError, match='synthetic interruption'):
        generate(runtime=replay, **work)
    result = generate(runtime=replay, **work)
    assert len(result['sections'][0]['topics']) == 4
    assert [key for key, _ in replay.calls if '/repair/' in key] == [
        'minutes/v08/repair/1/0', 'minutes/v08/repair/1/1', 'minutes/v08/repair/1/1',
        'minutes/v08/repair/1/2', 'minutes/v08/repair/2/3',
    ]
    checkpoints = repr(list(replay.saver.list(None)))
    assert all(seg['text'] not in checkpoints for seg in parts)


def test_unsupported_dialogue_question_is_repaired_as_a_paragraph():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    s = source('main', 1, '材料已经整理。')
    work = data([rule('duty', '分工')], [s])

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'statement', s)]}
        if '/repair/' in key:
            return {'blocks': [paragraph(s)]}
        return {'blocks': [qa('材料', [turn('question', s, '有人询问材料了吗？')])]}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'] == [rendered_paragraph(s)]
    assert '有人询问材料了吗？' not in repr(replay.work)


def test_unanswered_question_does_not_satisfy_a_required_fact_via_block_evidence():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    q = source('main', 1, '谁负责复核？')
    f = source('main', 2, '确定下午两点检查电量。')
    work = data([rule('duty', '分工')], [q, f], claims={('duty', '确认'): [f]}, origins={'duty': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('duty', 'question', q), candidate('duty', 'statement', f)]}
        if '/repair/' in key:
            assert [loc['seq'] for loc in payload['locations']] == [2]
            return {'blocks': [paragraph(f)]}
        return {'blocks': [dict(qa('复核分工', [turn('question', q)]), evidence=[source_ref(q), source_ref(f)])]}

    result = generate(runtime=Replay(respond), **work)
    question, fact = topic(result['sections'], 'duty')['blocks']
    assert question['turns'] == [rendered_turn('question', q)]
    assert fact == rendered_paragraph(f)


@pytest.mark.parametrize('anchor_is_question', [True, False])
def test_only_the_verified_question_span_can_supply_a_minutes_anchor(anchor_is_question):
    from preflight_ai.modules.meeting_minutes._v07_content import MinutesError
    from preflight_ai.modules.meeting_minutes.v07 import generate

    question = '大家的健康状态能否执行任务？'
    separate_fact = '下午两点复核设备。'
    segment = source('main', 1, question + separate_fact)
    current = rule('health', '健康询问')
    work = data([current], [segment], claims={('health', '确认'): [segment]}, origins={'health': 'main'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(segment, question if anchor_is_question else separate_fact)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [dict(candidate('health', 'question', segment), evidence=[ref(segment, question)])]}
        return {'blocks': [qa('健康询问', [turn('question', segment, question)])]}

    replay = Replay(respond)
    if anchor_is_question:
        result = generate(runtime=replay, **work)
        blocks = topic(result['sections'], 'health')['blocks']
        assert len(blocks) == 1 and blocks[0]['source_mode'] == 'dialogue'
        assert [line['role'] for line in blocks[0]['turns']] == ['question']
        assert all('/repair/' not in key for key, _ in replay.calls)
    else:
        with pytest.raises(MinutesError) as error:
            generate(runtime=replay, **work)
        assert error.value.code == 'INVALID_EVIDENCE'


def test_malformed_draft_structure_is_repaired_without_memoizing_model_output():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    s = source('main', 1, '按原定次序检查。')
    work = data([rule('duty', '分工')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': []}
        if '/repair/' in key:
            return {'blocks': [paragraph(s)]}
        return {'blocks': '非法原始响应'}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert topic(result['sections'], 'duty')['blocks'][0]['evidence'] == [ref(s)]
    assert '非法原始响应' not in repr(replay.work)


def test_minutes_model_returns_source_addresses_not_quotes_and_runtime_attaches_exact_text():
    from pydantic import ValidationError
    from preflight_ai.modules.meeting_minutes._v07_content import Block, Presented, public_block

    s = source('main', 1, '先复核设备状态。')
    shown = Presented([s], {('main', s['segment_id'], 1): s})
    draft = dict(phase='main', kind='paragraph', text=s['text'], evidence=[source_ref(s)])
    assert public_block(Block.model_validate(draft), shown) == rendered_paragraph(s)
    with pytest.raises(ValidationError):
        Block.model_validate({**draft, 'evidence': [ref(s)]})
    with pytest.raises(ValueError) as error:
        public_block(Block.model_validate({**draft, 'evidence': [{**source_ref(s), 'seq': 2}]}), shown)
    assert error.value.code == 'INVALID_EVIDENCE'
    with pytest.raises(ValueError) as error:
        public_block(Block.model_validate({**draft, 'turns': [turn('question', s)]}), shown)
    assert error.value.code == 'MODEL_INVALID_OUTPUT'


def test_minutes_scan_splits_rule_batches_to_bound_each_request():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    rules = [rule(f'r{index}', f'规则{index}') for index in range(8)]
    segment = source('main', 1, '全部确认。')
    work = data(rules, [segment])
    seen = []

    def respond(key, payload):
        if '/scan/' in key:
            seen.append([current['id'] for current in payload['rules']])
            return {'candidates': [candidate(current['id'], 'statement', segment) for current in payload['rules']]}
        return {'blocks': []}

    generate(runtime=Replay(respond), **work)

    assert len(seen) >= 2
    assert all(len(identifiers) <= 5 for identifiers in seen)
    assert sorted(identifier for identifiers in seen for identifier in identifiers) == [
        f'r{index}' for index in range(8)
    ]


def test_minutes_draft_skips_rules_with_no_candidates_or_evidence():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    rules = [rule('r1', '有内容'), rule('r2', '无内容')]
    segment = source('main', 1, '已核对设备。')
    work = data(rules, [segment])
    drafted = []

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('r1', 'statement', segment)]}
        drafted.append(payload['rule']['id'] if payload['rule'] else None)
        return {'blocks': [paragraph(segment)] if payload['rule'] and payload['rule']['id'] == 'r1' else []}

    result = generate(runtime=Replay(respond), **work)
    assert drafted == ['r1']
    assert [t['rule_id'] for s in result['sections'] for t in s['topics']] == ['r1']


def test_extraction_clears_stale_scan_issue_once_verified_candidate_covers_location():
    from preflight_ai.modules.meeting_minutes.v07 import generate

    segment = source('main', 1, '已确认旅客手机充电及时拔除并提示安全要求。')
    work = data([rule('battery', '锂电池风险')], [segment])
    valid_cand = candidate('battery', 'statement', segment)
    bad_cand = {**valid_cand, 'evidence': [ref(segment, '不存在的篡改引文')]}

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [valid_cand, bad_cand]}
        return {'blocks': [{'kind': 'invalid'}]}

    replay = Replay(respond)
    result = generate(runtime=replay, align_final_evidence=True, **work)
    assert topic(result['sections'], 'battery')['blocks'] == [
        rendered_paragraph(segment, '原文摘录：' + segment['text'])
    ]
    assert '不存在的篡改引文' not in repr(result)


def test_qa_block_without_top_level_evidence_derives_from_turns_while_paragraph_still_requires_it():
    from preflight_ai.modules.meeting_minutes._v07_content import Block, DraftOutput, Presented, public_block

    q = source('main', 1, '发现手机冒烟怎么组织处置？')
    a = source('main', 2, '立即启动三人灭火小组并按程序报告。', speaker='other-speaker')
    shown = Presented([q, a], {('main', q['segment_id'], 1): q, ('main', a['segment_id'], 2): a})
    qa_without_evidence = {
        'phase': 'main', 'kind': 'qa', 'title': '锂电池处置组织', 'source_mode': 'dialogue',
        'turns': [turn('question', q), turn('answer', a)],
    }
    parsed = DraftOutput.model_validate({'blocks': [qa_without_evidence]})
    assert parsed.blocks[0].evidence == []
    rendered = public_block(parsed.blocks[0], shown)
    assert rendered['evidence'] == [ref(q), ref(a)]
    assert [line['evidence'] for line in rendered['turns']] == [[ref(q)], [ref(a)]]

    for bad in (
        {'phase': 'main', 'kind': 'paragraph', 'text': q['text']},
        {'phase': 'main', 'kind': 'case', 'title': '案例', 'text': q['text']},
    ):
        with pytest.raises(ValueError) as error:
            public_block(Block.model_validate(bad), shown)
        assert error.value.code == 'INVALID_EVIDENCE'

