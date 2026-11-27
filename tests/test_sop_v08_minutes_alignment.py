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
