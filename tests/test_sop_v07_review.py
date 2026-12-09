from copy import deepcopy

import pytest


def segment(seq, text, *, phase='main', **fields):
    return dict(phase=phase, segment_id=f'{phase}-{seq}', seq=seq, text=text,
                speaker_id=None, **fields)


def test_shared_windows_keep_two_ordered_overlaps():
    from preflight_ai.modules.sop_review.v07_windows import transcript_windows

    segments = [segment(i, f'原文{i}') for i in range(1, 8)]
    windows = transcript_windows(segments, lambda window: len(window) <= 4)

    assert [[part['seq'] for part in window] for window in windows] == [
        [1, 2, 3, 4], [3, 4, 5, 6], [5, 6, 7],
    ]


def test_shared_windows_keep_every_character_of_an_overlong_segment():
    from preflight_ai.modules.sop_review.v07_windows import transcript_windows

    text = '开头 〇，中间还有大段话。结尾\n '
    segments = [segment(1, '甲'), segment(2, text), segment(3, '乙')]
    fits = lambda window: sum(len(part['text']) + 1 for part in window) <= 10
    windows = transcript_windows(segments, fits)

    assert all(fits(window) for window in windows)
    assert all(left[-2:] == right[:2] for left, right in zip(windows, windows[1:]))
    parts = {part['source_start']: part for window in windows for part in window
             if part['segment_id'] == 'main-2'}
    offset = 0
    for start, part in sorted(parts.items()):
        assert (part['phase'], part['seq'], start) == ('main', 2, offset)
        end = part['source_end']
        assert part['text'] == text[start:end]
        offset = end
    assert offset == len(text)


def test_shared_windows_reject_insufficient_overlap_budget():
    from preflight_ai.modules.sop_review.v07_windows import transcript_windows

    with pytest.raises(ValueError):
        transcript_windows([segment(i, '甲') for i in range(1, 4)],
                           lambda window: len(window) < 3)


def test_shared_evidence_checks_full_address_and_exact_unmodified_quote():
    from preflight_ai.modules.sop_review.v07_review import evidence_for

    segments = [segment(1, '已核对，时间没变。', audio_start_ms=100, audio_end_ms=200),
                {**segment(1, '第二次确认', phase='supplement'), 'speaker_id': 'internal'}]
    assert evidence_for(segments, 'main', 'main-1', 1, '核对，时间') == {
        'phase': 'main', 'segment_id': 'main-1', 'seq': 1,
        'quote': '核对，时间', 'audio_start_ms': 100, 'audio_end_ms': 200,
    }
    assert evidence_for(segments, 'supplement', 'supplement-1', 1, '第二次确认') == {
        'phase': 'supplement', 'segment_id': 'supplement-1', 'seq': 1, 'quote': '第二次确认',
    }
    for address in [('supplement', 'main-1', 1, '核对'), ('main', 'main-1', 2, '核对'),
                    ('main', 'main-1', 1, '核对时间'), ('main', 'main-1', 1, '  ')]:
        with pytest.raises(ValueError):
            evidence_for(segments, *address)


class ModelDouble:
    def __init__(self, answer, *, budget=lambda payload: True):
        self.answer = answer
        self.budget = budget
        self.calls = []
        self.capabilities = []
        self.artifacts = {}

    def fits(self, prompt, payload, schema):
        return self.budget(payload)

    def call(self, key, prompt, payload, schema, **kwargs):
        assert self.fits(prompt, payload, schema)
        self.calls.append((key, payload))
        self.capabilities.append(kwargs.get('capability'))
        return schema.model_validate(self.answer(payload))

    def memo(self, key, compute):
        if key not in self.artifacts:
            self.artifacts[key] = compute()
        return self.artifacts[key]

    def run_graph(self, name, builder, initial):
        return builder.compile().invoke(initial)


def rule(rule_id, points, *, mode='any', stage='协作确认', category=None):
    out = {'id': rule_id, 'name': f'规则 {rule_id}', 'sopStage': stage,
           'riskLevel': '中', 'coverageMode': mode, 'recognitionPrompt': '判定实际确认。',
           'recognitionPoints': [{'name': name, 'description': f'确认{name}。'} for name in points]}
    if category is not None:
        out['itemCategory'] = category
    return out


def ref(part, quote=None):
    return {'phase': part['phase'], 'segment_id': part['segment_id'], 'seq': part['seq'],
            'quote': part['text'] if quote is None else quote}


def answer_each(payload, finding):
    return {'points': [dict(point_code=point.get('point_code', point['name']), **finding(point['name']))
                       for rule in payload['rules'] for point in rule['recognitionPoints']]}


def judgment(evidence=(), *, status=None, counterevidence=(), explanation='合成判断'):
    return {'status': status or ('covered' if evidence else 'uncovered'),
            'explanation': explanation, 'evidence': list(evidence), 'counterevidence': list(counterevidence)}


def sent_segment_count(payload):
    if 'segments' in payload:
        return len(payload['segments'])
    return sum(len(scope['segments']) for scope in payload['point_context'])


def literal_match(payload):
    scopes = {(scope['rule_id'], scope['point_name']): scope['segments']
              for scope in payload.get('point_context', []) if 'segments' in scope}
    rows = []
    for rule in payload['rules']:
        for point in rule['recognitionPoints']:
            name = point['name']
            parts = scopes.get((rule['id'], name), payload.get('segments', []))
            refs = [ref(part, name) for part in parts if name in part['text']]
            rows.append(dict(point_code=point.get('point_code', name), **judgment(refs)))
    return {'points': rows}


