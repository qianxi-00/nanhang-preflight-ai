import json
import re
from pathlib import Path


QA_DOCS = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'qa'
ASK = '/api/v1/qa/ask'
DOCUMENT = '/api/v1/qa/documents/{document_id}/versions/{version}'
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
    expected = {
        ASK: {'post'},
        '/api/v1/qa/suggestions': {'post'},
        DOCUMENT: {'put', 'delete'},
        '/api/v1/qa-provider/snapshot': {'get'},
        '/api/v1/qa-provider/document-status': {'post'},
    }
    assert set(paths) == expected.keys()
    for path, verbs in expected.items():
        assert set(paths[path]) & {'get', 'post', 'put', 'delete', 'patch'} == verbs
        credential = 'ProviderBearer' if path.startswith('/api/v1/qa-provider/') else 'AlgorithmBearer'
        for verb in verbs:
            assert paths[path][verb]['security'] == [{credential: []}]
    ask_schema = contract['components']['schemas']['AskRequest']
    assert set(ask_schema['properties']) == set(ask_schema['required']) == {'session_id', 'request_id', 'question'}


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
                if 'example' not in media:
                    assert media['examples'], operation['operationId']
                    assert all('value' in example for example in media['examples'].values())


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
