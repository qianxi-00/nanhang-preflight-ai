import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator


QA_DOCS = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'qa'
ASK = '/api/v1/qa/ask'
FAQS = '/api/v1/qa/sync/faqs'
DOCUMENTS = '/api/v1/qa/sync/documents'
CALLBACK = '/api/v1/qa-provider/document-status'
CHINESE = re.compile(r'[\u4e00-\u9fff]')


def load_contract():
    return json.loads((QA_DOCS / 'openapi.json').read_text(encoding='utf-8'))


def resolve(contract, item):
    if '$ref' in item:
        _, _, group, name = item['$ref'].split('/')
        return contract['components'][group][name]
    return item


def operations(contract):
    for path in contract['paths'].values():
        for verb in ('get', 'post', 'put', 'delete'):
            if verb in path:
                yield path[verb]


def parse_stream(value):
    assert value.endswith('\n\n')
    frames = []
    for block in value.strip().split('\n\n'):
        event, data = block.splitlines()
        assert event.startswith('event: ') and data.startswith('data: ')
        frames.append({'event': event.removeprefix('event: '), 'data': json.loads(data.removeprefix('data: '))})
    return frames


def test_online_qa_operations_and_credentials():
    contract = load_contract()
    paths = contract['paths']
    assert contract['openapi'] == '3.1.0'
    assert contract['info']['version'] == '0.8.0'
    expected = {path: {'post'} for path in (ASK, '/api/v1/qa/suggestions', FAQS, DOCUMENTS, CALLBACK)}
    expected['/api/v1/qa/readiness'] = {'get'}
    assert set(paths) == expected.keys()
    for path, verbs in expected.items():
        assert set(paths[path]) & {'get', 'post', 'put', 'delete', 'patch'} == verbs
        credential = 'ProviderBearer' if path.startswith('/api/v1/qa-provider/') else 'AlgorithmBearer'
        for verb in verbs:
            assert paths[path][verb]['security'] == [{credential: []}]
    ask_schema = contract['components']['schemas']['AskRequest']
    assert set(ask_schema['properties']) == set(ask_schema['required']) == {'session_id', 'request_id', 'question'}


def validator(contract, schema):
    # Keep local OpenAPI component references in scope for the JSON Schema evaluator.
    return Draft202012Validator({'components': contract['components'], **schema})


def request_media(contract, path):
    return contract['paths'][path]['post']['requestBody']['content']['application/json']


@pytest.mark.parametrize(('path', 'id_key', 'fields'), [
    (FAQS, 'faq_id', {'question': '在哪里查看手册？', 'answer': '在资料页。'}),
    (DOCUMENTS, 'document_id', {'file_name': '手册.pdf', 'file_url': 'https://files.example.com/immutable/123', 'category': '操作指导'}),
])
@pytest.mark.parametrize('operation', ['create', 'update', 'enable', 'disable', 'delete'])
def test_sync_operation_matrix(path, id_key, fields, operation):
    contract = load_contract()
    schema = resolve(contract, request_media(contract, path)['schema'])
    item_schema = resolve(contract, schema['properties']['items']['items'])
    batch = validator(contract, schema)
    identity = {id_key: 'demo', 'operation': operation, 'version': 'v12'}
    writes_content = operation in ('create', 'update')
    item = identity | fields if writes_content else identity
    batch.validate({'items': [item]})
    assert sum(validator(contract, branch).is_valid(item) for branch in item_schema['oneOf']) == 1
    for key in item:
        assert not batch.is_valid({'items': [{k: v for k, v in item.items() if k != key}]}), key
        for blank in ('', ' \t\n', '\u3000', None):
            assert not batch.is_valid({'items': [item | {key: blank}]}), (key, blank)
    batch.validate({'items': [item | {'version': 'v999999999'}]})
    invalid_fields = [
        {'operation': 'upsert'}, {'version': 'v0'}, {'version': 'v01'}, {'version': 12},
        {'version': 'v1000000000'}, {'enabled': True}, {'sha256': 'a' * 64},
    ]
    for invalid in invalid_fields:
        assert not batch.is_valid({'items': [item | invalid]}), invalid
    if writes_content and path == FAQS:
        batch.validate({'items': [item | {'keywords': ['手册'], 'category': '指导'}]})
    if writes_content and path == DOCUMENTS:
        batch.validate({'items': [item | {'file_url': 'http://files.example.com:8080/123?sig=sample'}]})
        for url in ('ftp://files.example.com/123', 'http:///123', 'http://user@files.example.com/123',
                    'http://files.example.com/123#page=2'):
            assert not batch.is_valid({'items': [item | {'file_url': url}]}), url
    if not writes_content:
        for key, value in (fields | {'category': '指导', 'keywords': ['手册']}).items():
            assert not batch.is_valid({'items': [item | {key: value}]}), key