def test_increment_skips_covered_any_rule_and_sends_only_missing_all_points():
    from preflight_ai.modules.sop_review.v07_review import review

    any_rules = [rule('r', ['装备', '清单'], mode='any')]
    segments = [segment(1, '装备已确认'), segment(2, '清单已确认')]
    earlier_any = review(runtime=ModelDouble(literal_match), rules=any_rules, segments=segments[:1],
                         phase='main', through_seq=1, phase_final=False)
    assert earlier_any['covered_rule_count'] == 1
    assert earlier_any['rules'][0]['missing_points'] == ['清单']

    any_runtime = ModelDouble(literal_match)
    any_result = review(runtime=any_runtime, rules=any_rules, segments=segments, phase='main',
                        through_seq=2, reviewed_seq=1, previous=earlier_any)
    assert any_runtime.calls == []
    assert any_result['coverage_rate'] == 1.0
    assert any_result['phase_final'] is True

    all_rules = [rule('r', ['装备', '清单'], mode='all')]
    earlier_all = review(runtime=ModelDouble(literal_match), rules=all_rules, segments=segments[:1],
                         phase='main', through_seq=1, phase_final=False)
    runtime = ModelDouble(literal_match)
    result = review(runtime=runtime, rules=all_rules, segments=segments, phase='main',
                    through_seq=2, reviewed_seq=1, previous=earlier_all)

    assert [point['evidence_segment_ids'] for point in result['rules'][0]['point_results']] == [
        ['main-1'], ['main-2'],
    ]
    assert result['rules'][0]['missing_points'] == []
    assert result['phase_final'] is True
    assert result['coverage_rate'] == 1.0
    payload = runtime.calls[0][1]
    assert list(payload.keys()).index('segments') < list(payload.keys()).index('rules')
    assert [(p['name'], p['description']) for p in payload['rules'][0]['recognitionPoints']] == [('清单', '确认清单。')]
    assert [part['seq'] for part in payload['segments']] == [1, 2]
    assert all('context' not in part for part in payload['segments'])
    assert payload['reviewed_through_seq'] == 1


def test_supplement_combines_partial_all_and_leaves_main_only_discovery_for_final():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('done', ['装备', '分工']), rule('duties', ['核对', '清单'], mode='all'),
             rule('missed', ['清单主会'])]
    main_segments = [segment(1, '装备、核对、清单主会待定位')]
    supp_segments = [segment(1, '确认清单和分工', phase='supplement')]

    def main_answer(payload):
        return answer_each(payload, lambda name: judgment([ref(main_segments[0], name)] if name in ('装备', '核对') else []))

    baseline = review(runtime=ModelDouble(main_answer), rules=rules, segments=main_segments,
                      phase='main', through_seq=1)

    def supplement_answer(payload):
        assert all(part['phase'] == 'supplement' for part in payload['segments'])
        available = {'清单': [ref(supp_segments[0], '清单')], '清单主会': []}
        assert {point['name'] for item in payload['rules'] for point in item['recognitionPoints']} <= set(available)
        return answer_each(payload, lambda name: judgment(available[name]))

    result = review(runtime=ModelDouble(supplement_answer), rules=rules, segments=supp_segments,
                    phase='supplement', through_seq=1, main_baseline=baseline, phase_final=False)

    assert (result['phase_scope'], result['through_seq'], result['phase_final']) == ('main_and_supplement', 1, False)
    assert [(row['rule_id'], row['covered_by'], row['missing_points']) for row in result['rules']] == [
        ('done', 'main', ['分工']), ('duties', 'supplement', []), ('missed', None, ['清单主会']),
    ]
    assert result['rules'][1]['point_results'][0]['evidence_segment_ids'] == ['main-1']
    assert 'coverage_rate' not in result
    assert result['omitted_rule_ids'] == ['missed']


def test_final_rejudges_all_points_and_prefers_independently_sufficient_main_support():
    from preflight_ai.modules.sop_review.v07_review import review

    segments = [segment(1, '装备已确认'), segment(2, '没有分工决定'),
                segment(1, '清单已确认', phase='supplement')]
    rules = [rule('priority', ['装备', '清单']), rule('obsolete', ['分工'])]
    runtime = ModelDouble(lambda payload: answer_each(payload, lambda name: judgment(
        [ref(segments[0], '装备')] if name == '装备' else [ref(segments[2], '清单')] if name == '清单' else []
    )))

    result = review(runtime=runtime, rules=rules, segments=segments, phase='final',
                    through_seq=1, previous={'invalid': True}, main_baseline={'invalid': True})

    assert (result['phase_scope'], result['through_seq']) == ('final', 1)
    assert [row['covered_by'] for row in result['rules']] == ['main', None]
    assert result['rules'][0]['point_results'][1]['evidence_segment_ids'] == ['supplement-1']
    assert result['omitted_rule_ids'] == ['obsolete']


def test_structural_omissions_and_nonliteral_evidence_fail_before_model_work_can_be_reused():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    segments = [segment(1, '装备，已确认')]
    rules = [rule('r', ['装备'])]
    for answer, code in [
        (lambda payload: {'points': []}, 'MODEL_INVALID_OUTPUT'),
        (lambda payload: answer_each(payload, lambda name: judgment([ref(segments[0], '装备已确认')])),
         'INVALID_EVIDENCE'),
    ]:
        runtime = ModelDouble(answer)
        with pytest.raises(ReviewError) as failure:
            review(runtime=runtime, rules=rules, segments=segments, phase='main', through_seq=1)
        assert (failure.value.code, failure.value.retryable) == (code, True)
        assert runtime.artifacts == {}


def test_incomplete_group_is_rechecked_without_assuming_omitted_points_are_uncovered():
    from preflight_ai.modules.sop_review.v07_review import review

    def answer(payload):
        result = literal_match(payload)
        if len(result['points']) > 1:
            result['points'].pop()
        return result

    result = review(runtime=ModelDouble(answer), rules=[rule('r', ['装备', '清单'], mode='all')],
                    segments=[segment(1, '装备和清单已确认')], phase='main', through_seq=1)

    assert result['coverage_rate'] == 1
    assert [point['evidence_segment_ids'] for point in result['rules'][0]['point_results']] == [
        ['main-1'], ['main-1'],
    ]


@pytest.mark.parametrize('bad_finding', ['missing_locator', 'nonliteral_quote'])
def test_invalid_point_citation_is_reread_in_the_same_window(bad_finding):
    from preflight_ai.modules.sop_review.v07_review import review

    original = segment(1, '装备和清单，已确认')

    def answer(payload):
        if payload['operation'] == 'reread':
            return literal_match(payload)
        faulty = (judgment(status='needs_context') if bad_finding == 'missing_locator'
                  else judgment([ref(original, '清单已确认')]))
        return answer_each(payload, lambda name: faulty if name == '清单' else judgment([ref(original, name)]))

    result = review(runtime=ModelDouble(answer), rules=[rule('r', ['装备', '清单'], mode='all')],
                    segments=[original], phase='main', through_seq=1)

    assert result['coverage_rate'] == 1
    assert [evidence['quote'] for evidence in result['rules'][0]['evidence']] == ['装备', '清单']


