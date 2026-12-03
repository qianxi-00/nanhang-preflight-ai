import pytest

from preflight_ai.modules.sop_review.v07_review import review
from test_sop_v07_review import ModelDouble, answer_each, judgment, ref, rule, segment


@pytest.mark.parametrize('phase', ['main', 'supplement', 'final'])
def test_batch_reread_sends_the_literal_excerpts_under_each_point(phase):
    rules = [rule('r', ['装备', '清单', '证照'])]
    source = 'supplement' if phase == 'supplement' else 'main'
    parts = [segment(i, text, phase=source) for i, text in enumerate([
        '装备均已检查。', '下一议题。', '清单已核对。', '继续。', '证照有人查过吗？',
    ], 1)]
    anchors = dict(zip(['装备', '清单', '证照'], parts[::2]))
    baseline = None
    if phase == 'supplement':
        baseline = review(runtime=ModelDouble(lambda p: answer_each(p, lambda _: judgment())),
                          rules=rules, segments=[segment(1, '仅主会可见的原话。')],
                          phase='main', through_seq=1, phase_seal=True)

    def answer(payload):
        if payload['operation'] == 'scan':
            return answer_each(payload, lambda name: judgment([ref(anchors[name])], status='needs_context'))
        return answer_each(payload, lambda name: judgment([] if name == '证照' else [ref(anchors[name])]))

    runtime = ModelDouble(answer)
    result = review(runtime=runtime, rules=rules, segments=parts, phase=phase, through_seq=5,
                    phase_seal=True, main_baseline=baseline)
    assert result['rules'][0]['missing_points'] == ['证照']
    assert result['rules'][0]['evidence'] == [ref(anchors['装备']), ref(anchors['清单'])]
    assert [payload['operation'] for _, payload in runtime.calls] == ['scan', 'reread']
    batch = runtime.calls[-1][1]
    assert 'segments' not in batch
    assert [(p['rule_id'], p['point_name']) for p in batch['point_context']] == [
        ('r', '装备'), ('r', '清单'), ('r', '证照'),
    ]
    for scope, offsets in zip(batch['point_context'], [[0, 1], [1, 2, 3], [3, 4]]):
        assert scope['segments'] == [dict(parts[i], context='increment', source_start=0,
                                         source_end=len(parts[i]['text'])) for i in offsets]
    assert '仅主会可见' not in str(batch)


@pytest.mark.parametrize('v08', [False, True])
def test_people_factor_guidance_follows_only_its_point_in_scan_and_reread(v08):
    seen = []

    class Capture(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            seen.append((prompt, payload))
            return super().call(key, prompt, payload, schema, **kwargs)

    parts = [segment(1, '本班一名无人陪伴儿童，落地由二号位与地面办理交接。')]
    rules = [rule('sop-base-07', ['人的因素', '管理因素']), rule('other', ['人的因素'])]
    rules[0]['recognitionPoints'][0]['description'] = '结合机组配置、人员资质、特殊旅客等人员信息识别风险。'
    runtime = Capture(lambda p: answer_each(p, lambda _: judgment([ref(parts[0])])),
                      budget=lambda p: sum(len(r['recognitionPoints']) for r in p['rules']) == 1)
    review(runtime=runtime, rules=rules, segments=parts, phase='final', through_seq=1, phase_seal=v08)
    assert len(seen) == 3
    for prompt, payload in seen:
        rule_sent = payload['rules'][0]
        relevant = v08 and (rule_sent['id'], rule_sent['recognitionPoints'][0]['name']) == ('sop-base-07', '人的因素')
        if relevant:
            assert all(fragment in prompt for fragment in ['具体', '特殊旅客', '针对性', '交接', '风险名称', '仅提及', '不足'])
        else:
            assert '特殊旅客' not in prompt


def test_same_named_point_with_revised_definition_keeps_its_own_criteria():
    from preflight_ai.modules.sop_review.v07_review import _scan_request

    revised = rule('sop-base-07', ['人的因素'])
    revised['recognitionPoints'][0]['description'] = '记录机组人员的当值资格。'
    prompt, _ = _scan_request('main', [revised], [], None, {}, v08=True)
    assert '针对性交接' not in prompt


class CheckpointDouble(ModelDouble):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.graphs = {}

    def run_graph(self, name, builder, initial):
        if name not in self.graphs:
            self.graphs[name] = super().run_graph(name, builder, initial)
        return self.graphs[name]


def test_v08_work_and_checkpoint_do_not_reuse_previous_indexed_policy():
    parts = [segment(1, '装备已确认。')]
    runtime = CheckpointDouble(lambda p: answer_each(p, lambda _: judgment(
        [ref(parts[0])], status='needs_context' if p['operation'] == 'scan' else 'covered')))
    kwargs = dict(runtime=runtime, rules=[rule('r', ['装备'])], segments=parts, through_seq=1, phase='final')
    review(**kwargs)
    legacy_keys = set(runtime.artifacts)
    runtime.calls.clear()
    result = review(**kwargs, phase_seal=True)
    assert [p['operation'] for _, p in runtime.calls] == ['scan', 'reread']
    assert legacy_keys < set(runtime.artifacts)
    runtime.calls.clear()
    assert review(**kwargs, phase_seal=True) == result
    assert runtime.calls == []


def test_final_candidates_restore_all_windows_and_chosen_quotes_on_replay():
    parts = [segment(i, {1: '已经交接。', 5: '交接人是谁？', 9: '更正，目前尚未交接。'}.get(i, '过渡。'))
             for i in range(1, 10)]

    def answer(payload):
        if payload['operation'] == 'reread':
            return answer_each(payload, lambda _: judgment(counterevidence=[ref(parts[-1])], explanation='交接尚未完成。'))
        window = payload['segments']
        if parts[0]['seq'] in [p['seq'] for p in window]:
            return answer_each(payload, lambda _: judgment([ref(parts[0])]))
        if parts[-1]['seq'] in [p['seq'] for p in window]:
            return answer_each(payload, lambda _: judgment(counterevidence=[ref(parts[-1])]))
        return answer_each(payload, lambda _: judgment([ref(parts[4])], status='needs_context')
                           if any(p['seq'] == 5 for p in window) else judgment())

    runtime = CheckpointDouble(answer, budget=lambda p: len(p['segments']) <= 3)
    kwargs = dict(runtime=runtime, rules=[rule('r', ['交接'])], segments=parts,
                  phase='final', phase_seal=True, through_seq=9)
    collected = {}
    result = review(**kwargs, final_candidates=collected)
    assert result['omitted_rule_ids'] == ['r']
    assert len(collected['scans']) == 7
    assert collected['scans'][0]['evidence'] == [ref(parts[0])]
    assert collected['scans'][-1]['counterevidence'] == [ref(parts[-1])]
    assert any(row['status'] == 'needs_context' and row['evidence'] == [ref(parts[4])] for row in collected['scans'])
    assert [(r['rule_id'], r['point_name'], r['status'], r['evidence']) for r in collected['findings']] == [
        ('r', '交接', 'uncovered', []),
    ]
    assert collected['findings'][0]['counterevidence'] == [ref(parts[-1])]
    runtime.calls.clear()
    fresh = {}
    assert review(**kwargs, final_candidates=fresh) == result
    assert fresh == collected
    assert runtime.calls == []
