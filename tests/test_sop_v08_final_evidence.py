"""Unit tests for the slimmed universal final conflict recheck."""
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
    omitted = [r['rule_id'] for r in rows if r['status'] == 'uncovered']
    count = len(rows) - len(omitted)
    return dict(phase_scope=phase, through_seq=through, phase_final=True, covered_rule_count=count,
                coverage_rate=count / len(rows), total_rule_count=len(rows), rules=rows, omitted_rule_ids=omitted)


def finding(name, refs=(), counters=(), *, status=None, why='本轮扫描', rid='r'):
    return dict(rule_id=rid, point_name=name, status=status or ('covered' if refs else 'uncovered'),
                explanation=why, evidence=list(refs), counterevidence=list(counters))


def recheck_reply(status, evidence=(), *, counters=(), why='已复核相关原文。'):
    return {
        'status': status,
        'explanation': why,
        'evidence': list(evidence),
        'counterevidence': list(counters),
    }


def reconcile(runtime, rules, segments, prior, final, **options):
    from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final

    return reconcile_final(runtime=runtime, rules=rules, segments=segments, prior=prior, final=final, **options)


def test_agreement_fast_path_skips_model_calls_and_returns_empty_summary():
    rules = [rule('r1', ['甲']), rule('r2', ['乙'])]
    parts = [segment(1, '已确认甲。'), segment(2, '其他讨论。')]
    q1 = ref(parts[0])
    prior = wire(rules, 'main', 2, {'甲': [q1]})
    final = wire(rules, 'final', 2, {'甲': [q1]})
    rt = ModelDouble(lambda _: pytest.fail('agreement should not invoke model'))

    reconciled, summary = reconcile(rt, rules, parts, prior, final)
    assert reconciled == final
    assert summary['conflict_count'] == 0
    assert summary['rechecked_points'] == []
    assert rt.calls == []


@pytest.mark.parametrize('resolved_status', ['covered', 'uncovered'])
def test_revoked_point_runs_single_universal_conflict_recheck_with_sop_final_review(resolved_status):
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '原定由甲交接。'), segment(2, '更正为乙交接。')]
    old, correction = map(ref, parts)
    prior = wire(rules, 'main', 2, {'交接': [old]})
    final = wire(rules, 'final', 2, {})
    reply = recheck_reply(
        resolved_status,
        [correction] if resolved_status == 'covered' else [],
        counters=[correction] if resolved_status == 'uncovered' else [],
        why='后续明确更正。',
    )

    rt = ModelDouble(lambda _: reply)
    reconciled, summary = reconcile(rt, rules, parts, prior, final)

    assert len(rt.calls) == 1
    assert rt.capabilities == ['sop_final_review']
    payload = rt.calls[0][1]
    assert payload['operation'] == 'final_conflict_recheck'
    assert payload['conflict_kind'] == 'revoked'
    assert payload['baseline_judgment']['status'] == 'covered'
    assert payload['final_judgment']['status'] == 'uncovered'
    assert reconciled['rules'][0]['point_results'][0]['status'] == resolved_status
    assert reconciled['rules'][0]['evidence'] == ([correction] if resolved_status == 'covered' else [])
    assert summary['conflict_count'] == 1
    assert summary['rechecked_points'][0]['conflict_kind'] == 'revoked'
    assert summary['rechecked_points'][0]['baseline_status'] == 'covered'
    assert summary['rechecked_points'][0]['final_status'] == 'uncovered'
    assert summary['rechecked_points'][0]['resolved_status'] == resolved_status


def test_newly_covered_point_in_final_triggers_conflict_recheck_and_updates_summary():
    rules = [rule('r1', ['甲']), rule('r2', ['乙'])]
    parts = [segment(1, '已确认甲。'), segment(2, '补充说明乙已落实。')]
    q1, q2 = map(ref, parts)
    prior = wire(rules, 'main', 2, {'甲': [q1]})
    final = wire(rules, 'final', 2, {'甲': [q1], '乙': [q2]})

    rt = ModelDouble(lambda p: recheck_reply('covered', [q2], why='终审补全了主会已覆盖的乙。'))
    reconciled, summary = reconcile(rt, rules, parts, prior, final)

    assert len(rt.calls) == 1
    assert rt.calls[0][1]['conflict_kind'] == 'newly_covered'
    assert rt.calls[0][1]['rules'][0]['id'] == 'r2'
    assert reconciled['coverage_rate'] == 1.0
    assert reconciled['rules'][0]['explanation'] == '合成阶段判断'
    assert reconciled['rules'][1]['explanation'] == '终审补全了主会已覆盖的乙。'
    assert summary['conflict_count'] == 1
    assert summary['rechecked_points'][0]['conflict_kind'] == 'newly_covered'
    assert summary['rechecked_points'][0]['resolved_status'] == 'covered'