def test_gap_in_locked_segments_fails_before_calling_model():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    runtime = ModelDouble(literal_match)
    with pytest.raises(ReviewError) as failure:
        review(runtime=runtime, rules=[rule('r', ['装备'])], segments=[segment(2, '装备')],
               phase='main', through_seq=2)
    assert (failure.value.code, failure.value.retryable) == ('INVALID_REVIEW_INPUT', False)
    assert runtime.calls == []


def test_same_cursor_phase_end_and_empty_candidate_work_skip_model_calls():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备'])]
    first_segments = [segment(1, '装备已确认')]
    previous = review(runtime=ModelDouble(literal_match), rules=rules, segments=first_segments,
                      phase='main', through_seq=1, phase_final=False)
    runtime = ModelDouble(literal_match)

    ended = review(runtime=runtime, rules=rules, segments=first_segments, phase='main',
                   through_seq=1, reviewed_seq=1, previous=previous)
    assert ended == {**previous, 'phase_final': True, 'coverage_rate': 1.0}

    result = review(runtime=runtime, rules=rules, segments=first_segments + [segment(2, '继续下一个议题')],
                    phase='main', through_seq=2, reviewed_seq=1, previous=previous)
    assert result['rules'] == previous['rules']
    assert result['through_seq'] == 2
    assert runtime.calls == []


def test_v08_main_seal_rereads_points_separately_when_combined_context_exceeds_budget():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备', '资料'], mode='all')]
    segments = [segment(i, text) for i, text in enumerate([
        '装备是否完毕？', '设备议题过渡', '装备均已清点。', '换到资料议题。', '资料是否齐备？',
        '资料议题过渡', '资料缺一份，尚未齐备。',
    ], 1)]
    by_point = {'装备': {1, 3}, '资料': {5, 7}}

    def answer(payload):
        def finding(name):
            anchors = [ref(part) for part in payload['segments'] if part['seq'] in by_point[name]]
            if payload['operation'] == 'scan':
                return judgment(anchors, status='needs_context' if anchors else 'uncovered')
            assert {part['seq'] for part in anchors} == by_point[name]
            return judgment(anchors if name == '装备' else [])
        return answer_each(payload, finding)

    runtime = ModelDouble(answer, budget=lambda value: sent_segment_count(value) <= 3)
    result = review(runtime=runtime, rules=rules, segments=segments, phase='main', through_seq=7,
                    phase_final=True, phase_seal=True)
    reads = [payload for _, payload in runtime.calls if payload['operation'] == 'reread']
    assert len(reads) == 2
    assert {row['point_name'] for row in result['rules'][0]['point_results'] if row['status'] == 'covered'} == {'装备'}
    assert result['rules'][0]['missing_points'] == ['资料']
    assert [item['seq'] for item in result['rules'][0]['evidence']] == [1, 3]


@pytest.mark.parametrize('always_invalid', [False, True])
def test_v08_main_closeout_retries_one_malformed_single_point_readback(always_invalid):
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    attempts = 0

    def answer(payload):
        nonlocal attempts
        anchor = [ref(payload['segments'][0])]
        if payload['operation'] == 'scan':
            return answer_each(payload, lambda _: judgment(anchor, status='needs_context'))
        attempts += 1
        if attempts == 1 or always_invalid:
            return answer_each(payload, lambda _: judgment(anchor, status='invalid-status'))
        assert len(payload['segments']) == 2
        return answer_each(payload, lambda _: judgment([ref(payload['segments'][1])]))

    kwargs = dict(runtime=ModelDouble(answer), rules=[rule('r', ['装备'])], phase='main',
                  segments=[segment(1, '装备是否完毕？'), segment(2, '装备已经清点。')],
                  through_seq=2, phase_final=True, phase_seal=True)
    if always_invalid:
        with pytest.raises(ReviewError) as failure:
            review(**kwargs)
        assert failure.value.code == 'MODEL_INVALID_OUTPUT'
        assert attempts == 4
    else:
        result = review(**kwargs)
        assert result['rules'][0]['status'] == 'covered'
        assert [item['seq'] for item in result['rules'][0]['evidence']] == [2]
        assert attempts == 2


def test_budgeted_stage_subgroups_scan_every_window_and_read_distant_answer():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r1', ['装备']), rule('r2', ['资料']), rule('r3', ['简报'], stage='风险')]
    segments = [segment(i, text) for i, text in enumerate([
        '装备是否完成？', '议题甲', '议题乙', '议题丙', '议题丁', '议题戊', '全部检查通过。',
    ], 1)]

    def answer(payload):
        def finding(name):
            parts = payload['segments']
            if name != '装备':
                return judgment()
            anchors = [ref(part) for part in parts if part['seq'] in (1, 7)]
            if payload['operation'] == 'reread':
                assert [item['seq'] for item in anchors] == [1, 7]
                return judgment(anchors)
            return judgment(anchors, status='needs_context' if anchors else 'uncovered')
        return answer_each(payload, finding)

    runtime = ModelDouble(answer, budget=lambda payload: len(payload['rules']) == 1
                          and len(payload['segments']) <= 3)
    result = review(runtime=runtime, rules=rules, segments=segments, phase='main', through_seq=7)

    assert result['rules'][0]['point_results'][0]['evidence_segment_ids'] == ['main-1', 'main-7']
    assert result['omitted_rule_ids'] == ['r2', 'r3']
    for rule_id in ['r1', 'r2', 'r3']:
        windows = [[part['seq'] for part in payload['segments']]
                   for _, payload in runtime.calls if payload['operation'] == 'scan'
                   and payload['rules'][0]['id'] == rule_id]
        assert sorted(windows) == [[i, i + 1, i + 2] for i in range(1, 6)]
    assert sum(payload['operation'] == 'reread' for _, payload in runtime.calls) == 1


