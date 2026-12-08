import pytest

from preflight_ai.modules.sop_review.v07_review import ReviewError, review
from test_sop_v07_review import ModelDouble, answer_each, judgment, literal_match, ref, rule, segment, sent_segment_count


def main_result(rules, segments, *, v08=True):
    return review(runtime=ModelDouble(literal_match), rules=rules, segments=segments,
                  phase='main', through_seq=len(segments), phase_seal=v08)


def supplement_result(runtime, rules, baseline, segments, *, v08=True, **kwargs):
    return review(runtime=runtime, rules=rules, segments=segments, phase='supplement',
                  through_seq=sum(part['phase'] == 'supplement' for part in segments),
                  main_baseline=baseline, phase_seal=v08, **kwargs)


def main_context(point_name, seq=1):
    return [{'point_name': point_name, 'status': 'covered',
             'evidence': [{'phase': 'main', 'segment_id': f'main-{seq}', 'seq': seq}]}]


@pytest.mark.parametrize(('reply', 'covered'), [('已交接。', True), ('应该吧。', False), ('还没交接。', False)])
def test_v08_short_reply_uses_same_rule_context_and_own_supplement_evidence(reply, covered):
    rules = [rule('duties', ['清单', '设备交接'], mode='all'),
             rule('already', ['装备', '分工']), rule('pending', ['撤离演练'])]
    main = [segment(1, '主会私有原文：清单已经核对。'), segment(2, '装备已确认。')]
    main[0]['speaker_id'] = 'main-private-speaker'
    baseline = main_result(rules, main)
    supplement = [segment(1, reply, phase='supplement')]

    def answer(payload):
        # Synthetic oracle: the short answer can be attributed only when the same-rule
        # structure is present. This does not estimate real-model accuracy.
        addressed = payload.get('main_context', {}).get('duties') == main_context('清单')
        return answer_each(payload, lambda name: judgment([ref(supplement[0])]
                           if addressed and name == '设备交接' and reply == '已交接。' else []))

    runtime = ModelDouble(answer)
    result = supplement_result(runtime, rules, baseline, supplement)

    duties, already, pending = result['rules']
    assert duties['covered_by'] == ('supplement' if covered else None)
    assert [point['evidence_segment_ids'] for point in duties['point_results']] == [
        ['main-1'], ['supplement-1'] if covered else [],
    ]
    assert duties['evidence'] == [baseline['rules'][0]['evidence'][0]] + ([ref(supplement[0])] if covered else [])
    assert (already['covered_by'], already['missing_points']) == ('main', ['分工'])
    assert pending['status'] == 'uncovered'
    assert result['coverage_rate'] == (2 if covered else 1) / 3
    assert [point['name'] for _, payload in runtime.calls for item in payload['rules']
            for point in item['recognitionPoints']] == ['设备交接', '撤离演练']
    for _, payload in runtime.calls:
        assert payload['main_context'] == {'duties': main_context('清单')}
        assert all(part['phase'] == 'supplement' for part in payload['segments'])
        assert '主会私有原文' not in repr(payload)
        assert 'main-private-speaker' not in repr(payload)


def test_v07_supplement_keeps_historical_transcript_and_has_no_main_context():
    rules = [rule('duties', ['清单', '设备交接'], mode='all')]
    main = [segment(1, '清单已经核对。')]
    supplement = [segment(1, '设备交接已完成。', phase='supplement')]
    baseline = main_result(rules, main, v08=False)
    runtime = ModelDouble(literal_match)

    result = supplement_result(runtime, rules, baseline, main + supplement, v08=False, phase_final=False)

    assert result['coverage_rate'] == 1
    assert result['rules'][0]['covered_by'] == 'supplement'
    assert len(runtime.calls) == 1
    payload = runtime.calls[0][1]
    assert 'main_context' not in payload
    assert [part['phase'] for part in payload['segments']] == ['main', 'supplement']