@pytest.mark.parametrize(('path', 'id_key'), [(FAQS, 'faq_id'), (DOCUMENTS, 'document_id')])
def test_batch_envelope_and_item_receipts(path, id_key):
    contract = load_contract()
    request = validator(contract, request_media(contract, path)['schema'])
    identity = {id_key: 'demo', 'version': 'v3'}
    for malformed in ({}, [], {'items': []}, {'items': identity}):
        assert not request.is_valid(malformed), malformed
    media = contract['paths'][path]['post']['responses']['200']['content']['application/json']
    response = validator(contract, media['schema'])
    ok = identity | {'result': 'ok'}
    retry = identity | {'result': 'retry', 'expected_version': 'v2'}
    error = {'result': 'error', 'message': '无效操作'}
    response.validate({'items': [ok, retry, error | identity, error]})
    for invalid in ({'result': 'ok'}, {'result': 'retry', 'expected_version': 'v2'}, identity | {'result': 'retry'},
                    ok | {'message': 'unexpected'}, identity | {'result': 'error'}, error | {'message': '  '},
                    retry | {'expected_version': 'v0'}, error | {'expected_version': 'v2'}, ok | {'result': 'completed'}):
        assert not response.is_valid({'items': [invalid]}), invalid


def test_file_metadata_examples_keep_the_immutable_url_and_callback_content_version():
    contract = load_contract()
    examples = request_media(contract, DOCUMENTS)['examples']
    replacement, metadata, category_only = (examples[name]['value']['items'][0] for name in ('replace', 'metadata', 'categoryOnly'))
    assert [item['operation'] for item in (replacement, metadata, category_only)] == ['update'] * 3
    assert replacement['document_id'] == metadata['document_id'] == category_only['document_id']
    assert replacement['file_url'] == metadata['file_url'] == category_only['file_url']
    assert replacement['file_name'] != metadata['file_name'] == category_only['file_name']
    assert replacement['category'] != metadata['category'] != category_only['category']
    assert [item['version'] for item in (replacement, metadata, category_only)] == ['v3', 'v4', 'v5']
    completed = request_media(contract, CALLBACK)['examples']['completed']['value']
    assert (completed['document_id'], completed['version']) == (replacement['document_id'], replacement['version'])


def test_callback_accepts_only_algorithm_states_and_attaches_errors_only_to_failures():
    contract = load_contract()
    operation = contract['paths'][CALLBACK]['post']
    assert 'content' not in operation['responses']['204']
    media = request_media(contract, CALLBACK)
    status = validator(contract, media['schema'])
    identity = {'document_id': 'demo', 'version': 'v3'}
    error = {'code': 'PARSE_FAILED', 'message': '解析失败'}
    for state in ('processing', 'completed'):
        status.validate(identity | {'status': state})
        assert not status.is_valid(identity | {'status': state, 'error': error})
    failed = identity | {'status': 'failed'}
    status.validate(failed | {'error': error})
    for invalid in (failed, failed | {'error': {}}, failed | {'error': {'code': 'PARSE_FAILED'}},
                    failed | {'error': {'message': '解析失败'}}, identity | {'status': 'pending'},
                    {'items': [failed | {'error': error}]}, {'status': 'completed'}):
        assert not status.is_valid(invalid), invalid
    assert {e['value']['status'] for e in media['examples'].values()} == {'processing', 'completed', 'failed'}


def test_fields_have_chinese_descriptions():
    contract = load_contract()
    fields = list(contract['components']['schemas']['AskRequest']['properties'].values())
    fields.extend(contract['components'].get('parameters', {}).values())
    for operation in operations(contract):
        fields.extend(resolve(contract, item) for item in operation.get('parameters', []))
        for item in operation['responses'].values():
            fields.extend(resolve(contract, header) for header in resolve(contract, item).get('headers', {}).values())
    for field in fields:
        assert CHINESE.search(field.get('description', '')), field