def test_conflicting_window_evidence_is_reread_before_returning_uncovered():
    from preflight_ai.modules.sop_review.v07_review import review

    segments = [segment(i, text) for i, text in enumerate([
        '装备已检查完毕。', '议题甲', '议题乙', '另一成员说装备未经检查。',
    ], 1)]

    def answer(payload):
        positive = [ref(part) for part in payload['segments'] if part['seq'] == 1]
        negative = [ref(part) for part in payload['segments'] if part['seq'] == 4]
        if payload['operation'] == 'reread':
            assert positive and negative
            return answer_each(payload, lambda _: judgment(
                counterevidence=negative, explanation='两侧原话冲突且无法消解。'))
        return answer_each(payload, lambda _: judgment(positive, counterevidence=negative))

    runtime = ModelDouble(answer, budget=lambda payload: len(payload['segments']) <= 3)
    result = review(runtime=runtime, rules=[rule('r', ['装备'])], segments=segments,
                    phase='final', through_seq=4)
    assert result['omitted_rule_ids'] == ['r']
    assert result['rules'][0]['explanation'] == '两侧原话冲突且无法消解。'
    assert result['rules'][0]['point_results'][0]['evidence_segment_ids'] == []


def test_live_review_is_strictly_monotonic_and_defers_contradictions_to_final():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备', '资料'], mode='all')]
    old = [segment(1, '装备已确认。'), segment(2, '资料已确认。')]
    newer = segment(3, '更正：装备先前并未确认。')
    previous = review(runtime=ModelDouble(literal_match), rules=rules, segments=old,
                      phase='main', through_seq=2, phase_final=False)

    # Live/phase reviews are strictly monotonic: already covered points are never revoked mid-meeting.
    live_runtime = ModelDouble(literal_match)
    live_result = review(runtime=live_runtime, rules=rules, segments=[*old, newer], phase='main', through_seq=3,
                         reviewed_seq=2, previous=previous, phase_final=False)
    assert live_runtime.calls == []
    assert live_result['rules'][0]['status'] == 'covered'
    assert live_result['rules'][0]['missing_points'] == []

    # Contradiction/correction adjudication happens in the independent full final review.
    def final_answer(payload):
        if payload['operation'] == 'reread':
            return answer_each(payload, lambda name: judgment(
                counterevidence=[ref(newer)], explanation='后文明确更正装备状态。',
            ) if name == '装备' else judgment([ref(old[1], '资料')]))
        return answer_each(payload, lambda name: judgment(
            [ref(old[0], '装备')], counterevidence=[ref(newer)],
        ) if name == '装备' else judgment([ref(old[1], '资料')]))

    final_runtime = ModelDouble(final_answer)
    final_result = review(runtime=final_runtime, rules=rules, segments=[*old, newer], phase='final', through_seq=3)
    assert [payload['operation'] for _, payload in final_runtime.calls] == ['scan', 'reread']
    assert final_result['rules'][0]['missing_points'] == ['装备']
    assert '后文明确更正装备状态' in final_result['rules'][0]['explanation']
    assert final_result['rules'][0]['evidence'] == [ref(old[1], '资料')]


def test_replay_reuses_only_validated_work_and_does_not_call_the_model_again():
    from preflight_ai.modules.sop_review.v07_review import review

    runtime = ModelDouble(literal_match)
    request = dict(runtime=runtime, rules=[rule('r', ['装备'])], segments=[segment(1, '装备已确认。')],
                   phase='main', through_seq=1)
    first = review(**request)
    assert runtime.calls
    runtime.calls.clear()
    assert review(**request) == first
    assert runtime.calls == []


def test_missing_window_artifact_stops_review_even_if_siblings_succeed():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    segments = [segment(i, f'装备信息{i}已确认。') for i in range(1, 5)]
    runtime = ModelDouble(lambda payload: literal_match(payload) if payload['segments'][0]['seq'] == 1
                          else {'points': []}, budget=lambda payload: len(payload['segments']) == 3)
    with pytest.raises(ReviewError) as failure:
        review(runtime=runtime, rules=[rule('r', ['装备'])], segments=segments, phase='main', through_seq=4)
    assert failure.value.code == 'MODEL_INVALID_OUTPUT'
    assert sorted(payload['segments'][0]['seq'] for _, payload in runtime.calls) == [1, 2, 2, 2, 2]
    assert len(runtime.artifacts) == 1


@pytest.mark.parametrize('tamper', [
    lambda result: result.update(coverage_rate=0),
    lambda result: result.update(covered_rule_count=True),
    lambda result: result['rules'][0].update(covered_by='supplement'),
    lambda result: result['rules'][0]['evidence'].append(ref(segment(2, '另一条证据'))),
])
def test_same_cursor_reuse_validates_the_entire_previous_coverage(tamper):
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    request = dict(rules=[rule('r', ['装备'])], phase='main', through_seq=2,
                   segments=[segment(1, '装备确认'), segment(2, '另一条证据')])
    previous = review(runtime=ModelDouble(literal_match), **request)
    invalid = deepcopy(previous)
    tamper(invalid)
    runtime = ModelDouble(literal_match)

    with pytest.raises(ReviewError) as failure:
        review(runtime=runtime, previous=invalid, reviewed_seq=2, **request)
    assert (failure.value.code, failure.value.retryable) == ('INVALID_REVIEW_INPUT', False)
    assert not runtime.calls


def test_current_rule_explanation_does_not_repeat_an_obsolete_omission():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备', '清单'], mode='all')]
    before = segment(1, '装备确认')
    after = segment(2, '清单确认')
    previous = review(runtime=ModelDouble(lambda payload: answer_each(payload, lambda name: judgment(
        [ref(before)] if name == '装备' else [], explanation='已确认装备' if name == '装备' else '清单缺失'))),
        rules=rules, segments=[before], phase='main', through_seq=1, phase_final=False)
    result = review(runtime=ModelDouble(lambda payload: answer_each(payload, lambda _: judgment(
        [ref(after)], explanation='已确认清单'))), rules=rules, segments=[before, after], phase='main',
        through_seq=2, reviewed_seq=1, previous=previous)

    assert '清单缺失' not in result['rules'][0]['explanation']
    assert '已确认清单' in result['rules'][0]['explanation']
    assert result['rules'][0]['status'] == 'covered'


