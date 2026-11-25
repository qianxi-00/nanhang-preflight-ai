"""Static checks for the V0.7 review draft and its synthetic examples."""

import json
import re
from pathlib import Path


MODULE = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'sop_review'
SPEC = json.loads((MODULE / 'openapi.json').read_text(encoding='utf-8'))
BASE = '/api/v1/sop'
SCHEMAS = SPEC['components']['schemas']
PATHS = SPEC['paths']
TASKS = PATHS[BASE + '/tasks/{task_id}']['get']['responses']['200']['content']['application/json']['examples']
START_REQUEST = PATHS[BASE + '/meetings/start']['post']['requestBody']
TRANSCRIPT_REQUEST = PATHS[BASE + '/transcripts']['post']['requestBody']


def payload_examples(media):
    if 'example' in media:
        yield media['example']
    yield from (example['value'] for example in media.get('examples', {}).values())


def media_examples(request_or_response):
    return payload_examples(request_or_response['content']['application/json'])


def task(name):
    return TASKS[name]['value']


def test_public_paths_and_required_speaker_field():
    assert set(PATHS) == {BASE + path for path in (
        '/meetings/start', '/transcripts', '/meetings/{meeting_id}/main/end',
        '/meetings/{meeting_id}/minutes/generate', '/tasks/{task_id}',
    )}
    segment = SCHEMAS['TranscriptSegment']
    assert 'speaker_id' in segment['required']
    known, unknown = segment['properties']['speaker_id']['anyOf']
    assert known['type'] == 'string' and re.search(known['pattern'], 'speaker-01')
    assert not re.search(known['pattern'], '  ')
    assert unknown['type'] == 'null'
    assert 'speaker_id' not in SCHEMAS['MinutesTurn']['properties']


def test_markdown_examples_match_review_contract():
    payloads = []
    for path in PATHS.values():
        for operation in path.values():
            if 'requestBody' in operation:
                payloads.extend(media_examples(operation['requestBody']))
            for response in operation['responses'].values():
                if '$ref' in response:
                    response = SPEC['components']['responses'][response['$ref'].rsplit('/', 1)[-1]]
                if 'content' in response:
                    payloads.extend(media_examples(response))
    doc = (MODULE / 'api.md').read_text(encoding='utf-8')
    assert not re.search(r'^```ya?ml', doc, re.M)
    blocks = [json.loads(block) for block in re.findall(r'^```json\n(.*?)^```', doc, re.M | re.S)]
    assert blocks and all(value in payloads for value in blocks)
    for case in ('mainResult', 'supplementLiveResult', 'supplementResult', 'minutesResult', 'minutesWithSupplement'):
        assert task(case) in blocks
    for schema in SCHEMAS.values():
        for field in schema.get('properties', {}).values():
            assert re.search(r'[\u4e00-\u9fff]', field['description']) and 'example' in field


def test_coverage_examples_match_their_frozen_rules_and_real_quotes():
    starts = {v['meeting_id']: v['rules'] for v in media_examples(START_REQUEST)}
    batches = list(media_examples(TRANSCRIPT_REQUEST))
    segments = {(b['meeting_id'], b['phase'], s['segment_id']): s for b in batches for s in b['segments']}
    assert any(s['speaker_id'] is None for s in segments.values())

    def check_evidence(meeting_id, evidence):
        segment = segments[meeting_id, evidence['phase'], evidence['segment_id']]
        assert evidence['quote'] and evidence['quote'] in segment['text']
        assert evidence['seq'] == segment['seq']

    for example in (e['value'] for e in TASKS.values() if e['value']['status'] == 'succeeded'):
        meeting_id = example['meeting_id']
        result = example['result']
        coverage = result.get('final_sop_coverage', result)
        rules = starts[meeting_id]
        assert [row['rule_id'] for row in coverage['rules']] == [rule['id'] for rule in rules]
        omitted_ids = []
        for rule, row in zip(rules, coverage['rules']):
            assert row['coverage_mode'] == rule['coverageMode']
            points = row['point_results']
            assert [(p['point_name'], p['point_description']) for p in points] == [
                (p['name'], p['description']) for p in rule['recognitionPoints']]
            hits = [p['status'] == 'covered' for p in points]
            is_covered = any(hits) if row['coverage_mode'] == 'any' else all(hits)
            assert (row['status'] == 'covered') == is_covered
            if not is_covered:
                omitted_ids.append(row['rule_id'])
            assert row['missing_points'] == [p['point_name'] for p, hit in zip(points, hits) if not hit]
            quotes = {e['segment_id'] for e in row['evidence']}
            for point, hit in zip(points, hits):
                refs = set(point['evidence_segment_ids'])
                assert refs <= quotes and bool(refs) == hit
            for evidence in row['evidence']:
                check_evidence(meeting_id, evidence)
        assert coverage['omitted_rule_ids'] == omitted_ids
        assert coverage['total_rule_count'] == len(rules)
        assert coverage['covered_rule_count'] == len(rules) - len(omitted_ids)
        assert coverage['coverage_rate'] == coverage['covered_rule_count'] / len(rules)

        if 'minutes' not in result:
            continue
        minutes = result['minutes']
        expected_supplement = [r['rule_id'] for r in coverage['rules'] if r['covered_by'] == 'supplement' and r['rule_id'] in result['main_omitted_rule_ids']]
        assert [s['rule_id'] for s in minutes['supplement_sections']] == expected_supplement
        assert [s['rule_id'] for s in minutes['sections'] if s['rule_id'] in omitted_ids] == []
        for section in minutes['sections'] + minutes['supplement_sections']:
            for block in section['blocks']:
                assert block['evidence']
                for evidence in block['evidence']:
                    check_evidence(meeting_id, evidence)
                for turn in block.get('turns', []):
                    assert turn['evidence'] and 'speaker_id' not in turn
                    for evidence in turn['evidence']:
                        check_evidence(meeting_id, evidence)


def test_page_results_reuse_and_refresh():
    initial = task('mainResult')['result']
    assert not task('minutesResult')['result']['minutes']['meeting_info']['supplement_used']
    assert task('minutesResult')['result']['minutes']['supplement_sections'] == []
    assert initial['coverage_rate'] != task('minutesResult')['result']['final_sop_coverage']['coverage_rate']

    main = task('mainResultWithOmissions')['result']
    live = task('supplementLiveResult')['result']
    closed = task('supplementResult')['result']
    minutes = task('minutesWithSupplement')['result']
    assert not live['phase_final'] and closed['phase_final']
    assert closed['through_seq'] >= live['through_seq']
    assert main['covered_rule_count'] < live['covered_rule_count']
    assert minutes['main_omitted_rule_ids'] == main['omitted_rule_ids']
    assert minutes['final_sop_coverage']['omitted_rule_ids'] != closed['omitted_rule_ids']
    assert minutes['final_sop_coverage']['omitted_rule_ids']
    blocks = [b for s in minutes['minutes']['sections'] for b in s['blocks']]
    assert any(b['kind'] == 'case' and b['title'] for b in blocks)
    qa = [b for b in blocks if b['kind'] == 'qa']
    assert {b['source_mode'] for b in qa} == {'dialogue', 'summarized'}
    assert any([t['role'] for t in b['turns']] == ['question'] for b in qa)
    assert any([t['role'] for t in b['turns']].count('answer') >= 2 for b in qa)
    assert task('minutesFailed')['result'] is None and task('minutesFailed')['retryable']
