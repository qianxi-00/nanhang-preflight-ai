"""Static checks for the public V0.8 SOP contract and its synthetic examples."""

import copy
import json
import re
from pathlib import Path


MODULE = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'sop_review'
SPEC = json.loads((MODULE / 'openapi.json').read_text(encoding='utf-8'))
BASE = '/api/v1/sop'
CALLBACK = '/api/v1/sop-provider/task-results'
SCHEMAS = SPEC['components']['schemas']
PATHS = SPEC['paths']
TASKS = PATHS[BASE + '/tasks/{task_id}']['get']['responses']['200']['content']['application/json']['examples']
START_REQUEST = PATHS[BASE + '/meetings/start']['post']['requestBody']
TRANSCRIPT_REQUEST = PATHS[BASE + '/transcripts']['post']['requestBody']


def schema(ref):
    return SCHEMAS[ref['$ref'].rsplit('/', 1)[-1]]


def request_schema(path):
    return schema(PATHS[path]['post']['requestBody']['content']['application/json']['schema'])


def payload_examples(media):
    if 'example' in media:
        yield media['example']
    yield from (example['value'] for example in media.get('examples', {}).values())


def media_examples(request_or_response):
    return payload_examples(request_or_response['content']['application/json'])


def task(name):
    return TASKS[name]['value']


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def schema_accepts(value, definition):
    """Evaluate the JSON Schema keywords exercised by these focused rejection cases."""
    if '$ref' in definition:
        return schema_accepts(value, schema(definition))
    if 'allOf' in definition and not all(schema_accepts(value, item) for item in definition['allOf']):
        return False
    if 'anyOf' in definition and not any(schema_accepts(value, item) for item in definition['anyOf']):
        return False
    if 'oneOf' in definition and sum(schema_accepts(value, item) for item in definition['oneOf']) != 1:
        return False
    if 'not' in definition and schema_accepts(value, definition['not']):
        return False
    if 'if' in definition:
        branch = 'then' if schema_accepts(value, definition['if']) else 'else'
        if branch in definition and not schema_accepts(value, definition[branch]):
            return False
    if 'const' in definition and value != definition['const']:
        return False
    if 'enum' in definition and value not in definition['enum']:
        return False

    expected_type = definition.get('type')
    if expected_type is not None:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        matches = {
            'object': lambda v: isinstance(v, dict),
            'array': lambda v: isinstance(v, list),
            'string': lambda v: isinstance(v, str),
            'boolean': lambda v: isinstance(v, bool),
            'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
            'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            'null': lambda v: v is None,
        }
        if not any(matches[kind](value) for kind in types):
            return False

    if isinstance(value, dict):
        if not set(definition.get('required', ())) <= value.keys():
            return False
        properties = definition.get('properties', {})
        if definition.get('additionalProperties') is False and value.keys() - properties.keys():
            return False
        return all(schema_accepts(value[key], shape) for key, shape in properties.items() if key in value)
    if isinstance(value, list):
        if len(value) < definition.get('minItems', 0) or len(value) > definition.get('maxItems', float('inf')):
            return False
        return all(schema_accepts(item, definition.get('items', {})) for item in value)
    if isinstance(value, str):
        if len(value) < definition.get('minLength', 0):
            return False
        if 'pattern' in definition and not re.search(definition['pattern'], value):
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < definition.get('minimum', float('-inf')) or value > definition.get('maximum', float('inf')):
            return False
    return True


def test_version_and_public_operations():
    assert SPEC['info']['version'] == '0.8.0'
    assert set(PATHS) == {
        BASE + '/meetings/start', BASE + '/transcripts', BASE + '/tasks/{task_id}',
        BASE + '/meetings/{meeting_id}/minutes/generate', CALLBACK,
    }
    for path, item in PATHS.items():
        methods = set(item) & {'get', 'post', 'put', 'patch', 'delete', 'head', 'options', 'trace'}
        assert methods == ({'get'} if path == BASE + '/tasks/{task_id}' else {'post'}), path
    meeting_ids = [node['meeting_id'] for node in walk(PATHS) if isinstance(node.get('meeting_id'), str)]
    assert meeting_ids and all(meeting_id.startswith('demo-meeting-') for meeting_id in meeting_ids)


