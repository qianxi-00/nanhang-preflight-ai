import pytest

from evals.sop_review.v08_eval import approved_model_client, run_manifest
from evals.sop_review.v08_eval_score import compare_pairs, score, summarize_by_stage
from evals.sop_review.v08_eval_synthetic import fixtures, oracle
from preflight_ai.platform.config import Settings


def ref(phase, seq, quote):
    return {'phase': phase, 'seq': seq, 'segment_id': f'{phase}-{seq}', 'quote': quote}


def test_scores_points_and_facts_with_separate_error_denominators():
    main = ref('main', 1, '先前暂定八点')
    fix = ref('main', 2, '更正为九点')
    supplement = ref('supplement', 1, '仅确认地点')
    segments = [dict(item, text=item['quote']) for item in (main, fix, supplement)]
    rules = [{
        'rule_id': 'r', 'status': 'covered', 'covered_by': 'main',
        'evidence': [main, {**supplement, 'quote': '伪造原话'}],
        'point_results': [
            {'point_name': '时间', 'status': 'covered', 'evidence_segment_ids': ['main-1']},
            {'point_name': '地点', 'status': 'covered', 'evidence_segment_ids': ['supplement-1']},
            {'point_name': '人员', 'status': 'uncovered', 'evidence_segment_ids': []},
        ],
    }]
    minutes = {'sections': [{'topics': [{'blocks': [
        {'kind': 'paragraph', 'text': '八点开始', 'evidence': [main]},
        {'kind': 'qa', 'turns': [{'role': 'answer', 'text': '九点', 'evidence': [fix]}], 'evidence': [fix]},
    ]}]}], 'supplement_sections': []}
    gold = {'points': [
        {'rule_id': 'r', 'point_name': '时间', 'status': 'covered', 'evidence': [[fix]]},
        {'rule_id': 'r', 'point_name': '地点', 'status': 'uncovered'},
        {'rule_id': 'r', 'point_name': '人员', 'status': 'covered', 'evidence': [[main]]},
    ], 'rules': [{'rule_id': 'r', 'status': 'uncovered', 'covered_by': None}], 'facts': [
        {'id': 'time', 'phase': 'main', 'role': 'answer', 'contains': ['九点'], 'evidence': [[fix]], 'critical': True},
        {'id': 'old-time', 'phase': 'main', 'role': 'paragraph', 'contains': ['八点开始'], 'forbidden': True},
        {'id': 'location', 'phase': 'supplement', 'role': 'paragraph', 'contains': ['仅确认地点'],
         'evidence': [[supplement]], 'critical': True},
    ]}
    result = score(gold, {'rules': rules}, segments, minutes=minutes)
    assert result['counts'] == {
        'points': 3, 'ambiguous_points': 0, 'false_coverage': 1, 'missed_coverage': 1, 'missing_points': 0,
        'wrong_evidence': 1, 'invalid_evidence': 1, 'rules': 1, 'wrong_rule': 1,
        'facts': 2, 'missed_fact': 1, 'missed_critical_fact': 1, 'unsupported_fact': 0,
        'forbidden_fact': 1, 'wrong_phase_evidence': 0,
    }
    assert result['points'][0]['outcome'] == 'wrong_evidence'
    assert [row['outcome'] for row in result['facts']] == ['matched', 'forbidden_fact', 'missed_fact']


def test_ambiguous_gold_points_are_reported_without_scoring_them():
    evidence = ref('main', 1, '似乎已经完成')
    gold = {'points': [
        {'rule_id': 'r', 'point_name': '已裁决', 'status': 'uncovered'},
        {'rule_id': 'r', 'point_name': '待人工裁决', 'status': 'ambiguous'},
    ]}
    coverage = {'rules': [{'rule_id': 'r', 'evidence': [evidence], 'point_results': [
        {'point_name': '已裁决', 'status': 'uncovered', 'evidence_segment_ids': []},
        {'point_name': '待人工裁决', 'status': 'covered', 'evidence_segment_ids': ['main-1']},
    ]}]}
    result = score(gold, coverage, [dict(evidence, text=evidence['quote'])])
    assert result['counts']['points'] == 1
    assert result['counts']['ambiguous_points'] == 1
    assert result['counts']['false_coverage'] == 0
    assert result['points'][1] == dict(rule_id='r', point_name='待人工裁决', actual='covered', outcome='ambiguous')


@pytest.mark.parametrize('status', ['', 'unknown'])
def test_unknown_gold_status_fails_instead_of_counting_a_model_error(status):
    gold = {'points': [{'rule_id': 'r', 'point_name': '已裁决', 'status': status}]}
    with pytest.raises(ValueError, match='Invalid gold point status'):
        score(gold, {'rules': []}, [])


