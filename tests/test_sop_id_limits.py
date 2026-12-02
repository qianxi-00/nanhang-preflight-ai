"""Check bounded public IDs at the HTTP and published JSON Schema boundaries."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings


BASE = '/api/v1/sop'
HEADERS = {'Authorization': 'Bearer synthetic-id-limit-token'}
PRIVATE_TEXT = 'SYNTHETIC_PRIVATE_TRANSCRIPT_DO_NOT_ECHO'
SPEC = json.loads((Path(__file__).resolve().parents[1] / 'docs/modules/sop_review/openapi.json')
                  .read_text(encoding='utf-8'))
ID_FIELDS = [
    ('meetings/start', ('meeting_id',)),
    ('transcripts', ('meeting_id',)),
    ('transcripts', ('batch_id',)),
    ('transcripts', ('segments', 0, 'segment_id')),
]


def start_payload(protocol, meeting_id):
    payload = {
        'meeting_id': meeting_id,
        'rules': [{
            'id': 'synthetic-rule', 'name': '确认岗位', 'sopStage': '协作确认', 'itemCategory': '协作确认',
            'ruleType': 'base', 'slot': '强制必讲', 'riskLevel': '中', 'coverageMode': 'any',
            'recognitionPoints': [{'name': '核对岗位', 'description': '明确负责核对的岗位'}],
            'recognitionPrompt': PRIVATE_TEXT, 'source': '合成样本', 'schemaVersion': 'sop-v3', 'enabled': True,
        }],
    }
    if protocol == '0.8.0':
        payload['meeting_info'] = {'flight_no': 'SYN01', 'flight_date': '2026-12-01'}
    return payload


def transcript_payload(meeting_id):
    return {
        'meeting_id': meeting_id, 'phase': 'main', 'batch_id': 'synthetic-batch', 'is_final': False,
        'segments': [{'segment_id': 'synthetic-segment', 'seq': 1, 'text': PRIVATE_TEXT, 'speaker_id': None}],
    }


def set_field(payload, location, value):
    node = payload
    for key in location[:-1]:
        node = node[key]
    node[location[-1]] = value


def assert_invalid(response, meeting_id):
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {'code', 'message', 'meeting_id', 'request_id', 'next_expected_seq'}
    assert body['code'] in {'INVALID_RULE', 'INVALID_REQUEST'}
    assert body['meeting_id'] == meeting_id
    assert body['request_id'].startswith('req-')
    assert body['next_expected_seq'] is None
    assert PRIVATE_TEXT not in response.text


@pytest.fixture(params=['0.7.0', '0.8.0'])
def api(request, tmp_path):
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "ids.db"}',
                        service_token=HEADERS['Authorization'].removeprefix('Bearer '), qa_enabled=False)
    with TestClient(create_app(settings, protocol=request.param), headers=HEADERS) as client:
        yield client, request.param


@pytest.mark.parametrize('unit', ['x', '\U00020bb7'], ids=['ascii', 'four-byte-unicode'])
@pytest.mark.parametrize('length', [256, 257])
@pytest.mark.parametrize(('endpoint', 'location'), ID_FIELDS)
def test_body_id_character_limits(api, unit, length, endpoint, location):
    client, protocol = api
    identifier = unit * length
    payload = (start_payload(protocol, 'synthetic-meeting') if endpoint == 'meetings/start'
               else transcript_payload('synthetic-meeting'))
    set_field(payload, location, identifier)
    if endpoint == 'transcripts' and not (location == ('meeting_id',) and length == 257):
        opened = client.post(BASE + '/meetings/start', json=start_payload(protocol, payload['meeting_id']))
        assert opened.status_code == 201

    response = client.post(f'{BASE}/{endpoint}', json=payload)
    if length == 257:
        meeting_id = None if location == ('meeting_id',) else payload['meeting_id']
        assert_invalid(response, meeting_id)
        assert identifier not in response.text
    else:
        assert response.status_code == (201 if endpoint == 'meetings/start' else 200)
        assert response.json()['meeting_id'] == payload['meeting_id']
        if endpoint == 'transcripts':
            assert response.json()['batch_id'] == payload['batch_id']
            assert client.post(BASE + '/transcripts', json=payload).json()['ack'] == 'duplicate'


@pytest.mark.parametrize('unit', ['x', '\U00020bb7'], ids=['ascii', 'four-byte-unicode'])
@pytest.mark.parametrize('length', [256, 257])
def test_path_meeting_id_character_limits_and_private_errors(api, unit, length):
    client, protocol = api
    identifier = unit * length
    routes = [('minutes/generate', {'supplement_used': False})]
    if protocol == '0.7.0':
        routes = [
            ('main/end', {'last_seq': 0}),
            ('minutes/generate', {'meeting_info': {
                'flight_no': PRIVATE_TEXT, 'flight_date': '2026-12-01', 'supplement_used': False,
            }}),
        ]
    for suffix, payload in routes:
        path = f'{BASE}/meetings/{identifier}/{suffix}'
        response = client.post(path, json=payload)
        if length == 256:
            assert response.status_code == 404
            assert response.json()['code'] == 'MEETING_NOT_FOUND'
            assert response.json()['meeting_id'] == identifier
        else:
            assert_invalid(response, None)
            assert identifier not in response.text
            invalid_body = client.post(path, json={'unexpected': PRIVATE_TEXT, 'meeting_id': 'body-fallback'})
            assert_invalid(invalid_body, None)
            assert identifier not in invalid_body.text


@pytest.mark.parametrize('unit', ['x', '\U00020bb7'], ids=['ascii', 'four-byte-unicode'])
def test_rule_ids_and_business_text_keep_their_existing_limits(api, unit):
    client, protocol = api
    long_value = unit * 257
    payload = start_payload(protocol, 'synthetic-long-text')
    payload['rules'][0]['id'] = long_value
    payload['rules'][0]['name'] = long_value
    payload['rules'][0]['recognitionPoints'][0]['name'] = long_value
    assert client.post(BASE + '/meetings/start', json=payload).status_code == 201
    batch = transcript_payload(payload['meeting_id'])
    batch['segments'][0].update(text=long_value, speaker_id=long_value)
    assert client.post(BASE + '/transcripts', json=batch).status_code == 200


@pytest.mark.parametrize('unit', ['x', '\U00020bb7'], ids=['ascii', 'four-byte-unicode'])
@pytest.mark.parametrize('length', [256, 257])
@pytest.mark.parametrize(('endpoint', 'location'), ID_FIELDS)
def test_published_request_schema_matches_id_character_limits(unit, length, endpoint, location):
    payload = (start_payload('0.8.0', 'synthetic-meeting') if endpoint == 'meetings/start'
               else transcript_payload('synthetic-meeting'))
    set_field(payload, location, unit * length)
    schema = SPEC['paths'][f'{BASE}/{endpoint}']['post']['requestBody']['content']['application/json']['schema']
    validator = Draft202012Validator({**schema, 'components': SPEC['components']})
    assert validator.is_valid(payload) is (length == 256)


@pytest.mark.parametrize('unit', ['x', '\U00020bb7'], ids=['ascii', 'four-byte-unicode'])
@pytest.mark.parametrize('length', [256, 257])
def test_published_path_schema_matches_meeting_id_character_limit(unit, length):
    operation = SPEC['paths'][BASE + '/meetings/{meeting_id}/minutes/generate']['post']
    parameter, = [item for item in operation['parameters'] if item['name'] == 'meeting_id']
    assert Draft202012Validator(parameter['schema']).is_valid(unit * length) is (length == 256)
