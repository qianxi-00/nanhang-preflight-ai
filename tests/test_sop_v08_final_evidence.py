"""Replay the public V0.8 adjudicator on sealed, synthetic wire results."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from test_sop_v07_review import ModelDouble, ref, rule, segment


def frozen_rule(rid, name):
    raw = json.loads((Path(__file__).parents[1] / 'docs/静态SOP.json').read_text(encoding='utf-8'))
    item = next(r for r in raw if r['id'] == rid)
    return {**item, 'recognitionPoints': [p for p in item['recognitionPoints'] if p['name'] == name]}


def wire(rules, phase, through, chains):
    rows = []
    for item in rules:
        points, quotes, missing, main = [], [], [], []
        for point in item['recognitionPoints']:
            name = point['name']
            chain = chains.get(name, [])
            ids = list(dict.fromkeys(q['segment_id'] for q in chain))
            points.append(dict(point_name=name, point_description=point['description'],
                               status='covered' if ids else 'uncovered', evidence_segment_ids=ids))
            if not ids:
                missing.append(name)
            main.append(bool(chain) and all(q['phase'] == 'main' for q in chain))
            quotes.extend(q for q in chain if q not in quotes)
        aggregate = any if item['coverageMode'] == 'any' else all
        ok = aggregate(bool(p['evidence_segment_ids']) for p in points)
        rows.append(dict(rule_id=item['id'], rule_name=item['name'], sop_stage=item['sopStage'],
                         risk_level=item['riskLevel'], coverage_mode=item['coverageMode'],
                         explanation='合成阶段判断', status='covered' if ok else 'uncovered',
                         covered_by=('main' if aggregate(main) else 'supplement') if ok else None,
                         point_results=points, missing_points=missing, evidence=quotes))
    omitted = [r['rule_id'] for r in rows if r['missing_points'] and r['status'] == 'uncovered']
    count = len(rows) - len(omitted)
    return dict(phase_scope=phase, through_seq=through, phase_final=True, covered_rule_count=count,
                coverage_rate=count / len(rows), total_rule_count=len(rows), rules=rows, omitted_rule_ids=omitted)


def check(quote, why, disposition='insufficient', counters=()):
    return dict(examined=quote, disposition=disposition, reason=why, counterevidence=list(counters))


def response(status, checks, *, additional=(), criteria=(), why='已按本点条件核对原文。'):
    if isinstance(checks, dict):
        items = []
        for group_id, action in checks.items():
            if isinstance(action, list):
                items.extend({'group_id': group_id, **entry} for entry in action)
            else:
                items.append({'group_id': group_id, **action})
    else:
        items = list(checks)
    return dict(status=status, explanation=why, old_checks=items,
                additional_evidence=list(additional) if status == 'covered' else [],
                criteria=list(criteria) if criteria else [])


def decision(payload, checks, evidence=(), *, criteria=(), why='已按本点条件核对原文。', covered=None):
    actions = {}
    for item in checks:
        action = dict(item)
        if 'examined' in action:
            quote = action.pop('examined')
            candidate, = [p for p in payload['prior_candidates']
                          if all(p[k] == quote[k] for k in ('phase', 'segment_id', 'seq'))
                          and ('quote_options' in p or p['quote'] in quote['quote'])]
            options = candidate.get('quote_options', [candidate])
            option = next((option for option in options if option['quote'] == quote['quote']), None)
            if option is None:
                option = next(option for option in options if option['quote'] in quote['quote'])
                action['passage'] = quote['quote']
            group_id = candidate['candidate_id']
            if 'quote_options' in candidate:
                action['option_id'] = option['candidate_id']
        else:
            group_id = action.pop('group_id', None) or action.pop('candidate_id')
        assert group_id not in actions
        actions[group_id] = action
    if covered is None:
        covered = bool(evidence)
    return response('covered' if covered else 'uncovered', actions, additional=evidence, criteria=criteria, why=why)


def reconcile(runtime, rules, segments, prior, final, **options):
    from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final

    return reconcile_final(runtime=runtime, rules=rules, segments=segments, prior=prior, final=final, **options)


@pytest.mark.parametrize('status', ['covered', 'uncovered'])
def test_private_verdict_binds_single_point_and_candidate_address(status):
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '原定由甲交接。'), segment(2, '更正为乙交接。')]
    old, correction = map(ref, parts)
    prior = wire(rules, 'main', 2, {'交接': [old]})
    final = wire(rules, 'final', 2, {})
    checked_old = dict(disposition='superseded',
                       reason='后续明确更正。', counterevidence=[correction])
    verdict = response(status, {'P1': checked_old}, additional=[correction] if status == 'covered' else [])

    model = ModelDouble(lambda _: verdict)
    result = reconcile(model, rules, parts, prior, final)

    assert result['rules'][0]['point_results'][0]['status'] == status
    assert result['rules'][0]['evidence'] == ([correction] if status == 'covered' else [])
    audit, = model.artifacts.values()
    assert (audit['rule_id'], audit['point_name']) == ('r', '交接')
    assert audit['old_checks'] == [check(old, '后续明确更正。', 'superseded', [correction])]
    assert len(model.calls) == 1


def test_lost_positive_rereads_original_and_answer_two_later_in_same_phase():
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '无关主会'), segment(1, '谁来交接轮椅旅客？', phase='supplement'),
             segment(2, '稍等。', phase='supplement'), segment(3, '落地后我和地服当面交接。', phase='supplement')]
    question, answer = ref(parts[1]), ref(parts[3])
    prior = wire(rules, 'main_and_supplement', 3, {'交接': [question]})
    final = wire(rules, 'final', 3, {})

    def reply(payload):
        if payload['operation'] == 'final_main_search':
            return {'points': [search_finding(payload, '交接')]}
        assert [s['segment_id'] for s in payload['segments']] == ['supplement-1', 'supplement-2', 'supplement-3']
        return decision(payload, [check(question, '问答共同明确交接安排。', 'supports')], [question, answer])

    runtime = ModelDouble(reply)
    result = reconcile(runtime, rules, parts, prior, final)
    assert result['rules'][0]['evidence'] == [question, answer]
    assert result['rules'][0]['covered_by'] == 'supplement'
    assert result['coverage_rate'] == 1 and final['coverage_rate'] == 0
    calls = len(runtime.calls)
    assert reconcile(runtime, rules, parts, deepcopy(prior), deepcopy(final)) == result
    assert len(runtime.calls) == calls


@pytest.mark.parametrize('bad', ['missing_id', 'invented', 'other_topic', 'self_correction', 'missing_counter',
                                  'unlocated', 'keeps_when_uncovered', 'unsolicited_point', 'blank_reason'])
def test_unverified_disposition_has_one_repair_then_fails_technically(bad):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['服务投诉'])]
    parts = [segment(1, '温度舒适。与前舱保持联系。'), segment(2, '机上电池。')]
    old = [ref(parts[0], '温度舒适'), ref(parts[1])]
    prior = wire(rules, 'main', 2, {'服务投诉': old})
    final = wire(rules, 'final', 2, {})
    checks = {f'P{i}': dict(disposition='insufficient', reason='讨论电池或温度，没有本航班投诉主题。',
                          counterevidence=[]) for i in (1, 2)}
    if bad == 'missing_id':
        del checks['P2']
    elif bad == 'invented':
        checks['P1']['passage'] = '并无此话'
    elif bad == 'other_topic':
        checks['P1']['passage'] = '与前舱保持联系。'
    elif bad == 'self_correction':
        checks['P1'].update(disposition='superseded', counterevidence=[old[0]])
    elif bad == 'missing_counter':
        checks['P1']['disposition'] = 'superseded'
    elif bad == 'unlocated':
        checks['P1']['disposition'] = 'unlocated'
    elif bad == 'keeps_when_uncovered':
        checks['P1']['disposition'] = 'supports'
    elif bad == 'unsolicited_point':
        pass
    else:
        checks['P1']['reason'] = '   '
    reply = response('uncovered', checks)
    if bad == 'unsolicited_point':
        reply['point_name'] = '物品准备'
    runtime = ModelDouble(lambda _: reply)
    with pytest.raises(ReviewError) as error:
        reconcile(runtime, rules, parts, prior, final)
    assert error.value.code in {'MODEL_INVALID_OUTPUT', 'INVALID_EVIDENCE'}
    assert len(runtime.calls) == 2
    assert not runtime.artifacts


@pytest.mark.parametrize('corrected', [True, False], ids=['corrected', 'still-invalid'])
def test_final_evidence_repair_targets_the_exact_disposition_conflict(corrected):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '仍需确认交接人。'), segment(2, '当天由值班员交接。')]
    old, new = map(ref, parts)
    prior = wire(rules, 'main', 2, {'交接': [old]})
    final = wire(rules, 'final', 2, {})
    insufficient = dict(disposition='insufficient',
                        reason='没有确定交接人。', counterevidence=[])
    valid = response('covered', {'P1': insufficient}, additional=[new])
    invalid = response('covered', {'P1': insufficient}, additional=[old])

    replies = iter([invalid, valid if corrected else invalid])
    runtime = ModelDouble(lambda _: next(replies))
    if corrected:
        result = reconcile(runtime, rules, parts, prior, final)
        assert result['rules'][0]['status'] == 'covered'
        assert result['rules'][0]['evidence'] == [new]
    else:
        with pytest.raises(ReviewError, match='Prior evidence disposition contradicts the final judgment') as exc:
            reconcile(runtime, rules, parts, prior, final)
        assert exc.value.code == 'MODEL_INVALID_OUTPUT'

    (first_key, first), (repair_key, repair) = runtime.calls
    assert first_key.endswith(':model') and repair_key.endswith(':repair')
    assert repair['repair_hint'] == {'kind': 'prior_disposition_mismatch', 'candidate_id': 'P1',
                                     'disposition': 'insufficient', 'in_selected_evidence': True}
    assert first['expected_point'] == {'rule_id': 'r', 'point_name': '交接'}
    assert 'repair_hint' not in first


def test_additional_evidence_materializes_only_selected_prior_passages_in_order():
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '先明确交接人。'), segment(2, '确认交接地点。'), segment(3, '工具已归位。'),
             segment(4, '最后签收。'), segment(5, '记录签收时间。')]
    person, place, irrelevant, receipt, time = map(ref, parts)
    prior = wire(rules, 'main', 5, {'交接': [place, irrelevant, person]})
    final = wire(rules, 'final', 5, {})
    checks = {
        'P1': dict(disposition='supports', reason='确认交接地点。', counterevidence=[]),
        'P2': dict(disposition='insufficient', reason='工具归位没有确认交接安排。', counterevidence=[]),
        'P3': dict(disposition='supports', reason='明确交接人。', counterevidence=[]),
    }
    runtime = ModelDouble(lambda _: response('covered', checks,
                                             additional=[time, receipt]))
    result = reconcile(runtime, rules, parts, prior, final)

    assert [key.rsplit(':', 1)[-1] for key, _ in runtime.calls] == ['model']
    assert result['rules'][0]['evidence'] == [time, receipt, person, place]
    assert result['rules'][0]['point_results'][0]['evidence_segment_ids'] == ['main-5', 'main-4', 'main-1', 'main-2']
    audit = next(iter(runtime.artifacts.values()))
    assert audit['old_checks'] == [check(place, '确认交接地点。', 'supports'),
                                   check(irrelevant, '工具归位没有确认交接安排。'),
                                   check(person, '明确交接人。', 'supports')]
    assert 'additional_evidence' not in audit


@pytest.mark.parametrize('extra_quote, expected_quotes', [
    ('甲接班。', ['甲接班。']),
    ('甲接班。签收单在台面。', ['甲接班。签收单在台面。', '甲接班。']),
])
def test_additional_evidence_accepts_redundant_verified_support(extra_quote, expected_quotes):
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '甲接班。签收单在台面。')]
    previous = ref(parts[0], '甲接班。')
    prior = wire(rules, 'main', 1, {'交接': [previous]})
    final = wire(rules, 'final', 1, {})
    action = dict(disposition='supports', reason='确认甲接班。', counterevidence=[])
    runtime = ModelDouble(lambda _: response('covered', {'P1': action},
                                             additional=[ref(parts[0], extra_quote)]))

    result = reconcile(runtime, rules, parts, prior, final)

    assert [key.rsplit(':', 1)[-1] for key, _ in runtime.calls] == ['model']
    assert result['rules'][0]['evidence'] == [ref(parts[0], quote) for quote in expected_quotes]
    assert next(iter(runtime.artifacts.values()))['old_checks'] == [check(previous, '确认甲接班。', 'supports')]


@pytest.mark.parametrize('defect, message', [
    ('both', 'Model returned malformed structured review output'),
    ('both_with_null', 'Model returned malformed structured review output'),
    ('neither', 'Model returned malformed structured review output'),
    ('null', 'Model returned malformed structured review output'),
    ('uncovered_with_support', 'Uncovered judgment cannot mark prior group as supports'),
    ('uncovered_with_evidence', 'Uncovered judgment cannot retain additional evidence'),
    ('uncovered_with_criteria', 'Uncovered judgment cannot retain additional evidence'),
    ('covered_without_evidence', 'Final judgment and sufficient evidence chain disagree'),
    ('insufficient_in_additional', 'Prior evidence disposition contradicts the final judgment'),
    ('superseded_in_additional', 'Superseded evidence requires a later literal correction'),
    ('nonliteral', 'Evidence does not match a source segment'),
])
def test_additional_evidence_invalid_replies_cannot_publish_after_one_repair(defect, message):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '原定甲交接。'), segment(2, '更正为乙交接。')]
    previous, correction = map(ref, parts)
    prior = wire(rules, 'main', 2, {'交接': [previous]})
    final = wire(rules, 'final', 2, {})
    action = dict(disposition='supports', reason='明确交接人。', counterevidence=[])
    reply = response('covered', {'P1': action})
    if defect in ('both', 'both_with_null'):
        reply['evidence'] = [] if defect == 'both' else None
    elif defect == 'neither':
        del reply['old_checks']
    elif defect == 'null':
        reply['additional_evidence'] = None
    elif defect.startswith('uncovered'):
        reply['status'] = 'uncovered'
        reply['additional_evidence'] = [previous] if defect == 'uncovered_with_evidence' else []
        if defect != 'uncovered_with_support':
            reply['old_checks'][0].update(disposition='insufficient', reason='只说明原定安排。')
        if defect == 'uncovered_with_criteria':
            reply['criteria'] = [dict(criterion='inspection', evidence=[previous])]
    elif defect == 'covered_without_evidence':
        reply['old_checks'][0].update(disposition='insufficient', reason='只说明原定安排。')
    elif defect in ('insufficient_in_additional', 'superseded_in_additional'):
        reply['additional_evidence'] = [previous]
        if defect == 'insufficient_in_additional':
            reply['old_checks'][0].update(disposition='insufficient', reason='只说明原定安排。')
        elif defect == 'superseded_in_additional':
            reply['old_checks'][0].update(disposition='superseded', reason='后续已更正交接人。', counterevidence=[correction])
    else:
        reply['additional_evidence'] = [ref(parts[1], '更正为丙交接。')]

    runtime = ModelDouble(lambda _: reply)
    with pytest.raises(ReviewError, match=message):
        reconcile(runtime, rules, parts, prior, final)
    assert [key.rsplit(':', 1)[-1] for key, _ in runtime.calls] == ['model', 'repair']
    assert not runtime.artifacts


def test_revocation_without_counter_requires_literal_old_source_and_can_repair_once():
    rules = [rule('r', ['服务投诉'])]
    parts = [segment(1, '温度舒适。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'服务投诉': [old]})
    final = wire(rules, 'final', 1, {})
    why = '仅讨论温度，没有投诉主题。'
    runtime = ModelDouble(lambda p: decision(p, [check(old, why)] if 'repair_hint' in p else [], why=why))
    result = reconcile(runtime, rules, parts, prior, final)
    assert result['coverage_rate'] == 0 and result['rules'][0]['explanation'] == why
    audit = next(a for a in runtime.artifacts.values() if 'old_checks' in a)
    assert audit['old_checks'] == [check(old, why)]
    assert len(runtime.calls) == 2


@pytest.mark.parametrize('first_check', ['omitted', 'short'])
def test_repair_checks_groups_or_exact_short_passage_and_recovers_supported_chain(first_check):
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '天气晴。轮椅旅客落地后和地服当面交接。')]
    unrelated = ref(parts[0], '天气晴。')
    supported = ref(parts[0], '轮椅旅客落地后和地服当面交接。')
    prior = wire(rules, 'main', 1, {'交接': [unrelated, supported]})
    final = wire(rules, 'final', 1, {})
    checked = check(unrelated, '天气与交接无关。')
    reason = '明确落地后的责任人与交接动作。'

    def adjudicate(payload):
        candidate, = [q for q in payload['prior_candidates'] if q['quote'] == supported['quote']]
        candidate_id = candidate['candidate_id']
        if 'repair_hint' in payload:
            if first_check == 'omitted':
                assert payload['repair_hint'] == {'kind': 'check_prior_groups', 'candidate_ids': ['P1', 'P2']}
            else:
                assert payload['repair_hint'] == {'kind': 'passage_candidate_mismatch', 'candidate_id': candidate_id}
            return decision(payload, [checked, check(supported, reason, 'supports')], covered=True)
        actions = [checked]
        if first_check == 'short':
            actions.append(dict(group_id=candidate_id, passage='轮椅旅客', disposition='insufficient',
                                reason='未说清交接动作。', counterevidence=[]))
        return decision(payload, actions)

    runtime = ModelDouble(adjudicate)
    result = reconcile(runtime, rules, parts, prior, final)
    assert result['rules'][0]['evidence'] == [supported]
    assert result['coverage_rate'] == 1 and result['rules'][0]['covered_by'] == 'main'
    audit = next(a for a in runtime.artifacts.values() if 'old_checks' in a)
    assert audit['old_checks'] == [checked, check(supported, reason, 'supports')]
    assert len(runtime.calls) == 2
    assert reconcile(runtime, rules, parts, prior, final) == result and len(runtime.calls) == 2


def test_explicit_candidate_id_cannot_examine_a_different_prior_passage():
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '今天。天气晴。轮椅旅客落地后和地服当面交接。')]
    unrelated = ref(parts[0], '天气晴。')
    supported = ref(parts[0], '轮椅旅客落地后和地服当面交接。')
    prior = wire(rules, 'main', 1, {'交接': [unrelated, supported]})
    final = wire(rules, 'final', 1, {})

    def adjudicate(payload):
        wrong_id = next(q['candidate_id'] for q in payload['prior_candidates'] if q['quote'] == supported['quote'])
        wrong = dict(group_id=wrong_id, passage=unrelated['quote'], disposition='insufficient',
                     reason='天气与交接无关。', counterevidence=[])
        return decision(payload, [check(unrelated, '天气与交接无关。'), wrong])

    runtime = ModelDouble(adjudicate)
    with pytest.raises(ReviewError, match='Examined passage does not match its prior candidate ID'):
        reconcile(runtime, rules, parts, prior, final)
    assert len(runtime.calls) == 2
    assert not runtime.artifacts


@pytest.mark.parametrize('corrected', [True, False], ids=['corrected', 'still-missing'])
def test_expanded_disposition_still_requires_explicit_checks_for_other_candidates(corrected):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '天气晴。客舱温度舒适。'), segment(2, '核对证照。')]
    a, b = [ref(parts[0], text) for text in ('天气晴。', '客舱温度舒适。')]
    c = ref(parts[1])
    prior = wire(rules, 'main', 2, {'交接': [a, b, c]})
    final = wire(rules, 'final', 2, {})
    reason = '没有明确旅客交接安排。'

    def adjudicate(payload):
        ids = {q['quote']: q['candidate_id'] for q in payload['prior_candidates']}
        merged = dict(group_id=ids[a['quote']], passage=parts[0]['text'], disposition='insufficient',
                      reason=reason, counterevidence=[])
        if 'repair_hint' in payload:
            assert payload['repair_hint'] == {'kind': 'check_prior_groups', 'candidate_ids': ['P1', 'P2', 'P3']}
            if corrected:
                return decision(payload, [merged, check(b, reason), check(c, reason)])
        return decision(payload, [merged, check(c, reason)])

    runtime = ModelDouble(adjudicate)
    if corrected:
        assert reconcile(runtime, rules, parts, prior, final)['coverage_rate'] == 0
    else:
        with pytest.raises(ReviewError, match='Missing prior candidate group_id in old_checks'):
            reconcile(runtime, rules, parts, prior, final)
        assert not runtime.artifacts
    assert len(runtime.calls) == 2


def finding(name, refs=(), counters=(), *, status=None, why='本轮扫描'):
    return dict(rule_id='r', point_name=name, status=status or ('covered' if refs else 'uncovered'),
                explanation=why, evidence=list(refs), counterevidence=list(counters))


def search_finding(payload, name, refs=(), counters=(), *, status=None, why='本轮扫描', rid=None):
    code = next((p['point_code'] for r in payload['rules'] for p in r['recognitionPoints']
                 if p['name'] == name and (rid is None or r['id'] == rid)), f'WRONG-{name}')
    return dict(point_code=code, status=status or ('covered' if refs else 'uncovered'),
                explanation=why, evidence=list(refs), counterevidence=list(counters))


def test_disjoint_positive_topics_in_same_phase_use_only_related_point_and_keep_shared_quotes():
    rules = [rule('r', ['服务投诉', '同段另一点', '第三点'])]
    parts = [segment(1, '温度适宜。'), segment(2, '餐食投诉。交接已确认。电池已确认。')]
    old = ref(parts[0])
    a, b, c = [ref(parts[1], text) for text in ('餐食投诉。', '交接已确认。', '电池已确认。')]
    prior = wire(rules, 'main', 2, {'服务投诉': [old], '同段另一点': [b], '第三点': [c]})
    final = wire(rules, 'final', 2, {'同段另一点': [b], '第三点': [c]})
    why = '旧话涉及温度，新话未说明本班对应处置。'
    result = reconcile(ModelDouble(lambda p: decision(p, [check(old, why)], why=why)),
                       rules, parts, prior, final,
                       findings=[finding('服务投诉'), finding('同段另一点', [b]), finding('第三点', [c])],
                       candidates=[finding('服务投诉', [a])])
    assert result['rules'][0]['evidence'] == [b, c]
    assert result['rules'][0]['point_results'][1:] == final['rules'][0]['point_results'][1:]
    assert result['rules'][0]['status'] == 'covered' and result['rules'][0]['missing_points'] == ['服务投诉']


def test_new_supplement_dependency_detected_even_with_shared_old_address():
    rules = [rule('r', ['服务投诉'])]
    parts = [segment(1, '天气重申。'), segment(1, '前舱投诉需单独解释。', phase='supplement')]
    old, new = map(ref, parts)
    prior = wire(rules, 'main_and_supplement', 1, {'服务投诉': [old]})
    final = wire(rules, 'final', 1, {'服务投诉': [old, new]})
    result = reconcile(ModelDouble(lambda p: decision(p, [check(old, '与投诉无关')], [new])),
                       rules, parts, prior, final)
    assert result['rules'][0]['evidence'] == [new]


def test_far_scan_counter_addresses_are_reread_independently_of_wire_result():
    rules = [rule('r', ['交接'])]
    parts = [segment(i, f'中间话题{i}') for i in range(1, 16)]
    parts[0]['text'] = '机下有人交接。'
    parts[-1]['text'] = '更正，机下交接取消。'
    old, correction = ref(parts[0]), ref(parts[-1])
    prior = wire(rules, 'main', 15, {'交接': [old]})
    final = wire(rules, 'final', 15, {'交接': [old]})

    def reply(payload):
        assert [s['seq'] for s in payload['segments']] == [1, 2, 3, 13, 14, 15]
        assert correction['segment_id'] in {a['segment_id'] for a in payload['candidate_addresses']}
        return decision(payload, [check(old, '交接已取消。', 'superseded', [correction])])

    result = reconcile(ModelDouble(reply), rules, parts, prior, final,
                       candidates=[finding('交接', [old], [correction], status='needs_context')])
    assert result['omitted_rule_ids'] == ['r']


@pytest.mark.parametrize('found', [True, False])
def test_source_competition_searches_whole_main_once_then_prefers_independent_sufficient_chain(found):
    rules = [rule('r', ['服务主题'])]
    parts = [segment(i, f'例行说明{i}') for i in range(1, 32)]
    parts[0]['text'] = '电池不能放行李。'
    parts[29]['text'], parts[30]['text'] = '今日服务主题？', '就餐食投诉重点解释。' if found else '稍后通知。'
    parts += [segment(i, f'补充{i}', phase='supplement') for i in range(1, 20)]
    old, main, supplement = ref(parts[0]), [ref(p) for p in parts[29:31]], [ref(p) for p in parts[-3:]]
    prior = wire(rules, 'main_and_supplement', 19, {'服务主题': [old]})
    final = wire(rules, 'final', 19, {'服务主题': supplement})
    expected = main if found else supplement

    def reply(payload):
        if payload['operation'] == 'final_main_search':
            assert [(s['phase'], s['seq']) for s in payload['segments']] == [('main', i) for i in range(1, 32)]
            return {'points': [search_finding(payload, '服务主题', main if found else [])]}
        assert {s['seq'] for s in payload['segments'] if s['phase'] == 'main'} == (
            {1, 2, 3, 28, 29, 30, 31} if found else {1, 2, 3})
        return decision(payload, [check(old, '谈电池，未谈服务投诉。')], expected)

    rt = ModelDouble(reply)
    result = reconcile(rt, rules, parts, prior, final)
    assert result['rules'][0]['evidence'] == expected
    assert result['rules'][0]['covered_by'] == ('main' if found else 'supplement')
    assert [p['operation'] for _, p in rt.calls] == ['final_main_search', 'final_evidence_reread']


@pytest.mark.parametrize('call_limit', [4, 10])
def test_long_main_source_search_obeys_frozen_task_budget_and_covers_every_window(call_limit):
    from preflight_ai.platform.sop_v07_model import ExecutionError

    rules = [rule('r', ['主题'])]
    parts = [segment(i, f'原文{i}') for i in range(1, 12)] + [segment(1, '新增', phase='supplement')]
    old, last = ref(parts[0]), ref(parts[-2])
    prior = wire(rules, 'main', 11, {'主题': [old]})
    final = wire(rules, 'final', 1, {'主题': [ref(parts[-1])]})
    visited = set()
    def answer(p):
        if len(rt.calls) > call_limit:
            raise ExecutionError('MODEL_CALL_LIMIT')
        if p['operation'] == 'final_main_search':
            seqs = {s['seq'] for s in p['segments']}
            visited.update(seqs)
            return {'points': [search_finding(p, '主题', [last] if 11 in seqs else [])]}
        assert visited == set(range(1, 12))
        return decision(p, [check(old, '未指出实际主题。')], [last])

    rt = ModelDouble(answer, budget=lambda p: p['operation'] != 'final_main_search' or len(p['segments']) <= 3)
    if call_limit == 4:
        with pytest.raises(ExecutionError, match='MODEL_CALL_LIMIT'):
            reconcile(rt, rules, parts, prior, final)
        assert len(visited) < 11 and all(p['operation'] == 'final_main_search' for _, p in rt.calls)
    else:
        assert reconcile(rt, rules, parts, prior, final)['rules'][0]['evidence'] == [last]
        assert len(rt.calls) == 10


@pytest.mark.parametrize('limit', [2, 3])
def test_main_search_packs_full_windows_by_rule_without_crossing_point_evidence(limit):
    rules = [rule('r', ['甲', '乙', '一致']), rule('s', ['丙'])]
    parts = [segment(i, f'主会{i}') for i in range(1, 18)]
    old, same, remote, correction = ref(parts[0]), ref(parts[2]), ref(parts[10]), ref(parts[16])
    prior = wire(rules, 'main', 17, {'甲': [old], '乙': [old], '丙': [old], '一致': [same]})
    final = wire(rules, 'final', 17, {'一致': [same]})
    searched = []

    def names(p):
        return [(r['id'], q['name']) for r in p['rules'] for q in r['recognitionPoints']]

    def reply(p):
        group = names(p)
        if p['operation'] == 'final_main_search':
            assert len(set(r['id'] for r in p['rules'])) == len(p['rules'])
            assert [s['seq'] for s in p['segments']] == list(range(1, 18))
            searched.append(group)
            return {'points': [search_finding(p, name, [remote] if name == '甲' else [],
                                              [correction] if name == '乙' else [], rid=rid)
                               for rid, name in reversed(group)]}
        (rid, name), = group
        assert p['candidate_evidence'] == ([remote] if name == '甲' else [])
        assert p['candidate_counterevidence'] == ([correction] if name == '乙' else [])
        return decision(p, [check(old, '原话没有给出确认内容。')], p['candidate_evidence'])

    rt = ModelDouble(reply, budget=lambda p: len(names(p)) <= limit)
    out = reconcile(rt, rules, parts, prior, final)
    assert out['rules'][0]['evidence'] == [remote, same]
    assert len(searched) == (1 if limit == 3 else 2)
    assert len(rt.calls) == 3 + len(searched)
    cached = [[(r['rule_id'], r['point_name']) for r in value['points']]
              for value in rt.artifacts.values() if 'points' in value]
    assert cached == searched
    assert reconcile(rt, rules, parts, prior, final) == out and len(rt.calls) == 3 + len(searched)


@pytest.mark.parametrize('bad', ['unseen_quote', 'duplicate', 'wrong_name', 'missing'])
def test_invalid_batch_member_alone_retries_and_exhausts_its_point_repair(bad):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['甲', '乙'])]
    parts = [segment(i, f'主会{i}') for i in range(1, 12)]
    old = ref(parts[0])
    prior = wire(rules, 'main', 11, {'甲': [old], '乙': [old]})
    final = wire(rules, 'final', 11, {})
    searched, decided = [], []

    def answer(p):
        names = [q['name'] for q in p['rules'][0]['recognitionPoints']]
        if p['operation'] == 'final_main_search':
            searched.append(names)
            a, b = search_finding(p, '甲'), search_finding(p, '乙')
            if len(searched) == 1:
                rows = {'unseen_quote': [a, search_finding(p, '乙', [dict(old, quote='伪造')])],
                        'duplicate': [a, b, b], 'wrong_name': [a, search_finding(p, '错')], 'missing': [a]}
                return {'points': rows[bad]}
            return {'points': [b]}
        decided.append(names[0])
        checks = [check(old, '未说明本点。')] if decided.count('甲') == 2 and names == ['甲'] else []
        return decision(p, checks)

    rt = ModelDouble(answer)
    with pytest.raises(ReviewError):
        reconcile(rt, rules, parts, prior, final)
    assert searched == [['甲', '乙'], ['乙']]
    assert decided.count('甲') == 2 and decided.count('乙') == 1


@pytest.mark.parametrize('reason', ['找不到指定片段。', 'cannot locate'])
def test_locator_only_failure_with_exact_quote_uses_repair_for_semantic_disposition(reason):
    rules, parts = [rule('r', ['检查'])], [segment(1, '检查了吗？')]
    a = ref(parts[0])
    reasons = iter([reason, '原文只有提问，未说明动作。'])
    rt = ModelDouble(lambda p: decision(p, [check(a, next(reasons))]))
    result = reconcile(rt, rules, parts, wire(rules, 'main', 1, {'检查': [a]}), wire(rules, 'final', 1, {}))
    assert result['coverage_rate'] == 0 and len(rt.calls) == 2


@pytest.mark.parametrize('equipment', [False, True], ids=['covered-other-point', 'uncovered-equipment'])
def test_criteria_outside_positive_equipment_require_repair(equipment):
    rid, point = ('sop-base-01', '飞行装具检查') if equipment else ('r', '交接')
    rules = [frozen_rule(rid, point) if equipment else rule(rid, [point])]
    parts = [segment(1, '已检查手表。' if equipment else '落地后我和地服交接轮椅旅客。')]
    prior_quote = ref(parts[0])
    prior = wire(rules, 'main', 1, {point: [prior_quote]})
    final = wire(rules, 'final', 1, {})
    checks = [check(prior_quote, '未说明全程保持。' if equipment else '明确了交接安排。',
                    'insufficient' if equipment else 'supports')]
    evidence = [] if equipment else [prior_quote]
    criteria = [dict(criterion='inspection', evidence=[prior_quote])]
    def respond(p):
        reply = decision(p, checks, evidence)
        if 'repair_hint' not in p:
            reply['criteria'] = criteria
        return reply

    rt = ModelDouble(respond)

    result = reconcile(rt, rules, parts, prior, final)

    row, = result['rules']
    assert row['status'] == ('uncovered' if equipment else 'covered')
    assert row['evidence'] == evidence
    audit = next(row for row in rt.artifacts.values() if 'old_checks' in row)
    assert audit['criteria'] == [] and audit['old_checks'] == checks
    assert len(rt.calls) == 2


@pytest.mark.parametrize('composed', [False, True], ids=['complete', 'composed'])
def test_equipment_chain_requires_literal_support_for_both_criteria(composed):
    rules = [frozen_rule('sop-base-01', '飞行装具检查')]
    parts = [segment(i, f'补充说明{i}', phase='supplement') for i in range(1, 13)]
    parts[-2]['text'], parts[-1]['text'] = '手表和装具检查合格。', '飞行全程要保持好。'
    inspection, throughout = map(ref, parts[-2:])
    prior = wire(rules, 'main_and_supplement', 12, {'飞行装具检查': [inspection]})
    final = wire(rules, 'final', 12, {})
    checks = [check(inspection, '检查已确认，须同时读下一段。', 'supports')]
    one = [dict(criterion='inspection', evidence=[inspection])]
    both = [*one, dict(criterion='throughout', evidence=[throughout])]
    def reply(p):
        is_repair = len(rt.calls) == 2
        extras = ([throughout] if is_repair else []) if composed else ([inspection, throughout] if is_repair else [inspection])
        return decision(p, checks, extras, criteria=both if is_repair else one, covered=True)

    rt = ModelDouble(reply)
    result = reconcile(rt, rules, parts, prior, final)
    assert result['rules'][0]['evidence'] == ([throughout, inspection] if composed else [inspection, throughout])
    assert len(rt.calls) == 2


def test_pair_with_only_one_half_kept_skips_agreement_fastpath_and_adjudicates_with_counter():
    rules = [frozen_rule('sop-base-01', '飞行装具检查')]
    parts = [segment(1, '手表合规。'), segment(2, '全程保持要求。')]
    a, b = map(ref, parts)
    prior = wire(rules, 'main', 2, {'飞行装具检查': [a, b]})
    final = wire(rules, 'final', 2, {'飞行装具检查': [a]})
    criteria = [dict(criterion='inspection', evidence=[a]), dict(criterion='throughout', evidence=[b])]
    def reply(p):
        return decision(p, [check(q, '两段合起来充分。', 'supports') for q in (a, b)], criteria=criteria, covered=True)

    fast = reconcile(ModelDouble(reply), rules, parts, prior, final)
    assert fast == final
    with_counter = reconcile(ModelDouble(reply), rules, parts, prior, final,
                             candidates=[dict(rule_id='sop-base-01', point_name='飞行装具检查', status='covered',
                                              explanation='存疑', evidence=[a], counterevidence=[b])])
    assert with_counter['rules'][0]['evidence'] == [a, b]


def test_main_hint_in_mixed_chain_does_not_replace_full_main_search_or_gain_second_repair():
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(i, f'主会{i}') for i in range(1, 15)] + [segment(1, '补充交接', phase='supplement')]
    a, hint, sup = ref(parts[0]), ref(parts[3]), ref(parts[-1])
    prior = wire(rules, 'main', 14, {'交接': [a]})
    final = wire(rules, 'final', 1, {'交接': [hint, sup]})
    def reply(p):
        if p['operation'] == 'final_main_search':
            if len(rt.calls) == 1:
                return {'points': [search_finding(p, '交接', [sup])]}
            return {'points': [search_finding(p, '交接')]}
        return response('uncovered', [])
    rt = ModelDouble(reply)
    with pytest.raises(ReviewError, match='Missing prior candidate group_id in old_checks'):
        reconcile(rt, rules, parts, prior, final, candidates=[finding('交接', [hint], status='needs_context')])
    assert [p['operation'] for _, p in rt.calls] == ['final_main_search', 'final_main_search', 'final_evidence_reread']


def test_source_binding_does_not_let_unverified_stage_or_private_rows_reach_model():
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '第一阶段。'), segment(1, '第二阶段。', phase='supplement')]
    prior = wire(rules, 'main', 1, {'交接': [ref(parts[0])]})
    final = wire(rules, 'final', 1, {})
    rt = ModelDouble(lambda p: pytest.fail('invalid input reached the model'))
    for old, options in [({**prior, 'phase_final': False}, {}),
                         (wire(rules, 'main', 1, {'交接': [ref(parts[1])]}), {}),
                         (prior, {'candidates': [finding('交接', [{**ref(parts[0]), 'phase': 'supplement'}])]}),
                         (prior, {'findings': [finding('交接', [ref(parts[0])], status='uncovered')]})]:
        with pytest.raises(ReviewError) as error:
            reconcile(rt, rules, parts, old, final, **options)
        assert error.value.code == 'INVALID_REVIEW_INPUT'


def test_memo_rebinds_policy_and_both_sealed_results_and_skips_agreement(monkeypatch):
    from preflight_ai.modules.sop_review import v08_final_evidence

    rules, parts = [rule('r', ['交接'])], [segment(1, '天气。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'交接': [old]})
    final = wire(rules, 'final', 1, {})
    rt = ModelDouble(lambda p: decision(p, [check(old, '没有交接安排。')]))
    for _ in range(2):
        reconcile(rt, rules, parts, prior, final)
    assert len(rt.calls) == 1
    prior['rules'][0]['explanation'] += '补充'
    reconcile(rt, rules, parts, prior, final)
    final['rules'][0]['explanation'] += '补充'
    reconcile(rt, rules, parts, prior, final)
    monkeypatch.setattr(v08_final_evidence, '_POLICY', 'synthetic-version-change')
    reconcile(rt, rules, parts, prior, final)
    assert len({key for key, _ in rt.calls}) == 4
    agrees = {**prior, 'phase_scope': 'final'}
    assert reconcile(rt, rules, parts, prior, agrees) == agrees and len(rt.calls) == 4


def test_personnel_guidance_reaches_adjudicator_and_keeps_specific_handoff_quotes():
    from preflight_ai.modules.sop_review.v07_review import V08_PEOPLE_FACTOR_GUIDANCE

    rules = [frozen_rule('sop-base-07', '人的因素')]
    parts = [segment(1, '本班有轮椅旅客。'), segment(2, '落地后乘务长与地服交接轮椅。')]
    a, b = map(ref, parts)
    prior = wire(rules, 'main', 2, {'人的因素': [a]})
    final = wire(rules, 'final', 2, {})

    class GuidanceDouble(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            assert V08_PEOPLE_FACTOR_GUIDANCE in prompt
            return super().call(key, prompt, payload, schema, **kwargs)

    model = GuidanceDouble(lambda p: decision(p, [check(a, '具体旅客需配合针对性交接。', 'supports')], [a, b]))
    assert reconcile(model, rules, parts, prior, final)['rules'][0]['evidence'] == [a, b]


@pytest.mark.parametrize('variant, error', [
    ('bare_group', 'Invalid option_id for shared prior group'),
    (True, 'malformed structured review output'),
    (0, 'malformed structured review output'),
    (-1, 'malformed structured review output'),
    (1.0, 'malformed structured review output'),
    ([1, 2], 'malformed structured review output'),
    ('Shared first', 'does not match its prior candidate ID'),
    ('0', 'does not match a source segment'),
    ('out_of_range', 'Invalid option_id for shared prior group'),
    ('unshared_candidate', 'Invalid option_id for shared prior group'),
    ('unknown_candidate', 'Duplicate or unknown prior candidate group_id'),
    ('legacy_dict', 'malformed structured review output'),
    ('group_list', 'Duplicate or unknown prior candidate group_id'),
    ('missing_group', 'Missing prior candidate group_id'),
    ('sibling_literal', 'does not match its prior candidate ID'),
    ('no_candidate', 'Invalid option_id for shared prior group'),
    ('legacy_field', 'malformed structured review output'),
    ('selected_but_insufficient', 'disposition contradicts the final judgment'),
    ('no_later_correction', 'requires a later literal correction'),
])
def test_shared_candidate_rejects_invalid_passages(variant, error):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['目标', '相邻'])]
    parts = [segment(1, 'Shared first. Shared second.'), segment(2, 'Unique fixture.')]
    first, second = [ref(parts[0], text) for text in ('Shared first.', 'Shared second.')]
    unique = ref(parts[1])
    prior = wire(rules, 'main', 2, {'目标': [first, unique], '相邻': [second]})
    final = wire(rules, 'final', 2, {'相邻': [second]})

    def adjudicate(payload):
        shared, unshared = payload['prior_candidates']
        action = dict(option_id='P1.1', disposition='supports', reason='原话确认目标。', counterevidence=[])
        other = dict(disposition='insufficient', reason='独立原话欠缺条件。', counterevidence=[])
        checks = {shared['candidate_id']: action, unshared['candidate_id']: other}
        if variant == 'bare_group':
            action['option_id'] = 'P1'
        elif variant == 'out_of_range':
            action['option_id'] = 'P1.3'
        elif variant == 'unshared_candidate':
            other['option_id'] = 'P1.1'
        elif variant == 'unknown_candidate':
            checks['bogus'] = action
        elif variant == 'legacy_dict':
            old_action = {k: v for k, v in action.items() if k != 'option_id'}
            checks = {'P1.1': old_action, 'P1.2': old_action, 'P2': other}
            return dict(status='covered', explanation='复核', old_checks=checks, additional_evidence=[first])
        elif variant == 'group_list':
            checks['P1'] = [action, dict(action, option_id='P1.2')]
        elif variant == 'missing_group':
            del checks['P1']
        elif variant == 'sibling_literal':
            action['passage'] = second['quote']
        elif variant == 'no_candidate':
            del action['option_id']
        elif variant == 'legacy_field':
            action['examined'] = first
        elif variant == 'selected_but_insufficient':
            action['disposition'] = 'insufficient'
        elif variant == 'no_later_correction':
            action['disposition'] = 'superseded'
        else:
            action['passage'] = variant
        return response('covered', checks, additional=[first])

    runtime = ModelDouble(adjudicate)
    with pytest.raises(ReviewError, match=error):
        reconcile(runtime, rules, parts, prior, final, findings=[finding('目标'), finding('相邻', [second])])
    assert [key.rsplit(':', 1)[-1] for key, _ in runtime.calls] == ['model', 'repair']
    assert not runtime.artifacts


@pytest.mark.parametrize('status, malformed, corrected', [
    ('uncovered', 'omitted', False), ('uncovered', 'omitted', True), ('covered', 'null', False),
    ('covered', 'null', True), ('uncovered', 'evidence', False), ('covered', 'legacy_dict', False),
    ('covered', 'cross_group', False), ('covered', 'cross_group', True),
    ('covered', 'empty_chain', False), ('covered', 'empty_chain', True),
    ('covered', 'non_equipment_criteria', False), ('covered', 'non_equipment_criteria', True),
])
def test_json_mode_enforces_verdict_and_focused_repair(status, malformed, corrected):
    import httpx
    from jsonschema import Draft202012Validator

    from preflight_ai.platform.config import Settings
    from preflight_ai.platform.sop_v07_model import ExecutionError, StructuredModel
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['相邻', '目标'])]
    parts = [segment(1, '证照完成。人数已核。部门到场。旧交接未落实。'), segment(2, '检查工具。交接地点待定。'),
             segment(3, '独立旧条件不足。'), segment(4, '随后确定乙交接。')]
    sibling, headcount, team, old = [ref(parts[0], text) for text in ('证照完成。', '人数已核。', '部门到场。', '旧交接未落实。')]
    other_sibling, other_old = [ref(parts[1], text) for text in ('检查工具。', '交接地点待定。')]
    unique, new = map(ref, parts[2:])
    others = [sibling, headcount, team, other_sibling]
    prior = wire(rules, 'main', 4, {'相邻': others, '目标': [old, other_old, unique]})
    final = wire(rules, 'final', 4, {'相邻': others})
    findings = [finding('相邻', others), finding('目标')]
    sent = []

    def transport(request):
        raw = json.loads(request.content)
        sent.append(raw)
        messages = {message['role']: message['content'] for message in raw['messages']}
        payload = json.loads(messages['user'])
        prompt, contract = messages['system'].split('符合以下结构：\n', 1)
        assert 'criteria' not in prompt
        schema = json.loads(contract)
        assert set(schema['properties']) == {'status', 'explanation', 'additional_evidence', 'old_checks', 'criteria'}
        assert schema['properties']['old_checks']['type'] == 'array'
        item_schema = schema['$defs'][schema['properties']['old_checks']['items']['$ref'].rsplit('/', 1)[-1]]
        assert {'examined', 'candidate_id'}.isdisjoint(item_schema['properties'])
        assert [candidate['candidate_id'] for candidate in payload['prior_candidates']] == ['P1', 'P2', 'P3']
        reason = '原文未确认交接人。'
        negative = dict(disposition='insufficient', reason=reason, counterevidence=[])
        action = dict(negative, option_id='P1.4')
        reply = response(status, {'P1': action, 'P2': dict(negative, option_id='P2.2'), 'P3': negative}, additional=[new])
        schema_validator = Draft202012Validator(schema)
        assert schema_validator.is_valid(reply)
        if len(sent) == 2:
            if malformed == 'empty_chain':
                assert payload['repair_hint'] == {'kind': 'status_evidence_mismatch', 'status': 'covered', 'evidence_count': 0}
                assert '选出充分的逐字证据链' in prompt and '返回 uncovered' in prompt
            elif malformed == 'evidence':
                assert payload['repair_hint'] == {'kind': 'uncovered_with_evidence'}
            else:
                assert payload['repair_hint'] == {'kind': 'check_prior_groups', 'candidate_ids': ['P1', 'P2', 'P3']}
        if len(sent) == 1 or not corrected:
            if malformed == 'omitted':
                del reply['old_checks'][0]
            elif malformed == 'null':
                reply['old_checks'][0]['option_id'] = None
            elif malformed == 'cross_group':
                reply['old_checks'][0]['option_id'] = 'P2.2'
            elif malformed == 'empty_chain':
                reply['additional_evidence'] = []
            elif malformed == 'non_equipment_criteria':
                reply['criteria'] = [dict(criterion='inspection', evidence=[new])]
            elif malformed == 'legacy_dict':
                reply['old_checks'] = {'P1': action}
            else:
                reply['additional_evidence'] = [new]
        return httpx.Response(200, json={'id': 'test', 'model': 'test-model', 'choices': [
            {'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': json.dumps(reply)}}]})

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='test-model',
                        model_api_key='test-key', v07_model_structure='json_mode')
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    model.method = 'json_mode'

    class JsonMode(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            self.calls.append((key, payload))
            return model(key, prompt, payload, schema, timeout=3, output_tokens=2048, **kwargs)

    runtime = JsonMode(None)
    try:
        if corrected:
            result = reconcile(runtime, rules, parts, prior, final, findings=findings)
            assert result['rules'][0]['point_results'][1]['status'] == status
            assert result['rules'][0]['evidence'] == (others + [new] if status == 'covered' else others)
            audit, = runtime.artifacts.values()
            assert audit['old_checks'] == [check(q, '原文未确认交接人。') for q in (old, other_old, unique)]
        else:
            with pytest.raises((ExecutionError, ReviewError)) as error:
                reconcile(runtime, rules, parts, prior, final, findings=findings)
            assert error.value.code == 'MODEL_INVALID_OUTPUT'
            assert not runtime.artifacts
    finally:
        model.close()
    assert len(sent) == 2
    assert all(item['response_format'] == {'type': 'json_object'} for item in sent)


@pytest.mark.parametrize('passage', [None, '手表已核对。装具上机。'])
def test_shared_candidate_selector_resolves_second_option_or_literal_expansion(passage):
    rules = [rule('r', ['相邻', '目标'])]
    parts = [segment(1, '证照在手。手表已核对。装具上机。'), segment(2, '独立证据。')]
    sibling, selected = [ref(parts[0], text) for text in ('证照在手。', '手表已核对。')]
    unique = ref(parts[1])
    prior = wire(rules, 'main', 2, {'相邻': [sibling], '目标': [selected, unique]})
    final = wire(rules, 'final', 2, {'相邻': [sibling]})
    expected = selected if passage is None else ref(parts[0], passage)

    def adjudicate(payload):
        shared, unshared = payload['prior_candidates']
        assert shared['quote_options'] == [dict(candidate_id='P1.1', quote=sibling['quote']),
                                          dict(candidate_id='P1.2', quote=selected['quote'])]
        selected_action = dict(option_id='P1.2', disposition='supports', reason='原话确认目标。', counterevidence=[])
        if passage is not None:
            selected_action['passage'] = passage
        other = dict(disposition='supports', reason='独立原话确认目标。', counterevidence=[])
        return response('covered', {shared['candidate_id']: selected_action, unshared['candidate_id']: other})

    runtime = ModelDouble(adjudicate)
    result = reconcile(runtime, rules, parts, prior, final, findings=[finding('相邻', [sibling]), finding('目标')])
    assert result['rules'][0]['evidence'] == [sibling, expected, unique]
    assert len(runtime.calls) == 1
    audit, = runtime.artifacts.values()
    assert audit['old_checks'] == [check(expected, '原话确认目标。', 'supports'),
                                   check(unique, '独立原话确认目标。', 'supports')]


def test_supported_old_passage_is_included_in_supplement_chain():
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '已和地服确认。'), segment(1, '移交轮椅。', phase='supplement')]
    a, b = map(ref, parts)
    prior = wire(rules, 'main', 1, {'交接': [a]})
    final = wire(rules, 'final', 1, {'交接': [b]})
    rt = ModelDouble(lambda p: decision(p, [check(a, '主会仍有效。', 'supports')], [b]))
    assert reconcile(rt, rules, parts, prior, final)['rules'][0]['evidence'] == [b, a]
    assert len(rt.calls) == 1


def test_final_owned_counter_is_preserved_when_scans_omitted_it():
    rules = [rule('r', ['交接'])]
    parts = [segment(i, f'转写{i}') for i in range(1, 9)]
    parts[0]['text'], parts[-1]['text'] = '已完成交接。', '更正，交接取消。'
    a, b = ref(parts[0]), ref(parts[-1])
    prior = wire(rules, 'main', 8, {'交接': [a]})
    final = wire(rules, 'final', 8, {'交接': [a]})
    rt = ModelDouble(lambda p: decision(p, [check(a, '后文明示取消。', 'superseded', [b])]))
    result = reconcile(rt, rules, parts, prior, final, findings=[finding('交接', [a], [b])])
    assert result['coverage_rate'] == 0 and len(rt.calls) == 1


def test_two_positive_points_collapse_to_one_shared_quote_must_reread_both_owners():
    rules = [rule('r', ['装具', '证照'])]
    parts = [segment(1, 'GEAR CHECK. CERT OK.')]
    a, b = [ref(parts[0], text) for text in ('GEAR CHECK.', 'CERT OK.')]
    prior = wire(rules, 'main', 1, {'装具': [a], '证照': [b]})
    final = wire(rules, 'final', 1, {'装具': [b], '证照': [b]})

    def reply(p):
        name = p['rules'][0]['recognitionPoints'][0]['name']
        q = a if name == '装具' else b
        return decision(p, [check(q, '对应本点的明确确认。', 'supports')], [q])

    rt = ModelDouble(reply)
    result = reconcile(rt, rules, parts, prior, final, findings=[finding('装具', [b]), finding('证照', [b])])
    assert result['rules'][0]['evidence'] == [a, b] and len(rt.calls) == 2


@pytest.mark.parametrize('rid,name', [('custom', '人的因素'), ('custom', '飞行装具检查'), ('sop-base-01', '飞行装具检查')])
def test_custom_rule_same_name_does_not_inherit_frozen_semantics(rid, name):
    rules, parts = [rule(rid, [name])], [segment(1, '自定义核对已完成。')]
    a = ref(parts[0])
    prior = wire(rules, 'main', 1, {name: [a]})
    final = wire(rules, 'final', 1, {})

    class Custom(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            assert 'sop-base-07' not in prompt and 'inspection' not in prompt
            return super().call(key, prompt, payload, schema, **kwargs)

    rt = Custom(lambda p: decision(p, [check(a, '满足自定义规则。', 'supports')], [a]))
    assert reconcile(rt, rules, parts, prior, final)['coverage_rate'] == 1


def test_budgeted_main_windows_cover_full_transcript_before_cross_window_chain_decision():
    rules = [rule('r', ['交接'])]
    parts = [segment(i, f'主会{i}') for i in range(1, 12)] + [segment(1, '新增', phase='supplement')]
    a, b, c, sup = [ref(parts[i]) for i in (0, 6, 10, 11)]
    prior = wire(rules, 'main', 11, {'交接': [a]})
    final = wire(rules, 'final', 1, {'交接': [sup]})
    visited = set()

    def reply(p):
        if p['operation'] == 'final_main_search':
            seqs = {s['seq'] for s in p['segments']}
            visited.update(seqs)
            hints = [q for q in (b, c) if q['seq'] in seqs]
            return {'points': [search_finding(p, '交接', hints, status='needs_context' if hints else 'uncovered')]}
        assert visited == set(range(1, 12))
        return decision(p, [check(a, '旧句没有交接安排。')], [b, c])

    rt = ModelDouble(reply, budget=lambda p: p['operation'] != 'final_main_search' or len(p['segments']) <= 5)
    assert reconcile(rt, rules, parts, prior, final)['rules'][0]['evidence'] == [b, c]
    assert len(rt.calls) == 4


@pytest.mark.parametrize('should_cover', [True, False])
def test_independent_scan_positive_lost_at_reread_is_adjudicated_without_stage_positive(should_cover):
    rules = [frozen_rule('sop-base-07', '人的因素')]
    parts = [segment(1, '本班轮椅旅客。' if should_cover else '餐食保温。'),
             segment(2, '乘务长与地服逐人交接。' if should_cover else '餐柜检查完成。')]
    a, b = map(ref, parts)
    prior = wire(rules, 'main', 2, {})
    final = wire(rules, 'final', 2, {})
    why = '明确本班旅客类别及针对性交接。' if should_cover else '所引两段都是餐食，没有旅客及交接信息。'
    checks = [check(q, why, 'supports' if should_cover else 'insufficient') for q in (a, b)]
    def adjudicate(p):
        assert p['operation'] == 'final_evidence_reread' and p['conflict_source'] == 'final_positive_scan'
        return decision(p, checks, [a, b] if should_cover else [], why=why)
    rt = ModelDouble(adjudicate)
    candidate = {**finding('人的因素', [a, b]), 'rule_id': 'sop-base-07'}
    result = reconcile(rt, rules, parts, prior, final, candidates=[candidate])
    assert result['coverage_rate'] == int(should_cover) and len(rt.calls) == 1
    assert next(iter(rt.artifacts.values()))['conflict_source'] == 'final_positive_scan'
    assert reconcile(rt, rules, parts, prior, final, candidates=[{**candidate, 'status': 'needs_context'}]) == final
    assert len(rt.calls) == 1


@pytest.mark.parametrize('bad_quote,status', [('.', 'uncovered'), ('Inspection', 'uncovered'), ('Inspection completed.', 'uncovered'),
                                         ('Inspection completed.', 'covered')])
def test_unique_old_passage_cannot_be_revoked_with_fragments_or_simultaneously_used(bad_quote, status):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules, parts = [rule('r', ['检查'])], [segment(1, 'Inspection completed.')]
    a = ref(parts[0])
    prior, final = wire(rules, 'main', 1, {'检查': [a]}), wire(rules, 'final', 1, {})
    action = dict(passage=bad_quote, disposition='insufficient', reason='cannot locate', counterevidence=[])
    rt = ModelDouble(lambda p: response(status, {'P1': action}, additional=[a]))
    with pytest.raises(ReviewError):
        reconcile(rt, rules, parts, prior, final)
    assert len(rt.calls) == 2