def test_rule_groups_split_before_fragmenting_ordinary_originals():
    from preflight_ai.modules.sop_review.v07_review import review

    segments = [segment(i, '字词句') for i in range(1, 5)]
    runtime = ModelDouble(literal_match, budget=lambda payload: 6 * len(payload['rules'])
                          + sum(len(part['text']) for part in payload['segments']) <= 15)
    result = review(runtime=runtime, rules=[rule('r1', ['装备']), rule('r2', ['清单'])],
                    segments=segments, phase='main', through_seq=4)
    assert result['omitted_rule_ids'] == ['r1', 'r2']
    assert all(len(payload['rules']) == 1 for _, payload in runtime.calls)
    assert all(part['text'] == '字词句' for _, payload in runtime.calls for part in payload['segments'])


def test_same_stage_rereads_resolve_each_point_in_one_shared_call_and_skip_clean_final():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r1', ['装备']), rule('r2', ['清单'])]
    segments = [segment(i, text) for i, text in enumerate([
        '装备已确认。', '装备议题结束。', '议题甲', '议题乙', '待核对清单。', '清单已确认。',
    ], 1)]
    anchors = {'装备': ref(segments[0]), '清单': ref(segments[-1])}

    def answer(payload):
        if payload['operation'] == 'scan':
            return answer_each(payload, lambda name: judgment([anchors[name]], status='needs_context'))
        return answer_each(payload, lambda name: judgment([anchors[name]])
                           if name == '装备' else judgment(explanation='清单仍有疑问。'))

    runtime = ModelDouble(answer)
    result = review(runtime=runtime, rules=rules, segments=segments, phase='final', through_seq=6)

    assert [row['point_results'][0]['evidence_segment_ids'] for row in result['rules']] == [['main-1'], []]
    assert [call['operation'] for _, call in runtime.calls] == ['scan', 'reread']
    payload = runtime.calls[-1][1]
    assert 'segments' not in payload
    assert [(item['rule_id'], item['point_name'], [p['seq'] for p in item['segments']]) for item in payload['point_context']] == [
        ('r1', '装备', [1, 2]),
        ('r2', '清单', [5, 6]),
    ]

    clean_runtime = ModelDouble(lambda payload: answer_each(payload, lambda name: judgment([anchors[name]])))
    clean_result = review(runtime=clean_runtime, rules=rules, segments=segments, phase='final', through_seq=6)
    assert [call['operation'] for _, call in clean_runtime.calls] == ['scan']
    assert clean_result['coverage_rate'] == 1.0


@pytest.mark.parametrize('field', ['evidence', 'counterevidence'])
@pytest.mark.parametrize('v08', [False, True])
def test_batched_reread_repairs_only_the_point_citing_another_points_context(field, v08):
    from preflight_ai.modules.sop_review.v07_review import review

    original = [segment(i, text) for i, text in enumerate([
        '装备已确认。', '议题甲', '议题乙', '议题丙', '清单已确认。',
    ], 1)]
    anchors = {'装备': ref(original[0]), '清单': ref(original[-1])}

    def answer(payload):
        if payload['operation'] == 'scan':
            return answer_each(payload, lambda name: judgment([anchors[name]], status='needs_context'))
        result = answer_each(payload, lambda name: judgment([anchors[name]]))
        if payload['operation'] == 'reread' and len(result['points']) == 2:
            result['points'][0][field] = [anchors['清单']]
        return result

    runtime = ModelDouble(answer)
    result = review(runtime=runtime, rules=[rule('r', list(anchors), mode='all')], segments=original,
                    phase='final', through_seq=5, phase_seal=v08)

    assert [point['evidence_segment_ids'] for point in result['rules'][0]['point_results']] == [
        ['main-1'], ['main-5'],
    ]
    _, batch, repair = [payload for _, payload in runtime.calls]
    assert len(batch['rules'][0]['recognitionPoints']) == 2
    assert [point['name'] for point in repair['rules'][0]['recognitionPoints']] == ['装备']
    assert [part['seq'] for part in repair['segments']] == [1, 2]


@pytest.mark.parametrize('v08', [False, True])
def test_oversized_reread_group_uses_fitting_subgroups_without_an_extra_model_call(v08):
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备', '清单', '分工', '资料'], mode='all')]

    def answer(payload):
        result = literal_match(payload)
        if payload['operation'] == 'scan':
            for row in result['points']:
                row['status'] = 'needs_context'
        return result

    runtime = ModelDouble(answer, budget=lambda payload: payload['operation'] != 'reread'
                          or len(payload['rules'][0]['recognitionPoints']) <= 2)
    result = review(runtime=runtime, rules=rules, segments=[segment(1, '确认装备、清单、分工、资料。')],
                    phase='final', through_seq=1, phase_seal=v08)

    assert result['coverage_rate'] == 1
    assert [[point['name'] for point in payload['rules'][0]['recognitionPoints']]
            for _, payload in runtime.calls if payload['operation'] == 'reread'] == [
        ['装备', '清单'], ['分工', '资料'],
    ]


@pytest.mark.parametrize('failure', ['duplicate', 'malformed', 'output_limit'])
@pytest.mark.parametrize('v08', [False, True])
def test_invalid_reread_group_is_bisected_without_losing_individual_judgments(failure, v08):
    from preflight_ai.modules.sop_review.v07_review import review
    from preflight_ai.platform.sop_v07_model import ExecutionError

    rules = [rule('r', ['装备', '清单', '分工', '资料'], mode='all')]

    def answer(payload):
        result = literal_match(payload)
        if payload['operation'] == 'scan':
            for row in result['points']:
                row['status'] = 'needs_context'
        elif payload['operation'] == 'reread' and len(result['points']) == 4:
            if failure == 'duplicate':
                result['points'][-1] = result['points'][0]
            elif failure == 'malformed':
                result['points'][0]['status'] = 'maybe'
            else:
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
        return result

    runtime = ModelDouble(answer)
    result = review(runtime=runtime, rules=rules, segments=[segment(1, '确认装备、清单、分工、资料。')],
                    phase='final', through_seq=1, phase_seal=v08)

    assert [item['quote'] for item in result['rules'][0]['evidence']] == ['装备', '清单', '分工', '资料']
    assert [len(payload['rules'][0]['recognitionPoints']) for _, payload in runtime.calls
            if payload['operation'] == 'reread'] == [4, 2, 2]


