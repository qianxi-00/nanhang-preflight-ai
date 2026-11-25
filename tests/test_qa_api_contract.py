import json
import re
from pathlib import Path


OPENAPI_PATH = Path(__file__).resolve().parents[1] / 'docs' / 'modules' / 'qa' / 'openapi.json'
MESSAGES = '/api/v1/qa/conversations/{conversation_id}/messages'
CHINESE = re.compile(r'[\u4e00-\u9fff]')
OFFLINE_MESSAGE = '对不起，您当前处于离线状态，知识问答暂不可用。'


def load_contract():
    return json.loads(OPENAPI_PATH.read_text(encoding='utf-8'))


def resolve(contract, item):
    if '$ref' in item:
        item = contract['components'][item['$ref'].split('/')[-2]][item['$ref'].split('/')[-1]]
    return item


def parse_stream(value):
    assert value.endswith('\n\n')
    frames = []
    for block in value.strip().split('\n\n'):
        fields = dict(line.split(': ', 1) for line in block.splitlines())
        fields['data'] = json.loads(fields['data'])
        frames.append(fields)
    return frames


def test_fields_have_chinese_descriptions_and_examples():
    contract = load_contract()
    fields = [
        *contract['components']['parameters'].values(),
        *(header for path in contract['paths'].values() for verb in ('get', 'post')
          for response in path.get(verb, {}).get('responses', {}).values()
          for header in resolve(contract, response).get('headers', {}).values()),
    ]

    def collect_fields(item):
        if isinstance(item, dict):
            if item.get('type') == 'object':
                fields.extend(item.get('properties', {}).values())
            for value in item.values():
                collect_fields(value)
        elif isinstance(item, list):
            for value in item:
                collect_fields(value)

    collect_fields(contract['components']['schemas'])
    for field in fields:
        assert CHINESE.search(field.get('description', '')), field
        assert 'example' in field, field


def test_http_operations_include_payload_examples():
    contract = load_contract()
    for path in contract['paths'].values():
        for verb in ('get', 'post'):
            if verb not in path:
                continue
            operation = path[verb]
            payloads = [resolve(contract, response) for response in operation['responses'].values()]
            if verb == 'post':
                payloads.append(operation['requestBody'])
            for payload in payloads:
                for media in payload.get('content', {}).values():
                    assert media['examples'], operation['operationId']
                    assert all('value' in example for example in media['examples'].values())


def test_stream_examples_keep_answers_and_citations_consistent():
    contract = load_contract()
    message = contract['paths'][MESSAGES]['post']
    examples = message['responses']['200']['content']['text/event-stream']['examples']
    requests = message['requestBody']['content']['application/json']['examples']
    for name, example in examples.items():
        frames = parse_stream(example['value'])
        assert [int(frame['id']) for frame in frames] == list(range(1, len(frames) + 1))
        assert frames[0]['event'] == 'accepted'
        assert [frame['event'] for frame in frames].count('done') == 1
        assert frames[-1]['event'] == 'done'
        result = frames[-1]['data']
        sources = {}
        deltas = []
        for frame in frames:
            data = frame['data']
            if frame['event'] == 'source':
                assert data['source_id'] not in sources
                sources[data['source_id']] = data
            if frame['event'] == 'answer_delta':
                assert set(data['source_ids']) <= sources.keys()
                deltas.append(data['text'])
        assert list(sources.values()) == result['sources']
        if deltas:
            assert ''.join(deltas) == result['answer']
        request = requests[{'faq': 'offlineFaq', 'partial': 'online'}.get(name, name)]['value']
        assert frames[0]['data']['request_id'] == request['request_id']
        if request['network_mode'] == 'offline':
            assert result['status'] in {'faq_answered', 'offline_faq_miss'}
            assert all(source['kind'] == 'faq' for source in sources.values())
            assert all(frame['data']['stage'] == 'faq_match' for frame in frames if frame['event'] == 'progress')

    assert parse_stream(examples['offlineMiss']['value'])[-1]['data']['answer'] == OFFLINE_MESSAGE
    resume = contract['paths'][f'{MESSAGES}/{{turn_id}}/events']['get']
    resumed_frames = resume['responses']['200']['content']['text/event-stream']['examples']['resume']
    assert parse_stream(resumed_frames['value']) == parse_stream(examples['partial']['value'])[3:]


def test_device_with_no_snapshot_records_only_the_offline_prompt():
    contract = load_contract()
    path = MESSAGES.removesuffix('/messages') + '/offline-messages'
    operation = contract['paths'][path]['post']
    request = operation['requestBody']['content']['application/json']['examples']['noSnapshot']['value']
    response = operation['responses']['201']['content']['application/json']['examples']['noSnapshot']['value']
    assert request['snapshot_version'] is None
    assert 'selected_faq_id' not in request
    assert response['request_id'] == request['request_id']
    assert response['execution'] == 'device_cache'
    assert response['result']['status'] == 'offline_faq_miss'
    assert response['result']['answer'] == OFFLINE_MESSAGE
    assert response['result']['sources'] == []