def test_phase_downgrade_prefers_independent_main_when_confirmed():
    rules = [rule('r', ['服务主题'])]
    parts = [segment(1, '今日服务主题为餐食解释。'), segment(1, '补录再次确认服务主题。', phase='supplement')]
    main_ref, sup_ref = map(ref, parts)
    prior = wire(rules, 'main_and_supplement', 1, {'服务主题': [main_ref]})
    final = wire(rules, 'final', 1, {'服务主题': [sup_ref]})

    def reply(payload):
        assert payload['conflict_kind'] == 'phase_downgrade'
        assert {s['phase'] for s in payload['segments']} == {'main', 'supplement'}
        return recheck_reply('covered', [main_ref], why='主会原话已独立充分。')

    rt = ModelDouble(reply)
    reconciled, summary = reconcile(rt, rules, parts, prior, final)
    assert reconciled['rules'][0]['covered_by'] == 'main'
    assert reconciled['rules'][0]['evidence'] == [main_ref]
    assert summary['rechecked_points'][0]['conflict_kind'] == 'phase_downgrade'


def test_far_scan_counterevidence_triggers_conflict_recheck_with_both_neighborhoods():
    rules = [rule('r', ['交接'])]
    parts = [segment(i, f'中间话题{i}') for i in range(1, 16)]
    parts[0]['text'] = '机下有人交接。'
    parts[-1]['text'] = '更正，机下交接取消。'
    old, correction = ref(parts[0]), ref(parts[-1])
    prior = wire(rules, 'main', 15, {'交接': [old]})
    final = wire(rules, 'final', 15, {'交接': [old]})

    def reply(payload):
        assert payload['conflict_kind'] == 'counterevidence'
        # Expanded +-4 neighborhood around anchors at seq 1 and seq 15.
        assert [s['seq'] for s in payload['segments']] == [1, 2, 3, 4, 5, 11, 12, 13, 14, 15]
        return recheck_reply('uncovered', [], counters=[correction], why='后续明确取消机下交接。')

    rt = ModelDouble(reply)
    reconciled, summary = reconcile(rt, rules, parts, prior, final,
                                    candidates=[finding('交接', [old], [correction], status='needs_context')])
    assert reconciled['omitted_rule_ids'] == ['r']
    assert summary['rechecked_points'][0]['conflict_kind'] == 'counterevidence'
    assert summary['rechecked_points'][0]['resolved_status'] == 'uncovered'


def test_both_uncovered_with_counterevidence_skips_recheck_model_call():
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '机下交接取消。')]
    correction = ref(parts[0])
    prior = wire(rules, 'main', 1, {})
    final = wire(rules, 'final', 1, {})
    rt = ModelDouble(lambda _: pytest.fail('agreed uncovered point with counterevidence should not invoke model'))

    reconciled, summary = reconcile(
        rt,
        rules,
        parts,
        prior,
        final,
        candidates=[finding('交接', [], [correction], status='uncovered')],
        findings=[finding('交接', [], [correction], status='uncovered')],
    )
    assert reconciled == final
    assert summary['conflict_count'] == 0
    assert summary['rechecked_points'] == []
    assert rt.calls == []


@pytest.mark.parametrize('bad_reply', [
    recheck_reply('covered', []),
    recheck_reply('uncovered', [ref(segment(1, '原话一。'))]),
    recheck_reply('covered', [ref(segment(1, '并不存在的引文'))]),
    recheck_reply('uncovered', [], why='   '),
])
def test_invalid_recheck_reply_repairs_once_then_fails_without_caching(bad_reply):
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '原话一。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'交接': [old]})
    final = wire(rules, 'final', 1, {})

    rt = ModelDouble(lambda _: bad_reply)
    with pytest.raises(ReviewError) as exc:
        reconcile(rt, rules, parts, prior, final)
    assert exc.value.code in {'MODEL_INVALID_OUTPUT', 'INVALID_EVIDENCE'}
    assert [key.split(':point:', 1)[-1].split(':', 1)[-1] for key, _ in rt.calls] == [
        'model', 'repair', 'repair:2', 'repair:3',
    ]
    assert rt.artifacts == {}