def test_malformed_original_segment_gets_a_stable_input_error():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    runtime = ModelDouble(literal_match)
    with pytest.raises(ReviewError) as failure:
        review(runtime=runtime, rules=[rule('r', ['装备'])], segments=[None], phase='main', through_seq=1)
    assert (failure.value.code, failure.value.retryable) == ('INVALID_REVIEW_INPUT', False)
    assert not runtime.calls


def test_single_point_structural_failure_never_sends_a_zero_point_request():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    runtime = ModelDouble(lambda payload: {'points': []})
    with pytest.raises(ReviewError) as failure:
        review(runtime=runtime, rules=[rule('r', ['装备'])], segments=[segment(1, '装备已确认')],
               phase='main', through_seq=1)

    assert failure.value.code == 'MODEL_INVALID_OUTPUT'
    assert len(runtime.calls) == 4
    assert all(rule['recognitionPoints'] for _, payload in runtime.calls for rule in payload['rules'])


def test_repair_budget_blocks_a_third_request_for_the_same_point():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, _findings, _scan_request

    current = segment(1, '装备已确认')
    rules = [rule('r', ['装备'])]
    prompt, payload = _scan_request('main', rules, [current], None, v08=False)
    index = {('main', 'main-1', 1): current}
    runtime = ModelDouble(literal_match)
    quota = {'attempted': set(), 'repair': set()}

    for key in ('quota:first', 'quota:repair1', 'quota:repair2', 'quota:repair3'):
        assert _findings(runtime, key, prompt, payload, index, v08=False,
                         quota=quota, quota_prefix='quota')['points']
    with pytest.raises(ReviewError) as failure:
        _findings(runtime, 'quota:fifth', prompt, payload, index, v08=False,
                  quota=quota, quota_prefix='quota')

    assert failure.value.code == 'MODEL_INVALID_OUTPUT'
    assert len(runtime.calls) == 4


def test_split_keeps_every_point_and_shares_one_repair_budget():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    sent = []

    def answer(payload):
        points = [(rule['id'], point['name']) for rule in payload['rules'] for point in rule['recognitionPoints']]
        sent.append(points)
        if len(sent) == 1 or points == [('r', '清单')]:
            return {'points': []}
        return literal_match(payload)

    with pytest.raises(ReviewError) as failure:
        review(runtime=ModelDouble(answer), rules=[rule('r', ['装备', '清单'], mode='all')],
               segments=[segment(1, '装备和清单已确认')], phase='main', through_seq=1)

    assert failure.value.code == 'MODEL_INVALID_OUTPUT'
    assert sent == [
        [('r', '装备'), ('r', '清单')],
        [('r', '装备')],
        [('r', '清单')],
        [('r', '清单')],
        [('r', '清单')],
        [('r', '清单')],
    ]


def test_dynamic_budget_packing_combines_multiple_stages_into_fewer_batches():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule(f'r{i}', [f'点{i}'], stage=f'阶段{i % 5}') for i in range(1, 14)]
    segments = [segment(1, '全部规则均已简要提及。')]
    rt_main_default = ModelDouble(literal_match)
    review(runtime=rt_main_default, rules=rules, segments=segments, phase='main', through_seq=1)
    assert len([p for _, p in rt_main_default.calls if p['operation'] == 'scan']) == 2
    assert all(sum(len(r['recognitionPoints']) for r in p['rules']) <= 8
               for _, p in rt_main_default.calls if p['operation'] == 'scan')

    rt_main_6 = ModelDouble(literal_match)
    review(runtime=rt_main_6, rules=rules, segments=segments, phase='main', through_seq=1, group_max_points=6)
    main_scans = [p for _, p in rt_main_6.calls if p['operation'] == 'scan']
    assert len(main_scans) == 3
    assert all(sum(len(r['recognitionPoints']) for r in p['rules']) <= 6 for p in main_scans)

    rt_final = ModelDouble(literal_match)
    review(runtime=rt_final, rules=rules, segments=segments, phase='final', through_seq=1)
    final_scans = [p for _, p in rt_final.calls if p['operation'] == 'scan']
    assert len(final_scans) == 2
    assert all(sum(len(r['recognitionPoints']) for r in p['rules']) <= 8 for p in final_scans)


def test_dynamic_item_category_grouping_packs_small_keeps_fitting_and_splits_oversized():
    from preflight_ai.modules.sop_review.v07_review import _pack_groups, review

    # Stage-first cohesion (falls back to itemCategory when sopStage is empty):
    # Stage A(3+3=6), B(4, fallback category), C(5) -> A+B+C=15 fits in 1 group;
    # D(8) stays intact in next group; E(12+6=18 > 15) splits into [12] and [6].
    rules = [
        rule('a1', ['a1', 'a2', 'a3'], stage='阶段A'),
        rule('b1', ['b1', 'b2', 'b3', 'b4'], stage='', category='类B'),
        rule('a2', ['a4', 'a5', 'a6'], stage='阶段A'),
        rule('c1', ['c1', 'c2', 'c3', 'c4', 'c5'], stage='阶段C'),
        rule('d1', [f'd{i}' for i in range(1, 9)], stage='阶段D'),
        rule('e1', [f'e{i}' for i in range(1, 13)], stage='阶段E'),
        rule('e2', [f'e{i}' for i in range(13, 19)], stage='阶段E'),
    ]
    groups = _pack_groups(rules, max_points=15)
    assert [[r['id'] for r in group] for group in groups] == [
        ['a1', 'a2', 'b1', 'c1'],  # 6 + 4 + 5 = 15
        ['d1'],                    # 8 (intact, next unit is 12)
        ['e1'],                    # 12 (split from oversized 阶段E)
        ['e2'],                    # 6
    ]
    assert all(sum(len(r['recognitionPoints']) for r in g) <= 15 for g in groups)

    # Single rule larger than group_max_points also splits cleanly by points.
    oversized = [rule('big', [f'p{i}' for i in range(1, 6)], category='大类')]
    split = _pack_groups(oversized, max_points=2)
    assert [[p['name'] for p in g[0]['recognitionPoints']] for g in split] == [
        ['p1', 'p2'], ['p3', 'p4'], ['p5'],
    ]

    # End-to-end review skips covered any-rule and only includes uncovered points of all-rule.
    rt = ModelDouble(literal_match)
    res = review(runtime=rt, rules=oversized, segments=[segment(1, 'p1 p2 p3 p4 p5')],
                 phase='main', through_seq=1, group_max_points=2)
    assert res['coverage_rate'] == 1.0
    assert len([p for _, p in rt.calls if p['operation'] == 'scan']) == 3


