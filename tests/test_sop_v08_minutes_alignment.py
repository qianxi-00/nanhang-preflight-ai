import pytest

from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from test_sop_v07_minutes import Replay, candidate, coverage, data, paragraph, ref, rule, source, source_ref, topic, turn


def test_corrected_source_does_not_move_supplement_fact_into_main_minutes():
    rules = [rule('service', '服务投诉交接')]
    main = source('main', 1, '客舱内今次检查的是备用电池。')
    actual = source('supplement', 1, '本班餐食投诉由二号位跟进。')
    work = data(rules, [main, actual], used=True,
                claims={('service', '确认'): [actual]}, origins={'service': 'supplement'})
    work['main_baseline'] = coverage(rules, 1, scope='main', claims={('service', '确认'): [main]},
                                     origins={'service': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('service', 'statement', main), candidate('service', 'statement', actual)]}
        return {'blocks': [paragraph(main, actual['text']), paragraph(actual)]}

    replay = Replay(respond)
    historical = generate(runtime=replay, **work)
    assert topic(historical['sections'], 'service')['blocks'][0]['text'] == actual['text']
    document = generate(runtime=replay, align_final_evidence=True, **work)
    assert document['supplement_sections'] == []  # the rule was outside the original omissions
    block, = topic(document['sections'], 'service')['blocks']
    assert actual['text'] not in block['text'] and main['text'] in block['text']
    assert block['evidence'] == [ref(main)]
    new_calls = [payload for _, payload in replay.calls if 'final_review' in payload]
    assert new_calls and all(p['final_review']['covered_by'] == 'supplement' for p in new_calls)