def test_main_address_is_never_evidence_for_a_new_supplement_point():
    rules = [rule('duties', ['清单', '设备交接'], mode='all')]
    main = [segment(1, '清单已经核对。')]
    supplement = [segment(1, '这项不确定。', phase='supplement')]
    baseline = main_result(rules, main)

    def answer(payload):
        # Even a genuine main quote at a verified inherited address is unavailable here.
        return answer_each(payload, lambda _: judgment([ref(main[0], '清单')]))

    runtime = ModelDouble(answer)
    with pytest.raises(ReviewError) as error:
        supplement_result(runtime, rules, baseline, supplement)

    assert error.value.code == 'INVALID_EVIDENCE'
    assert [payload['operation'] for _, payload in runtime.calls] == ['scan', 'reread', 'reread', 'reread']
    assert all(payload.get('main_context') == {'duties': main_context('清单')} for _, payload in runtime.calls)


def test_scan_windows_budget_and_project_context_to_each_rule_group():
    rules = [rule('duties', ['清单', '设备交接'], mode='all'),
             rule('crew', ['班组分工', '安全提醒'], mode='all')]
    baseline = main_result(rules, [segment(1, '清单、班组分工已确认。')])
    supplement = [segment(i, f'补录原话{i}', phase='supplement') for i in range(1, 8)]

    def budget(payload):
        return (len(payload['segments']) + len(payload['rules'])
                + 3 * len(payload.get('main_context', {}))) <= 8

    runtime = ModelDouble(lambda payload: answer_each(payload, lambda _: judgment()), budget=budget)
    result = supplement_result(runtime, rules, baseline, supplement)

    assert result['omitted_rule_ids'] == ['duties', 'crew']
    for rule_id, point in [('duties', '清单'), ('crew', '班组分工')]:
        calls = [payload for _, payload in runtime.calls if [item['id'] for item in payload['rules']] == [rule_id]]
        assert len(calls) > 1
        assert all(payload['main_context'] == {rule_id: main_context(point)} for payload in calls)
        windows = sorted(([part['seq'] for part in payload['segments']] for payload in calls),
                         key=lambda window: window[0])
        assert set(seq for window in windows for seq in window) == set(range(1, 8))
        assert all(left[-2:] == right[:2] for left, right in zip(windows, windows[1:]))


def test_reread_context_survives_budget_split_with_per_point_transcript_scope():
    rules = [rule('duties', ['清单', '设备交接', '时间核对'], mode='all')]
    baseline = main_result(rules, [segment(1, '清单已经核对。')])
    names = {'设备交接': '已交接。', '时间核对': '也核过了。'}
    supplement = [segment(i, {2: names['设备交接'], 7: names['时间核对']}.get(i, '继续。'),
                          phase='supplement') for i in range(1, 9)]

    def budget(payload):
        count = sum(len(item['recognitionPoints']) for item in payload['rules'])
        return sent_segment_count(payload) + 2 * count + 2 * len(payload.get('main_context', {})) <= 10

    def answer(payload):
        def finding(name):
            refs = [ref(part) for part in payload['segments'] if part['text'] == names[name]]
            if payload['operation'] == 'scan' and refs:
                return judgment(refs, status='needs_context')
            addressed = payload.get('main_context') == {'duties': main_context('清单')}
            return judgment(refs if addressed and payload['operation'] == 'reread' else [])
        return answer_each(payload, finding)

    runtime = ModelDouble(answer, budget=budget)
    result = supplement_result(runtime, rules, baseline, supplement)

    assert result['rules'][0]['covered_by'] == 'supplement'
    assert [point['evidence_segment_ids'] for point in result['rules'][0]['point_results']] == [
        ['main-1'], ['supplement-2'], ['supplement-7'],
    ]
    rereads = {payload['rules'][0]['recognitionPoints'][0]['name']: payload
               for _, payload in runtime.calls if payload['operation'] == 'reread'}
    assert {name: [part['seq'] for part in payload['segments']] for name, payload in rereads.items()} == {
        '设备交接': [1, 2, 3], '时间核对': [6, 7, 8],
    }
    assert all(payload['main_context'] == {'duties': main_context('清单')} for payload in rereads.values())