def test_callback_uses_its_own_security_scheme_without_global_inheritance():
    def bearer(operation):
        # Exactly one credential, no anonymous {} alternative.
        requirement, = operation['security']
        name, = requirement
        assert requirement[name] == []
        scheme = SPEC['components']['securitySchemes'][name]
        assert (scheme['type'], scheme['scheme'].lower()) == ('http', 'bearer')
        return name

    global_security = SPEC['security']
    callback = PATHS[CALLBACK]['post']
    assert callback['security'] != global_security
    callback_scheme = bearer(callback)
    inbound_scheme = next(iter(global_security[0]))
    assert callback_scheme != inbound_scheme
    for path, item in PATHS.items():
        if path == CALLBACK:
            continue
        method = 'get' if path == BASE + '/tasks/{task_id}' else 'post'
        assert item[method].get('security', global_security) == global_security, path


def test_callback_examples_use_exact_get_terminal_tasks():
    callback = PATHS[CALLBACK]['post']
    assert 'content' not in callback['responses']['204']
    events = list(media_examples(callback['requestBody']))
    terminal = {example['value']['task_id']: example['value'] for example in TASKS.values()
                if example['value']['status'] in {'succeeded', 'failed'}}
    assert events and {event['task']['status'] for event in events} == {'succeeded', 'failed'}
    for event in events:
        assert set(event) == {'schema_version', 'event_id', 'event_seq', 'event_type', 'task'}
        assert event['schema_version'] == '1'
        assert isinstance(event['event_id'], str) and event['event_id'].strip()
        assert type(event['event_seq']) is int and event['event_seq'] >= 1
        assert event['event_type'] in {'main.final', 'supplement.live', 'supplement.final', 'minutes.final'}
        task_payload = event['task']
        assert task_payload == terminal[task_payload['task_id']]
        if task_payload['kind'] == 'main_final_review':
            assert event['event_type'] == 'main.final'
        elif task_payload['kind'] == 'minutes_generate':
            assert event['event_type'] == 'minutes.final'
        elif task_payload['status'] == 'succeeded':
            assert event['event_type'] == ('supplement.final' if task_payload['result']['phase_final'] else 'supplement.live')


def test_start_and_minutes_request_schemas_keep_supplement_state_in_the_right_place():
    start = SCHEMAS['MeetingStartRequest']
    assert 'meeting_info' in start['required']
    start_info = schema(start['properties']['meeting_info'])
    assert 'supplement_used' not in start_info.get('required', [])
    assert 'supplement_used' not in start_info['properties']
    minutes = SCHEMAS['MinutesRequest']
    assert set(minutes['required']) == {'supplement_used'}
    assert minutes['properties']['supplement_used']['const'] is False
    assert 'supplement_used' in SCHEMAS['MeetingInfo']['required']
    assert SCHEMAS['MeetingInfo']['properties']['supplement_used']['type'] == 'boolean'


def test_final_transcript_batches_allow_tail_text_or_empty_close_but_reject_empty_ordinary_batches():
    transcript = SCHEMAS['TranscriptRequest']
    assert transcript['if']['properties']['is_final']['const'] is False
    assert transcript['then']['properties']['segments']['minItems'] == 1
    examples = {
        name: example['value']
        for name, example in PATHS[BASE + '/transcripts']['post']['requestBody']['content']['application/json']['examples'].items()
    }
    for phase in ('main', 'supplement'):
        finals = [payload for payload in examples.values() if payload['phase'] == phase and payload['is_final']]
        assert any(payload['segments'] for payload in finals)
        assert any(not payload['segments'] for payload in finals)
    assert all(payload['segments'] for payload in examples.values() if not payload['is_final'])


def test_coverage_rate_and_auto_minutes_id_follow_phase_finality():
    coverage = SCHEMAS['CoverageResult']
    assert 'coverage_rate' not in coverage['required']
    phase_final = next(branch for branch in coverage['allOf'] if 'phase_final' in branch['if']['properties'])
    assert phase_final['then']['required'] == ['coverage_rate']
    assert phase_final['else']['not']['required'] == ['coverage_rate']
    task_schema = SCHEMAS['TaskCoverageSucceeded']
    next_minutes = task_schema['properties']['next_minutes_task_id']
    assert next_minutes['type'] == 'string' and next_minutes['minLength'] == 1
    auto_minutes = task_schema['allOf'][1]
    assert auto_minutes['then']['required'] == ['next_minutes_task_id']
    assert auto_minutes['else']['not']['required'] == ['next_minutes_task_id']