def test_http_operations_include_payload_examples():
    contract = load_contract()
    for operation in operations(contract):
        payloads = [resolve(contract, response) for response in operation['responses'].values()]
        if 'requestBody' in operation:
            payloads.append(resolve(contract, operation['requestBody']))
        for payload in payloads:
            for media in payload.get('content', {}).values():
                examples = [media['example']] if 'example' in media else [ex['value'] for ex in media['examples'].values()]
                assert examples, operation['operationId']
                for value in examples:
                    validator(contract, media['schema']).validate(value)


def test_sse_examples_keep_answers_citations_and_markdown_consistent():
    contract = load_contract()
    ask = contract['paths'][ASK]['post']
    examples = ask['responses']['200']['content']['text/event-stream']['examples']
    events = ask['responses']['200']['content']['text/event-stream']['x-sse-events']
    assert set(events) == {'progress', 'delta', 'done'}
    requests = ask['requestBody']['content']['application/json']['examples']
    first, follow_up = (requests[name]['value'] for name in ('first', 'followUp'))
    assert first['session_id'] == follow_up['session_id']
    assert first['request_id'] != follow_up['request_id']

    streams = {}
    for name, item in examples.items():
        frames = parse_stream(item['value'])
        streams[name] = frames
        assert {frame['event'] for frame in frames} <= events.keys()
        assert frames[0] == {'event': 'progress', 'data': {'stage': 'faq_match'}}
        assert [frame['event'] for frame in frames].count('done') == 1
        assert frames[-1]['event'] == 'done'
        result = frames[-1]['data']
        deltas = [frame['data']['text'] for frame in frames if frame['event'] == 'delta']
        if result['status'] in {'faq_answered', 'supported', 'partially_supported'}:
            assert ''.join(deltas) == result['answer']
            assert result['sources']
        else:
            assert deltas == result['sources'] == []
        assert bool(result['uncovered']) == (result['status'] == 'partially_supported')
        assert ('error' in result) == (result['status'] == 'failed')
        positions = {int(number) for number in re.findall(r'\[(\d+)\]', result['answer'])}
        documents = [source for source in result['sources'] if source['type'] == 'document']
        assert positions == set(range(1, len(documents) + 1))
        for source in documents:
            assert source['quote'] and source['preview_url']
            if source['format'] == 'pdf':
                assert source['page'] >= 1
            if source['format'] in {'md', 'txt'}:
                assert 1 <= source['start_line'] <= source['end_line']

    markdown = (QA_DOCS / 'api.md').read_text(encoding='utf-8')
    markdown_examples = [json.loads(block) for block in re.findall(r'^```json\n(.*?)\n```', markdown, re.M | re.S)]
    assert streams['partial'] in markdown_examples
    for name in ('faq', 'failed'):
        assert streams[name][-1]['data'] in markdown_examples
    assert streams['partial'][-1]['data']['request_id'] == first['request_id']
    assert streams['faq'][-1]['data']['request_id'] == follow_up['request_id']


def test_supported_and_partially_supported_done_schema_accepts_faq_and_mixed_sources():
    contract = load_contract()
    done_validator = validator(contract, contract['components']['schemas']['Done'])
    faq_src = {'type': 'faq', 'faq_id': 'faq-demo', 'version': 'v3'}
    doc_src = {
        'type': 'document', 'document_id': 'doc-demo', 'version': 'v1', 'title': '手册.pdf',
        'format': 'pdf', 'page': 2, 'quote': '进入演示记录页即可查看。',
        'preview_url': 'http://files.example.com:8080/qa/doc-demo/v1.pdf',
    }
    done_validator.validate({
        'request_id': 'ask-faq-ev', 'status': 'supported', 'answer': '补充会议时效为 1 小时。[1]',
        'sources': [faq_src], 'uncovered': [],
    })
    done_validator.validate({
        'request_id': 'ask-mixed', 'status': 'partially_supported', 'answer': '结论一。[1]\n\n结论二。[2]\n\n资料未覆盖：其余细节。',
        'sources': [doc_src, faq_src], 'uncovered': ['其余细节'],
    })
    assert not done_validator.is_valid({
        'request_id': 'ask-bad-faq-ans', 'status': 'faq_answered', 'answer': '标准答案。',
        'sources': [doc_src], 'uncovered': [],
    })
