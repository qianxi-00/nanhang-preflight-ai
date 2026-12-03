import json

from evals.sop_review.v08_eval_synthetic import make_case, oracle
from preflight_ai.platform.config import Settings


def test_final_replay_uses_frozen_upstream_but_calls_the_final_review(tmp_path):
    from evals.sop_review.v08_final_replay import run_final

    fixture = make_case('all', 'any')
    segments = [dict(part, phase='main') for part in fixture['batches']['main'][0]['segments']]
    sample = dict(id='synthetic-all', rules=fixture['rules'], segments=segments,
                  main_baseline=fixture['fixed']['main.final'])
    calls = []

    def model(key, prompt, payload, schema, **limits):
        calls.append(payload['operation'])
        assert payload['phase'] == 'final'
        return oracle(key, prompt, payload, schema, **limits)

    record = run_final(sample, Settings(_env_file=None), model, directory=tmp_path)

    assert record['status'] == 'succeeded'
    assert 'scan' in calls
    assert record['model_calls'] == len(calls)
    assert record['reserved_tokens'] > record['estimated_input'] > 0
    assert record['points'][0]['upstream']['status'] == record['points'][0]['final']['status'] == 'covered'
    assert record['points'][0]['final']['evidence'][0]['segment_id'] == 'main-1'
    assert '岗位已确认。' not in json.dumps(record, ensure_ascii=False)


def test_failed_review_reports_reserved_budget_without_a_fabricated_verdict(tmp_path):
    from evals.sop_review.v08_final_replay import run_final
    from preflight_ai.platform.sop_v07_model import ExecutionError

    fixture = make_case('all', 'any')
    segments = [dict(part, phase='main') for part in fixture['batches']['main'][0]['segments']]
    sample = dict(id='unavailable', rules=fixture['rules'], segments=segments,
                  main_baseline=fixture['fixed']['main.final'])

    def unavailable(*args, **kwargs):
        raise ExecutionError('MODEL_UNAVAILABLE')

    record = run_final(sample, Settings(_env_file=None), unavailable, directory=tmp_path)
    assert record['status'] == 'failed' and record['error_code'] == 'MODEL_UNAVAILABLE'
    assert record['covered_rules'] is None and record['points'] == []
    assert record['reserved_tokens'] > 0 and record['model_calls'] > 0


def test_same_segment_quote_swap_changes_owned_digest_but_not_rule_pool():
    from evals.sop_review.v08_final_replay import point_states

    part = dict(phase='main', segment_id='s', seq=1)
    location = {('main', 's', 1): '岗位已确认。清点已完成。'}
    first, second = [dict(part, quote=text) for text in ('岗位已确认。', '清点已完成。')]
    wire = {'rules': [dict(rule_id='r', evidence=[first, second], point_results=[
        dict(point_name=name, status='covered', evidence_segment_ids=['s']) for name in ('岗位', '清点')])]}
    prior = point_states(wire, location)
    owned = {('r', '岗位'): [first], ('r', '清点'): [second]}
    correct = point_states(wire, location, owned=owned)
    swapped = point_states(wire, location, owned={('r', '岗位'): [second], ('r', '清点'): [first]})
    for key in owned:
        assert prior[key]['owned_quotes'] is None
        assert len(prior[key]['rule_quote_candidates']) == 2
        assert correct[key]['rule_quote_candidates'] == swapped[key]['rule_quote_candidates']
        assert correct[key]['owned_quotes'] != swapped[key]['owned_quotes']
        assert first['quote'] not in json.dumps(correct[key], ensure_ascii=False)


def test_oracle_rereads_only_the_originals_attached_to_each_point():
    from preflight_ai.modules.sop_review.v07_review import _Findings, _assign_codes

    fixture = make_case('all', 'any')
    segments = [dict(part, phase='main') for part in fixture['batches']['main'][0]['segments']]
    coded_rules, _ = _assign_codes(fixture['rules'])
    payload = dict(operation='reread', phase='final', rules=coded_rules, point_context=[
        dict(rule_id='r', point_name='岗位', segments=[segments[0]]),
        dict(rule_id='r', point_name='清点', segments=[segments[0]]),
    ])
    rows = oracle('reread', '', payload, _Findings).points
    assert [row.status for row in rows] == ['covered', 'uncovered']