def test_schema_constraints_accept_valid_states_and_reject_invalid_transitions():
    start = payload_examples(START_REQUEST['content']['application/json'])
    start_example = next(start)
    start_schema = request_schema(BASE + '/meetings/start')
    assert schema_accepts(start_example, start_schema)
    invalid_start = copy.deepcopy(start_example)
    invalid_start['meeting_info']['supplement_used'] = False
    assert not schema_accepts(invalid_start, start_schema)

    minutes_schema = request_schema(BASE + '/meetings/{meeting_id}/minutes/generate')
    assert schema_accepts({'supplement_used': False}, minutes_schema)
    assert not schema_accepts({}, minutes_schema)
    assert not schema_accepts({'supplement_used': True}, minutes_schema)

    transcript_schema = request_schema(BASE + '/transcripts')
    transcript_examples = PATHS[BASE + '/transcripts']['post']['requestBody']['content']['application/json']['examples']
    ordinary = transcript_examples['mainBatch']['value']
    assert schema_accepts(ordinary, transcript_schema)
    empty_ordinary = copy.deepcopy(ordinary)
    empty_ordinary['segments'] = []
    assert not schema_accepts(empty_ordinary, transcript_schema)
    final_empty = transcript_examples['supplementFinal']['value']
    assert schema_accepts(final_empty, transcript_schema)

    live = copy.deepcopy(task('supplementLiveResult')['result'])
    final = copy.deepcopy(task('supplementResult')['result'])
    assert schema_accepts(live, SCHEMAS['CoverageResult'])
    assert schema_accepts(final, SCHEMAS['CoverageResult'])
    live['coverage_rate'] = 0.5
    assert not schema_accepts(live, SCHEMAS['CoverageResult'])
    final.pop('coverage_rate')
    assert not schema_accepts(final, SCHEMAS['CoverageResult'])

    coverage_schema = SCHEMAS['TaskCoverageSucceeded']
    assert schema_accepts(task('mainAllCovered'), coverage_schema)
    assert schema_accepts(task('mainResultWithOmissions'), coverage_schema)
    assert schema_accepts(task('supplementLiveResult'), coverage_schema)
    assert schema_accepts(task('supplementResult'), coverage_schema)
    invalid_auto = copy.deepcopy(task('mainResultWithOmissions'))
    invalid_auto['next_minutes_task_id'] = 'task-unexpected-minutes'
    assert not schema_accepts(invalid_auto, coverage_schema)
    missing_auto = copy.deepcopy(task('mainAllCovered'))
    del missing_auto['next_minutes_task_id']
    assert not schema_accepts(missing_auto, coverage_schema)

    events = PATHS[CALLBACK]['post']['requestBody']['content']['application/json']['examples']
    event_schema = SCHEMAS['TaskResultEvent']
    assert all(schema_accepts(example['value'], event_schema) for example in events.values())
    live_event = copy.deepcopy(events['supplementLiveResult']['value'])
    live_event['event_type'] = 'supplement.final'
    assert not schema_accepts(live_event, event_schema)
    invalid_envelope = copy.deepcopy(events['minutesResult']['value'])
    invalid_envelope['event_seq'] = 0
    assert not schema_accepts(invalid_envelope, event_schema)
    invalid_envelope['event_seq'] = 1
    invalid_envelope.pop('event_type')
    assert not schema_accepts(invalid_envelope, event_schema)

    failed_supplement = copy.deepcopy(events['minutesFailed']['value'])
    failed_supplement['task']['kind'] = 'supplement_review'
    for event_type in ('supplement.live', 'supplement.final'):
        failed_supplement['event_type'] = event_type
        assert schema_accepts(failed_supplement, event_schema)


def test_required_speaker_field():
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
    for case in ('mainResult', 'mainAllCovered', 'supplementLiveResult', 'supplementResult',
                 'minutesResult', 'minutesWithSupplement', 'minutesAutoMain'):
        assert task(case) in blocks
    for schema in SCHEMAS.values():
        for field in schema.get('properties', {}).values():
            assert re.search(r'[\u4e00-\u9fff]', field['description']) and 'example' in field