@pytest.mark.parametrize('phase,phase_final,overlap', [
    ('main', False, 2),
    ('main', True, 2),
    ('supplement', False, 1),
])
def test_cumulative_first_then_sliding_window_fallback(phase, phase_final, overlap):
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['目标'])]
    main_base = None
    if phase == 'supplement':
        main_base = review(runtime=ModelDouble(literal_match), rules=rules,
                           segments=[segment(1, '主会无关')], phase='main', through_seq=1, phase_seal=True)
    prev_segs = [segment(i, f'第{i}句', phase=phase) for i in range(1, 6)]
    previous = review(runtime=ModelDouble(literal_match), rules=rules, segments=prev_segs,
                      phase=phase, through_seq=5, main_baseline=main_base, phase_final=False, phase_seal=True)
    all_segs = prev_segs + [segment(6, '第6句', phase=phase), segment(7, '确认目标。', phase=phase)]

    # 1. Cumulative fits -> sends full 1..7.
    rt_full = ModelDouble(literal_match)
    res_full = review(runtime=rt_full, rules=rules, segments=all_segs, phase=phase, through_seq=7,
                      reviewed_seq=5, previous=previous, main_baseline=main_base,
                      phase_final=phase_final, phase_seal=True, overlap_segments=overlap)
    assert res_full['rules'][0]['status'] == 'covered'
    assert [s['seq'] for s in rt_full.calls[0][1]['segments']] == [1, 2, 3, 4, 5, 6, 7]

    # 2. Cumulative exceeds budget (limit = overlap + 2) -> falls back to [last overlap before 5] + [6, 7].
    rt_slide = ModelDouble(literal_match, budget=lambda p: len(p['segments']) <= overlap + 2)
    res_slide = review(runtime=rt_slide, rules=rules, segments=all_segs, phase=phase, through_seq=7,
                       reviewed_seq=5, previous=previous, main_baseline=main_base,
                       phase_final=phase_final, phase_seal=True, overlap_segments=overlap)
    assert res_slide['rules'][0]['status'] == 'covered'
    expected_seqs = list(range(5 - overlap + 1, 8))
    assert [s['seq'] for s in rt_slide.calls[0][1]['segments']] == expected_seqs

    # 3. Even sliding window exceeds budget -> splits further via transcript_windows over ONLY the sliding window.
    if overlap >= 2:
        rt_split = ModelDouble(literal_match, budget=lambda p: len(p['segments']) <= 3)
        res_split = review(runtime=rt_split, rules=rules, segments=all_segs, phase=phase, through_seq=7,
                           reviewed_seq=5, previous=previous, main_baseline=main_base,
                           phase_final=phase_final, phase_seal=True, overlap_segments=overlap)
        assert res_split['rules'][0]['status'] == 'covered'
        scanned = [[s['seq'] for s in p['segments']] for _, p in rt_split.calls if p['operation'] == 'scan']
        assert scanned == [[4, 5, 6], [5, 6, 7]]


def test_supplement_final_zero_call_fast_path_and_partial_main_context():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['甲', '乙'], mode='all')]
    main_base = review(runtime=ModelDouble(literal_match), rules=rules,
                       segments=[segment(1, '主会已确认甲。')], phase='main', through_seq=1, phase_seal=True)
    assert main_base['omitted_rule_ids'] == ['r']

    # Live supplement covers remaining point '乙' -> receives main_context for '甲'.
    rt_live = ModelDouble(literal_match)
    live = review(runtime=rt_live, rules=rules, segments=[segment(1, '补录确认乙。', phase='supplement')],
                  phase='supplement', through_seq=1, main_baseline=main_base, phase_final=False, phase_seal=True)
    assert rt_live.calls[0][1]['main_context']['r'][0]['point_name'] == '甲'
    assert live['omitted_rule_ids'] == [] and 'coverage_rate' not in live

    # supplement_final with trailing segment and 0 remaining candidates -> 0-LLM-call fast path!
    rt_fast = ModelDouble(literal_match)
    sealed = review(runtime=rt_fast, rules=rules,
                    segments=[segment(1, '补录确认乙。', phase='supplement'),
                              segment(2, '补录结束。', phase='supplement')],
                    phase='supplement', through_seq=2, reviewed_seq=1, previous=live,
                    main_baseline=main_base, phase_final=True, phase_seal=True)
    assert rt_fast.calls == []
    assert sealed['phase_final'] is True and sealed['through_seq'] == 2 and sealed['coverage_rate'] == 1.0


def test_final_review_uses_sop_final_review_capability_and_live_uses_sop_live_review():
    from preflight_ai.modules.sop_review.v07_review import review

    rules = [rule('r', ['装备'])]
    segs = [segment(1, '装备已确认。')]
    rt_live = ModelDouble(literal_match)
    live_res = review(runtime=rt_live, rules=rules, segments=segs, phase='main', through_seq=1,
                      phase_final=False, phase_seal=True)
    assert rt_live.capabilities == ['sop_live_review']

    rt_supp_live = ModelDouble(literal_match)
    rt_main_sealed = ModelDouble(lambda payload: answer_each(
        payload, lambda _: judgment([], explanation='主会未提及装备。')))
    main_base = review(runtime=rt_main_sealed, rules=rules, segments=[segment(1, '开场。')],
                       phase='main', through_seq=1, phase_final=True, phase_seal=True)
    review(runtime=rt_supp_live, rules=rules,
           segments=[segment(1, '补充确认装备。', phase='supplement')],
           phase='supplement', through_seq=1, main_baseline=main_base,
           phase_final=False, phase_seal=True)
    assert rt_supp_live.capabilities == ['sop_live_review']

    rt_main_final = ModelDouble(literal_match)
    review(runtime=rt_main_final, rules=rules, segments=segs, phase='main', through_seq=1,
           phase_final=True, phase_seal=True)
    assert rt_main_final.capabilities == ['sop_review']

    rt_final = ModelDouble(literal_match)
    review(runtime=rt_final, rules=rules, segments=segs, phase='final', through_seq=1, phase_seal=True)
    assert rt_final.capabilities == ['sop_final_review']