def test_uncovered_rule_can_still_present_what_was_actually_discussed():
    main = source('main', 1, '到站后请联系地服。')
    work = data([rule('people', '特殊旅客交接')], [main])

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('people', 'statement', main)]}
        return {'blocks': [paragraph(main, '机组要求到站后联系地服。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    block, = topic(document['sections'], 'people')['blocks']
    assert block['text'] == '机组要求到站后联系地服。' and block['evidence'] == [ref(main)]


def test_special_passenger_handoff_keeps_actual_instruction_without_inventing_a_named_risk():
    main = source('main', 1, '本班有轮椅旅客，到站由二号位与地服交接。')
    work = data([rule('people', '人的因素')], [main],
                claims={('people', '确认'): [main]}, origins={'people': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': []}
        if '/repair/' in key:
            return {'blocks': [paragraph(main)]}
        return {'blocks': [paragraph(main, '机组识别了轮椅旅客坠落风险并已完成交接。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    block, = topic(document['sections'], 'people')['blocks']
    assert block['text'] == main['text'] and block['evidence'] == [ref(main)]


@pytest.mark.parametrize('phase', ['main', 'supplement'])
def test_citing_the_other_sentence_in_same_segment_does_not_render_the_final_fact(phase):
    unrelated = '机载箱体已经归位。'
    actual = '本班餐食投诉由二号位跟进。'
    s = source(phase, 1, unrelated + actual)
    work = data([rule('service', '服务投诉交接')], [s], used=phase == 'supplement',
                claims={('service', '确认'): [s]}, origins={'service': phase})
    work['final_coverage']['rules'][0]['evidence'] = [ref(s, actual)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': []}
        if '/repair/' in key:
            return {'blocks': [paragraph(s, actual)]}
        return {'blocks': [paragraph(s, unrelated)]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    section = document['sections' if phase == 'main' else 'supplement_sections']
    block, = topic(section, 'service')['blocks']
    assert block['text'] == actual and block['evidence'] == [ref(s, actual)]


def test_case_question_does_not_stand_in_for_the_final_fact():
    story = source('main', 1, '上次有旅客提出餐食投诉。')
    action = source('main', 2, '本班餐食投诉由二号位跟进。')
    work = data([rule('service', '服务投诉交接')], [story, action],
                claims={('service', '确认'): [action]}, origins={'service': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('service', 'case', story)]}
        if '/repair/' in key:
            return {'blocks': [paragraph(action)]}
        return {'blocks': [dict(phase='main', kind='case', title='以往投诉', text=story['text'],
                                evidence=[source_ref(story)], turns=[turn('question', action)])]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    blocks = topic(document['sections'], 'service')['blocks']
    assert any(b.get('text') == action['text'] and b['evidence'] == [ref(action)] for b in blocks)


@pytest.mark.parametrize('model_renders_full_segment', [True, False])
def test_green_excerpt_selects_only_the_final_quote_on_draft_and_fallback(model_renders_full_segment):
    actual = '餐食投诉由二号位跟进。'
    s = source('supplement', 1, '箱体归位。' + actual)
    work = data([rule('service', '服务投诉交接')], [s], used=True,
                claims={('service', '确认'): [s]}, origins={'service': 'supplement'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(s, actual)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('service', 'statement', s)]}
        return {'blocks': [paragraph(s)] if model_renders_full_segment else []}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    block, = topic(document['supplement_sections'], 'service')['blocks']
    assert actual in block['text'] and '箱体' not in block['text']
    assert block['evidence'] == [ref(s, actual)]


@pytest.mark.parametrize('relationship', ['disjoint', 'overlap', 'ambiguous'])
def test_independent_anchor_and_scanned_question_can_share_a_main_segment(relationship):
    question = '谁来跟进投诉？'
    fact = '由二号位跟进。'
    text = question + fact
    if relationship == 'overlap':
        fact = question[-3:] + fact
    elif relationship == 'ambiguous':
        text += fact
    main = source('main', 1, text)
    work = data([rule('service', '服务投诉交接')], [main],
                claims={('service', '确认'): [main]}, origins={'service': 'main'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(main, fact)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [{**candidate('service', 'question', main), 'evidence': [ref(main, question)]}]}
        return {'blocks': []}

    replay = Replay(respond)
    if relationship == 'disjoint':
        document = generate(runtime=replay, align_final_evidence=True, **work)
        blocks = topic(document['sections'], 'service')['blocks']
        assert [(block['text'], block['evidence']) for block in blocks] == [
            ('提问原文：' + question, [ref(main, question)]), ('原文摘录：' + fact, [ref(main, fact)])]
    else:
        with pytest.raises(MinutesError, match='after bounded repair') as exc:
            generate(runtime=replay, align_final_evidence=True, **work)
        assert exc.value.code == 'INVALID_EVIDENCE'
    assert [key.split('/')[-2] for key, _ in replay.calls if '/repair/' in key] == ['1', '2']
    if relationship == 'disjoint':
        with pytest.raises(MinutesError, match='after bounded repair'):
            generate(runtime=Replay(respond), **work)


def test_independent_anchor_keeps_a_complete_question_in_literal_context_without_inventing_an_answer():
    question = '谁来跟进投诉？'
    instruction = '到站后安排交接。'
    excerpt = question + instruction
    main = source('main', 1, '其他事项先暂停。' + excerpt)
    work = data([rule('service', '服务投诉交接')], [main],
                claims={('service', '确认'): [main]}, origins={'service': 'main'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(main, excerpt)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [{**candidate('service', 'question', main), 'evidence': [ref(main, question)]}]}
        return {'blocks': []}

    runtime = Replay(respond)
    document = generate(runtime=runtime, align_final_evidence=True, **work)
    blocks = topic(document['sections'], 'service')['blocks']
    assert [(block['text'], block['evidence']) for block in blocks] == [
        ('提问原文：' + question, [ref(main, question)]), ('原文摘录：' + excerpt, [ref(main, excerpt)])]
    assert [key.split('/')[-2] for key, _ in runtime.calls if '/repair/' in key] == ['1', '2']


def test_independent_supplement_anchor_is_retained_if_minutes_scan_and_repairs_miss_it():
    fact = '由二号位跟进投诉。'
    supplement = source('supplement', 1, '箱体归位。' + fact)
    work = data([rule('service', '服务投诉交接')], [supplement], used=True,
                claims={('service', '确认'): [supplement]}, origins={'service': 'supplement'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(supplement, fact)]

    def respond(key, payload):
        return {'candidates': []} if '/scan/' in key else {'blocks': []}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert document['sections'] == []
    block, = topic(document['supplement_sections'], 'service')['blocks']
    assert block['text'] == '原文摘录：' + fact and block['evidence'] == [ref(supplement, fact)]
    with pytest.raises(MinutesError, match='after bounded repair'):
        generate(runtime=Replay(respond), **work)

    def invalid_scan(key, payload):
        if '/scan/' in key:
            return {'candidates': [{**candidate('service', 'answer', supplement),
                                    'evidence': [ref(supplement, '凭空引文')]}]}
        return {'blocks': []}

    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=Replay(invalid_scan), align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'


def test_scan_clause_ranges_preserve_separate_question_and_fact_in_one_source():
    question = '谁来跟进投诉？'
    fact = '到站后，由二号位跟进。'
    main = source('main', 1, question + '设备已经归位。' + fact)
    work = data([rule('service', '服务投诉交接')], [main],
                claims={('service', '确认'): [main]}, origins={'service': 'main'})
    work['final_coverage']['rules'][0]['evidence'] = [ref(main, fact)]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [
                {**candidate('service', 'question', main),
                 'evidence': [dict(source_ref(main), source_start=0, first_clause=1, last_clause=1)]},
                {**candidate('service', 'answer', main),
                 'evidence': [dict(source_ref(main), source_start=0, first_clause=3, last_clause=4)]},
            ]}
        return {'blocks': []}

    runtime = Replay(respond)
    document = generate(runtime=runtime, align_final_evidence=True, **work)
    blocks = topic(document['sections'], 'service')['blocks']
    assert [block['evidence'] for block in blocks] == [[ref(main, question)], [ref(main, fact)]]
    scan, = [payload for key, payload in runtime.calls if '/scan/' in key]
    part, = scan['segments']
    assert part['text'] == main['text']
    assert part['clause_ends'] == [7, 14, 18, 25]
    assert not any('/scan-repair/' in key for key, _ in runtime.calls)


@pytest.mark.parametrize('source_start,first,last', [(8, 1, 1), (0, 0, 1), (0, 2, 1), (0, 1, 3)])
def test_invalid_clause_ranges_keep_whole_candidate_pending(source_start, first, last):
    main = source('main', 1, '必要事项。补充说明。')
    second = source('main', 2, '同样需要记录。')
    work = data([rule('service', '服务投诉交接')], [main, second])
    bad = dict(source_ref(main), source_start=source_start, first_clause=first, last_clause=last)
    item = {**candidate(None, 'answer', main), 'evidence': [bad, ref(second)]}

    def respond(key, payload):
        if '/scan/' in key or '/scan-repair/' in key:
            return {'candidates': [item]}
        if '/draft/' in key:
            pytest.fail('A candidate with an invalid span must not reach initial drafting')
        return {'blocks': []}

    runtime = Replay(respond)
    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=runtime, align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    repair, = [payload for key, payload in runtime.calls if '/scan-repair/' in key]
    assert repair['problems'][0]['locations'] == [source_ref(main), source_ref(second)]
    draft_repair, = [payload for key, payload in runtime.calls if '/repair/' in key]
    assert draft_repair['candidates'] == []
    assert {problem['seq'] for problem in draft_repair['problems']} == {1, 2}


def test_scan_span_cannot_select_unseen_part_of_a_locked_source():
    main = source('main', 1, '合成一。合成二。合成三。合成四。')
    work = data([rule('service', '服务投诉交接')], [main])
    hidden = dict(source_ref(main), source_start=12, first_clause=1, last_clause=1)
    item = {**candidate(None, 'answer', main), 'evidence': [hidden]}

    class SizedReplay(Replay):
        def fits(self, prompt, payload, schema):
            if 'include_other' in payload:
                assert all('clause_ends' in part for part in payload['segments'])
                return all(len(part['text']) <= 4 for part in payload['segments']) and len(payload['segments']) <= 3
            return super().fits(prompt, payload, schema)

    def respond(key, payload):
        if '/scan/0/0' in key or '/scan-repair/' in key:
            return {'candidates': [item]}
        return {'candidates': []} if '/scan/' in key else {'blocks': []}

    runtime = SizedReplay(respond)
    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=runtime, align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    repair, = [payload for key, payload in runtime.calls if '/scan-repair/' in key]
    assert [part['source_start'] for part in repair['segments']] == [0, 4, 8]


def test_literal_scan_mismatches_are_reread_once_with_their_original_candidate_addresses():
    question = source('main', 1, '备用终端的位置是哪里？')
    context = source('main', 2, '这里说的是备用终端。')
    answer = source('main', 3, '在二号柜。')
    other = source('main', 4, '散会后请关灯。')
    work = data([rule('check', '备用终端')], [question, context, answer, other])
    fixed_question = {**candidate('check', 'question', question), 'evidence': [ref(question), ref(context)]}
    fixed_other = candidate(None, 'statement', other)
    bad_quote = '转写里没有的引文'
    valid_answer = candidate('check', 'answer', answer)

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [
                {**fixed_question, 'evidence': [ref(question, bad_quote), ref(context)]},
                {**fixed_other, 'evidence': [ref(other, bad_quote)]}, valid_answer,
            ]}
        if '/scan-repair/' in key:
            selected_other = {**fixed_other,
                              'evidence': [dict(source_ref(other), source_start=0, first_clause=1, last_clause=1)]}
            return {'candidates': [selected_other, fixed_question]}
        if '/draft/' in key:
            if payload['rule'] is None:
                return {'blocks': [paragraph(other)]}
            first_turn = turn('question', question)
            first_turn['evidence'].append(source_ref(context))
            turns = [first_turn, turn('answer', answer)]
            return {'blocks': [dict(phase='main', kind='qa', title='备用终端', source_mode='dialogue', turns=turns,
                                    evidence=[source_ref(question), source_ref(context), source_ref(answer)])]}
        return {'blocks': []}

    runtime = Replay(respond)
    document = generate(runtime=runtime, align_final_evidence=True, **work)
    normal, = [payload for key, payload in runtime.calls if '/scan/' in key]
    repair, = [payload for key, payload in runtime.calls if '/scan-repair/' in key]
    assert repair['segments'] == [part for part in normal['segments'] if part['seq'] in (1, 2, 4)]
    assert repair['problems'] == [
        {'rule_id': 'check', 'kind': 'question', 'locations': [source_ref(question), source_ref(context)]},
        {'rule_id': None, 'kind': 'statement', 'locations': [source_ref(other)]},
    ]
    assert not any('/repair/' in key for key, _ in runtime.calls)
    block, = topic(document['sections'], 'check')['blocks']
    assert block['turns'][0]['evidence'] == [ref(question), ref(context)]
    assert block['turns'][1]['evidence'] == [ref(answer)]
    block, = topic(document['sections'], None)['blocks']
    assert block['evidence'] == [ref(other)]


@pytest.mark.parametrize('change', [
    'rule', 'kind', 'address', 'incomplete', 'quote', 'ambiguous', 'schema', 'context_limit', 'v07',
])
def test_invalid_scan_repair_keeps_question_issue_for_bounded_draft_repair(change):
    question = source('main', 1, '备用终端的位置是哪里？')
    context = source('main', 2, '这里说的是备用终端。')
    other = source('main', 3, '明天再检查。')
    work = data([rule('check', '备用终端')], [question, context, other])
    initial = {**candidate('check', 'question', question), 'evidence': [ref(question, '凭空引文'), ref(context)]}
    retry = {**initial, 'evidence': [ref(question), ref(context)]}
    if change == 'rule':
        retry['rule_id'] = None
    elif change == 'kind':
        retry['kind'] = 'statement'
    elif change == 'address':
        retry['evidence'] = [ref(other), ref(context)]
    elif change == 'incomplete':
        retry['evidence'].pop()
    elif change == 'quote':
        retry['evidence'][1] = ref(context, '再次凭空引文')
    fixes = [retry, {**retry, 'evidence': [ref(question, '备用终端'), ref(context)]}] if change == 'ambiguous' else [retry]

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [initial]}
        if '/scan-repair/' in key:
            return {'invalid': fixes} if change == 'schema' else {'candidates': fixes}
        return {'blocks': [paragraph(question)]}

    class ContextLimitedReplay(Replay):
        def fits(self, prompt, payload, schema):
            return not ('include_other' in payload and 'problems' in payload) and super().fits(prompt, payload, schema)

    runtime = (ContextLimitedReplay if change == 'context_limit' else Replay)(respond)
    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=runtime, align_final_evidence=change != 'v07', **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    scan_repairs = [key for key, _ in runtime.calls if '/scan-repair/' in key]
    assert len(scan_repairs) == (0 if change in ('context_limit', 'v07') else 1)
    draft_repairs = [payload for key, payload in runtime.calls if '/repair/' in key]
    assert len(draft_repairs) == (1 if scan_repairs else 2)
    assert any(problem['kind'] == 'question' and problem['seq'] == 1
               for payload in draft_repairs for problem in payload['problems'])


def test_scan_reread_spends_one_task_round_and_three_locations_across_window_resume():
    segments = [source('main', seq, f'合成发言 {seq}。') for seq in range(1, 9)]
    work = data([rule('check', '备用终端')], segments)
    interrupted = False

    def respond(key, payload):
        nonlocal interrupted
        if '/scan/' in key:
            indices = [part['seq'] for part in payload['segments']]
            if 7 in indices and not interrupted:
                interrupted = True
                raise RuntimeError('offline resume test')
            return {'candidates': [
                {**candidate('check', 'statement', segments[seq - 1]),
                 'evidence': [ref(segments[seq - 1], '凭空引文')]}
                for seq in indices if seq == 7 or indices[0] == 1
            ]}
        if '/scan-repair/' in key:
            return {'candidates': [candidate('check', 'statement', segments[seq - 1]) for seq in (1, 2, 3, 4)]}
        return {'blocks': []}

    runtime = Replay(respond, window_parts=4)
    with pytest.raises(RuntimeError, match='offline resume test'):
        generate(runtime=runtime, align_final_evidence=True, **work)
    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=runtime, align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    assert sum('/scan/0/0' in key for key, _ in runtime.calls) == 1
    scan_repair, = [payload for key, payload in runtime.calls if '/scan-repair/' in key]
    assert [part['seq'] for part in scan_repair['segments']] == [1, 2, 3]
    draft_repair, = [(key, payload) for key, payload in runtime.calls if '/repair/' in key]
    assert '/repair/2/' in draft_repair[0]
    assert {problem['seq'] for problem in draft_repair[1]['problems']} == {4, 7}


def test_scan_candidate_with_four_distinct_locations_is_not_partially_reread():
    segments = [source('main', seq, f'合成发言 {seq}。') for seq in range(1, 5)]
    work = data([rule('check', '备用终端')], segments)
    initial = {**candidate('check', 'statement', segments[0]),
               'evidence': [ref(segments[0], '凭空引文'), *(ref(segment) for segment in segments[1:])]}
    runtime = Replay(lambda key, payload: {'candidates': [initial]} if '/scan/' in key else {'blocks': []})
    with pytest.raises(MinutesError, match='after bounded repair') as exc:
        generate(runtime=runtime, align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    assert not any('/scan-repair/' in key for key, _ in runtime.calls)
    drafts = [payload for key, payload in runtime.calls if '/repair/' in key]
    assert len(drafts) == 2
    assert {problem['seq'] for payload in drafts for problem in payload['problems']} == {1, 2, 3, 4}


def test_invalid_scan_address_fails_without_reread():
    segment = source('main', 1, '请核对备用终端。')
    missing = source('main', 2, '找不到这个段址。')
    work = data([rule('check', '备用终端')], [segment])
    runtime = Replay(lambda key, payload: {'candidates': [candidate('check', 'question', missing)]})
    with pytest.raises(MinutesError, match='no valid location to repair') as exc:
        generate(runtime=runtime, align_final_evidence=True, **work)
    assert exc.value.code == 'INVALID_EVIDENCE'
    key, = [key for key, _ in runtime.calls]
    assert '/scan/' in key


def test_withdrawn_old_confirmation_does_not_turn_a_main_request_into_a_completed_check():
    main = source('main', 1, '起飞前请查验电量。')
    rules = [rule('check', '移动终端查验')]
    work = data(rules, [main])
    work['main_baseline'] = coverage(rules, 1, scope='main', claims={('check', '确认'): [main]},
                                     origins={'check': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('check', 'statement', main)]}
        return {'blocks': [paragraph(main, '所有移动终端的电量均已查验完毕。')]}

    replay = Replay(respond)
    document = generate(runtime=replay, align_final_evidence=True, **work)
    block, = topic(document['sections'], 'check')['blocks']
    assert block['text'] == '原文摘录：' + main['text'] and block['evidence'] == [ref(main)]
    assert [key.split('/')[-2] for key, _ in replay.calls if '/repair/' in key] == ['1', '2']


def test_withdrawn_verbatim_old_claim_is_attributed_even_if_scan_misses_the_correction():
    rules = [rule('check', '终端查验')]
    old = source('main', 1, '查验已完成。')
    correction = source('main', 2, '更正，实际尚未查验。')
    work = data(rules, [old, correction])
    work['main_baseline'] = coverage(rules, 2, scope='main', claims={('check', '确认'): [old]},
                                     origins={'check': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [candidate('check', 'statement', old)]}
        return {'blocks': [paragraph(old)]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    block, = topic(document['sections'], 'check')['blocks']
    assert block['text'] == '主会发言摘录（非终审结论）：' + old['text']
    assert block['evidence'] == [ref(old)]


def test_fallback_does_not_strip_negation_from_disputed_main_speech():
    clipped = '已完成查验。'
    main = source('main', 1, '尚无人确认' + clipped)
    rules = [rule('check', '终端查验')]
    work = data(rules, [main])
    work['main_baseline'] = coverage(rules, 1, scope='main', claims={('check', '确认'): [main]},
                                     origins={'check': 'main'})

    def respond(key, payload):
        if '/scan/' in key:
            return {'candidates': [{**candidate('check', 'statement', main), 'evidence': [ref(main, clipped)]}]}
        return {'blocks': [paragraph(main, clipped)]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    block, = topic(document['sections'], 'check')['blocks']
    assert block['text'] == '原文摘录：' + main['text'] and block['evidence'] == [ref(main)]