def test_compare_matches_repetition_and_manifest_before_counting_deltas():
    row = {'sample': 'sample-1', 'mode': 'fixed', 'stage': 'supplement.final', 'repeat': 1,
           'input_sha256': 'manifest', 'config_sha256': 'same-model-budget', 'status': 'succeeded',
           'score': {'counts': {'missed_coverage': 1}}, 'model_calls': 1}
    results = compare_pairs([row], [{**row, 'score': {'counts': {'missed_coverage': 0}}}])
    assert results[0]['delta']['missed_coverage'] == -1
    assert results[0]['delta']['model_calls'] == 0
    with pytest.raises(ValueError, match='fingerprint'):
        compare_pairs([row], [{**row, 'input_sha256': 'another-manifest'}])


def test_stage_summary_separates_trials_without_scoring_and_counts_failed_routes():
    flow = {'mode': 'flow', 'stage': 'main.final', 'status': 'succeeded', 'expected_route': 'all',
            'actual_route': 'all', 'model_calls': 1, 'reserved_tokens': 10, 'duration_ms': 6,
            'score': {'counts': {'points': 2, 'missed_coverage': 0}}}
    records = [flow, {**flow, 'model_calls': 3, 'reserved_tokens': 30, 'duration_ms': 10,
                      'score': {'counts': {'points': 2, 'missed_coverage': 1}}},
               {**flow, 'status': 'failed', 'actual_route': 'failed', 'model_calls': 2,
                'reserved_tokens': 20, 'duration_ms': 12, 'score': None},
               {'mode': 'fixed', 'stage': 'main.final', 'status': 'succeeded',
                'expected_route': 'all', 'actual_route': 'all'}]
    fixed, main = summarize_by_stage(records)
    assert main['status_counts'] == {'succeeded': 2, 'failed': 1}
    assert main['route_mismatches'] == 1
    assert main['scored'] == 2
    assert main['score_totals'] == {'points': 4, 'missed_coverage': 1}
    assert main['cost']['duration_ms'] == {'n': 3, 'median': 10, 'max': 12}
    assert fixed['scored'] == 0 and fixed['cost'] == {}


@pytest.mark.parametrize('base,approved', [
    ('http://model.invalid/v1', 'http://model.invalid/v1'),
    ('https://model.invalid/v1', 'https://different.invalid/v1'),
    ('https://model.invalid/v1?key=abc', 'https://model.invalid/v1?key=abc'),
    ('https://user@model.invalid/v1', 'https://user@model.invalid/v1'),
])
def test_manifest_model_requires_an_approved_https_base(base, approved):
    with pytest.raises(ValueError, match='approved HTTPS'):
        approved_model_client(Settings(_env_file=None, model_backend='openai', model_base_url=base, v07_model_unix_socket=''), approved)


@pytest.mark.parametrize('asynchronous', [False, True])
def test_manifest_model_cannot_send_to_another_origin(asynchronous):
    import asyncio
    import httpx

    settings = Settings(_env_file=None, model_backend='openai', model_base_url='https://model.invalid/v1', v07_model_unix_socket='')
    client = approved_model_client(settings, settings.model_base_url, asynchronous=asynchronous)

    def check_options():
        assert client.follow_redirects is False
        assert client.trust_env is False

    async def request():
        async with client:
            check_options()
            with pytest.raises(httpx.RequestError, match='outside the approved'):
                await client.post('https://another.invalid/v1/chat/completions')

    if asynchronous:
        asyncio.run(request())
        return
    with client:
        check_options()
        with pytest.raises(httpx.RequestError, match='outside the approved'):
            client.post('https://another.invalid/v1/chat/completions')


def test_synthetic_runner_scores_all_three_routes_and_marks_frozen_input(tmp_path):
    settings = Settings(_env_file=None, model_name='synthetic-oracle-v1', main_review_min_segments=2,
                        supplement_review_min_segments=2, qa_enabled=True)
    records = run_manifest(fixtures(), settings, oracle, mode='both', repeats=1, directory=tmp_path)
    assert len(records) == 14
    assert {row['actual_route'] for row in records} == {'all', 'skip', 'supplement'}
    assert all(row['status'] == 'succeeded' and row['actual_route'] == row['expected_route'] for row in records)
    assert all(row['frozen_inputs'] == ((row['mode'] == 'fixed') and row['stage'] != 'main.final')
               for row in records)
    assert all('score' not in row for row in records if row['mode'] == 'fixed' and row['stage'] == 'main.final')
    assert all(not any(row['score']['counts'][name] for name in (
        'false_coverage', 'missed_coverage', 'wrong_evidence', 'wrong_rule',
        'missed_fact', 'unsupported_fact', 'forbidden_fact',
    )) for row in records if 'score' in row)