def test_asr_glossary_injected_into_review_prompts_while_preserving_verbatim_quote_validation():
    from preflight_ai.modules.sop_review.v07_review import ReviewError, review

    seen_prompts = []

    class PromptCapture(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            seen_prompts.append((payload['operation'], prompt))
            return super().call(key, prompt, payload, schema, **kwargs)

    rules = [rule('r', ['酒测确认'])]
    segs = [segment(1, '大家都完成了九测，没有异常。')]

    # Verbatim quote from segments[].text ("九测") passes validation, and prompt contains glossary + custom entry.
    def verbatim_answer(payload):
        return answer_each(payload, lambda _: judgment([ref(segs[0], '九测')], explanation='原文确认完成酒测。'))

    rt_ok = PromptCapture(verbatim_answer)
    res = review(runtime=rt_ok, rules=rules, segments=segs, phase='main', through_seq=1,
                 asr_glossary={'自定词': '标准词'})
    assert res['rules'][0]['status'] == 'covered'
    assert res['rules'][0]['evidence'][0]['quote'] == '九测'
    assert any(op == 'scan' and '「九测」→「酒测」' in prompt and '「自定词」→「标准词」' in prompt
               and 'evidence.quote' in prompt for op, prompt in seen_prompts)

    # Normalized quote ("酒测") that does not occur verbatim in segments[].text is rejected by validation!
    def normalized_quote_answer(payload):
        return answer_each(payload, lambda _: judgment(
            [{'phase': 'main', 'segment_id': 'main-1', 'seq': 1, 'quote': '酒测'}],
            explanation='误把标准术语写进了 quote。',
        ))

    rt_bad = PromptCapture(normalized_quote_answer)
    with pytest.raises(ReviewError) as exc_info:
        review(runtime=rt_bad, rules=rules, segments=segs, phase='main', through_seq=1)
    assert exc_info.value.code == 'INVALID_EVIDENCE'
    # Repair reread prompt also carries the ASR glossary.
    assert any(op == 'reread' and '「九测」→「酒测」' in prompt for op, prompt in seen_prompts)


def test_static_sop_json_validates_against_schema_and_documents_sop_base_06_check_semantics():
    import json
    from pathlib import Path
    from preflight_ai.contracts.sop_v07 import PhaseMeetingStart, SopRule
    from preflight_ai.modules.sop_review.v07_review import _SCAN_PROMPT

    raw = json.loads((Path(__file__).parents[1] / 'docs/静态SOP.json').read_text(encoding='utf-8'))
    assert isinstance(raw, list) and len(raw) == 18
    parsed_rules = [SopRule.model_validate(item) for item in raw]
    meeting = PhaseMeetingStart.model_validate({
        'meeting_id': 'static-sop-schema-check',
        'meeting_info': {'flight_no': 'CZ3001', 'flight_date': '2026-12-04'},
        'rules': raw,
    })
    assert len(meeting.rules) == 18
    assert sum(1 for r in parsed_rules if r.ruleType == 'base') == 13
    assert sum(1 for r in parsed_rules if r.ruleType == 'dynamic') == 5
    assert all(r.associatedRiskPoint and r.associatedRiskPoint.strip() for r in parsed_rules if r.ruleType == 'dynamic')
    assert {'协作确认', '党员亮身份', '航班信息', '号位职责', '风险雷达', '服务地图', '旅客画像', '特情预警'} <= {
        r.itemCategory for r in parsed_rules
    }
    base_02 = next(r for r in parsed_rules if r.id == 'sop-base-02')
    assert '不算完整覆盖' not in base_02.recognitionPrompt
    base_06 = next(r for r in parsed_rules if r.id == 'sop-base-06')
    assert base_06.name == '党员亮身份'
    assert '无党员' in base_06.recognitionPrompt and '覆盖' in base_06.recognitionPrompt
    assert all(r.itemCategory != '服务雷达' for r in parsed_rules)
    assert next(r for r in parsed_rules if r.id == 'sop-base-12').itemCategory == '服务地图'
    assert '党员亮身份' in _SCAN_PROMPT and '无党员' in _SCAN_PROMPT
    assert '手电筒' in _SCAN_PROMPT


def test_dynamic_rules_eight_item_categories_and_recognition_prompt_guidance():
    from preflight_ai.modules.sop_review.v07_review import (
        _BATCH_REREAD_PROMPT, _REREAD_PROMPT, _SCAN_PROMPT, _pack_groups, review,
    )
    from preflight_ai.modules.sop_review.v08_final_evidence import _RECHECK_PROMPT

    for prompt_text in (_SCAN_PROMPT, _REREAD_PROMPT, _BATCH_REREAD_PROMPT, _RECHECK_PROMPT):
        assert 'recognitionPrompt' in prompt_text

    categories = ('协作确认', '党员亮身份', '航班信息', '号位职责', '风险雷达', '服务地图', '旅客画像', '特情预警')
    eight_rules = [
        {**rule(f'cat-{idx}', [f'要点{idx}'], category=cat), 'ruleType': 'dynamic' if idx >= 5 else 'base'}
        for idx, cat in enumerate(categories)
    ]
    groups = _pack_groups(eight_rules, max_points=6)
    assert len(groups) == 2
    assert [r['id'] for group in groups for r in group] == [f'cat-{i}' for i in range(8)]

    dyn_rule = {
        **rule('dyn-turb', ['颠簸停服时机'], category='特情预警', stage='服务必讲'),
        'ruleType': 'dynamic',
        'associatedRiskPoint': '预计存在颠簸风险',
        'recognitionPrompt': '仅在结合预报时段明确停止服务要求时判定覆盖。',
    }
    captured = []

    class Capture(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            captured.append((prompt, payload))
            return super().call(key, prompt, payload, schema, **kwargs)

    seg = segment(1, '结合预报颠簸停服时机已明确暂停服务。')
    rt = Capture(literal_match)
    res = review(runtime=rt, rules=[dyn_rule], segments=[seg], phase='main', through_seq=1)
    assert res['rules'][0]['status'] == 'covered'
    assert captured and 'recognitionPrompt' in captured[0][0]
    assert captured[0][1]['rules'][0]['recognitionPrompt'] == dyn_rule['recognitionPrompt']