def test_invalid_recheck_reply_recovers_on_single_repair():
    rules = [rule('r', ['交接'])]
    parts = [segment(1, '由值班员当面交接。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'交接': [old]})
    final = wire(rules, 'final', 1, {})

    replies = iter([
        recheck_reply('covered', []),
        recheck_reply('covered', [old], why='补齐逐字引文。'),
    ])
    rt = ModelDouble(lambda _: next(replies))
    reconciled, summary = reconcile(rt, rules, parts, prior, final)
    assert reconciled['coverage_rate'] == 1.0
    assert reconciled['rules'][0]['evidence'] == [old]
    assert len(rt.calls) == 2
    assert summary['rechecked_points'][0]['resolved_status'] == 'covered'


def test_memo_reuses_recheck_and_rebinds_on_input_or_policy_change(monkeypatch):
    from preflight_ai.modules.sop_review import v08_final_evidence

    rules, parts = [rule('r', ['交接'])], [segment(1, '天气。')]
    old = ref(parts[0])
    prior = wire(rules, 'main', 1, {'交接': [old]})
    final = wire(rules, 'final', 1, {})
    rt = ModelDouble(lambda _: recheck_reply('uncovered', [], why='没有交接安排。'))

    first, _ = reconcile(rt, rules, parts, prior, final)
    second, _ = reconcile(rt, rules, parts, deepcopy(prior), deepcopy(final))
    assert first == second and len(rt.calls) == 1

    prior['rules'][0]['explanation'] += '补充'
    reconcile(rt, rules, parts, prior, final)
    final['rules'][0]['explanation'] += '补充'
    reconcile(rt, rules, parts, prior, final)
    monkeypatch.setattr(v08_final_evidence, '_POLICY', 'synthetic-version-change')
    reconcile(rt, rules, parts, prior, final)
    assert len({key for key, _ in rt.calls}) == 4


def test_universal_recheck_has_no_hardcoded_rule_prompts_or_special_schemas():
    for rid, point_name in [('sop-base-01', '飞行装具检查'), ('sop-base-07', '人的因素')]:
        rules = [frozen_rule(rid, point_name)]
        parts = [segment(1, '测试原话。')]
        old = ref(parts[0])
        prior = wire(rules, 'main', 1, {point_name: [old]})
        final = wire(rules, 'final', 1, {})

        seen_prompts = []

        class InspectDouble(ModelDouble):
            def call(self, key, prompt, payload, schema, **kwargs):
                seen_prompts.append((prompt, set(schema.model_fields)))
                return super().call(key, prompt, payload, schema, **kwargs)

        rt = InspectDouble(lambda _: recheck_reply('covered', [old]))
        reconciled, _ = reconcile(rt, rules, parts, prior, final)
        assert reconciled['coverage_rate'] == 1.0
        prompt, fields = seen_prompts[0]
        assert 'sop-base-07' not in prompt and '飞行装具检查' not in prompt
        assert fields == {'status', 'explanation', 'evidence', 'counterevidence'}


def test_source_binding_rejects_unsealed_or_mismatched_inputs_before_calling_model():
    from preflight_ai.modules.sop_review.v07_review import ReviewError

    rules = [rule('r', ['交接'])]
    parts = [segment(1, '第一阶段。'), segment(1, '第二阶段。', phase='supplement')]
    prior = wire(rules, 'main', 1, {'交接': [ref(parts[0])]})
    final = wire(rules, 'final', 1, {})
    rt = ModelDouble(lambda _: pytest.fail('invalid input reached the model'))
    for old, options in [
        ({**prior, 'phase_final': False}, {}),
        (wire(rules, 'main', 1, {'交接': [ref(parts[1])]}), {}),
        (prior, {'candidates': [finding('交接', [{**ref(parts[0]), 'phase': 'supplement'}])]}),
        (prior, {'findings': [finding('交接', [ref(parts[0])], status='uncovered')]}),
    ]:
        with pytest.raises(ReviewError) as error:
            reconcile(rt, rules, parts, old, final, **options)
        assert error.value.code == 'INVALID_REVIEW_INPUT'


def test_conflict_recheck_prompt_includes_asr_glossary_and_keeps_verbatim_quotes():
    rules = [rule('r', ['酒测确认'])]
    parts = [segment(1, '九测已经完成。')]
    old = ref(parts[0], '九测')
    prior = wire(rules, 'main', 1, {'酒测确认': [old]})
    final = wire(rules, 'final', 1, {})

    seen_prompts = []

    class CaptureDouble(ModelDouble):
        def call(self, key, prompt, payload, schema, **kwargs):
            seen_prompts.append(prompt)
            return super().call(key, prompt, payload, schema, **kwargs)

    rt = CaptureDouble(lambda _: recheck_reply('covered', [old], why='确认已完成酒测。'))
    reconciled, summary = reconcile(rt, rules, parts, prior, final, asr_glossary={'客舱词': '标准客舱词'})
    assert reconciled['coverage_rate'] == 1.0
    assert summary['conflict_count'] == 1
    assert '「九测」→「酒测」' in seen_prompts[0]
    assert '「客舱词」→「标准客舱词」' in seen_prompts[0]
    assert 'evidence.quote' in seen_prompts[0]
    assert 'conflict_kind=revoked' in seen_prompts[0]
    assert 'conflict_kind=phase_downgrade' in seen_prompts[0]


def test_review_scan_and_reread_prompts_forbid_mechanical_example_rejection():
    from preflight_ai.modules.sop_review.v07_review import _BATCH_REREAD_PROMPT, _REREAD_PROMPT, _SCAN_PROMPT

    for prompt in (_SCAN_PROMPT, _REREAD_PROMPT, _BATCH_REREAD_PROMPT):
        assert '非封闭枚举' in prompt
        assert '三人灭火小组' in prompt