def test_task_query_examples_only_include_fields_for_their_status():
    common = {'meeting_id', 'task_id', 'kind', 'status'}
    extras = {
        'queued': set(),
        'running': set(),
        'succeeded': {'result', 'processing_duration_ms'},
        'failed': {'error_code', 'retryable', 'processing_duration_ms'},
    }
    payloads = [example['value'] for example in TASKS.values()]
    assert {payload['status'] for payload in payloads} == set(extras)
    for payload in payloads:
        expected = common | extras[payload['status']]
        if payload['status'] == 'succeeded' and payload['kind'] in {'main_final_review', 'supplement_review'}:
            result = payload['result']
            auto_minutes = (result['phase_scope'] == 'main' and not result['omitted_rule_ids']) or (
                result['phase_scope'] == 'main_and_supplement' and result['phase_final'])
            if auto_minutes:
                expected.add('next_minutes_task_id')
            assert ('next_minutes_task_id' in payload) == auto_minutes
            assert bool('coverage_rate' in result) == result['phase_final']
            if not result['phase_final']:
                assert result['phase_scope'] == 'main_and_supplement'
        assert set(payload) == expected
        if 'processing_duration_ms' in payload:
            assert type(payload['processing_duration_ms']) is int and payload['processing_duration_ms'] >= 0
        if payload['status'] == 'succeeded':
            assert bool('minutes' in payload['result']) == (payload['kind'] == 'minutes_generate')
    assert 'confidence' not in SCHEMAS['RuleResult']['properties']


def test_minutes_group_rule_topics_under_a_single_stage():
    result = task('minutesWithSupplement')['result']['minutes']
    assert len([stage for stage in result['sections'] if stage['sop_stage'] == '协作确认']) == 1
    coordination = next(stage for stage in result['sections'] if stage['sop_stage'] == '协作确认')
    assert [topic['rule_id'] for topic in coordination['topics']] == ['demo-equipment', 'demo-duty']
    blocks = [block for topic in coordination['topics'] for block in topic['blocks']]
    assert all(block['title'] for block in blocks if block['kind'] in {'qa', 'case'})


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
        if coverage['phase_final']:
            assert coverage['coverage_rate'] == coverage['covered_rule_count'] / len(rules)
        else:
            assert coverage['phase_scope'] == 'main_and_supplement'
            assert 'coverage_rate' not in coverage

        if 'minutes' not in result:
            continue
        minutes = result['minutes']
        expected_supplement = [r['rule_id'] for r in coverage['rules'] if r['covered_by'] == 'supplement' and r['rule_id'] in result['main_omitted_rule_ids']]
        main_topics = [topic for stage in minutes['sections'] for topic in stage['topics']]
        supplement_topics = [topic for stage in minutes['supplement_sections'] for topic in stage['topics']]
        assert [topic['rule_id'] for topic in supplement_topics] == expected_supplement
        assert not set(omitted_ids) & {topic['rule_id'] for topic in main_topics}
        stages_by_rule = {rule['id']: rule['sopStage'] for rule in rules}
        for section_key, phase in [('sections', 'main'), ('supplement_sections', 'supplement')]:
            for stage in minutes[section_key]:
                for topic in stage['topics']:
                    if topic['rule_id'] is not None:
                        assert stage['sop_stage'] == stages_by_rule[topic['rule_id']]
                    for block in topic['blocks']:
                        assert block['evidence']
                        for evidence in block['evidence']:
                            assert evidence['phase'] == phase
                            check_evidence(meeting_id, evidence)
                        for turn in block.get('turns', []):
                            assert turn['evidence'] and 'speaker_id' not in turn
                            for evidence in turn['evidence']:
                                assert evidence['phase'] == phase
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
    blocks = [block for stage in minutes['minutes']['sections']
              for topic in stage['topics'] for block in topic['blocks']]
    assert any(b['kind'] == 'case' and b['title'] for b in blocks)
    qa = [b for b in blocks if b['kind'] == 'qa']
    assert {b['source_mode'] for b in qa} == {'dialogue', 'summarized'}
    assert any([t['role'] for t in b['turns']] == ['question'] for b in qa)
    assert any([t['role'] for t in b['turns']].count('answer') >= 2 for b in qa)
    assert 'result' not in task('minutesFailed') and task('minutesFailed')['retryable']


def test_sop_rule_schema_accepts_dynamic_and_optional_associated_risk_point():
    rule_schema = SCHEMAS['SopRule']
    base_example = copy.deepcopy(next(media_examples(START_REQUEST))['rules'][0])
    assert schema_accepts(base_example, rule_schema)

    dynamic_plain = {**base_example, 'id': 'sop-dyn-01', 'ruleType': 'dynamic', 'itemCategory': '服务地图'}
    assert schema_accepts(dynamic_plain, rule_schema)
    assert schema_accepts({**dynamic_plain, 'associatedRiskPoint': '颠簸风险'}, rule_schema)
    assert schema_accepts({**dynamic_plain, 'associatedRiskPoint': None}, rule_schema)
    assert not schema_accepts({**dynamic_plain, 'ruleType': 'unknown'}, rule_schema)
