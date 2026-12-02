import json
from dataclasses import replace

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.model import ChatModel, ModelFailure
from tools.sop_coverage.config import ModelConfig
from tools.sop_coverage.judge import ChatError, HttpChatClient, Judge
from tools.sop_coverage.models import Point, Rule, Segment


VERSION = '49c78d56-1b10-4b6b-994a-bfe3629499a7'
BASE = 'https://dify.example.test/gateway/v1'
PROFILE = 'synthetic-profile-v1'
USAGE = {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}


@pytest.fixture
def coverage_config(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv('SOP_COVERAGE_CONCURRENCY', raising=False)
    monkeypatch.delenv('SOP_COVERAGE_MAX_TOKENS', raising=False)
    monkeypatch.setenv('MODEL_BACKEND', 'dify_workflow')
    monkeypatch.setenv('MODEL_NAME', 'synthetic-model')
    monkeypatch.setenv('DIFY_BASE_URL', BASE)
    monkeypatch.setenv('DIFY_API_KEY', 'synthetic-app-key')
    monkeypatch.setenv('DIFY_WORKFLOW_ID', VERSION)
    monkeypatch.setenv('DIFY_PROFILE_ID', PROFILE)
    return ModelConfig.from_env


def configured(**overrides):
    return Settings(**(dict(
        _env_file=None, model_backend='dify_workflow', model_base_url='', model_api_key='',
        model_name='synthetic-model', dify_base_url=BASE, dify_api_key='synthetic-app-key',
        dify_workflow_id=VERSION, dify_profile_id=PROFILE, dify_ca_file='',
        v07_model_unix_socket='', v07_model_structure='auto', v07_model_thinking=None,
    ) | overrides))


def envelope(text='{"ok":true}', *, workflow_id=VERSION, **outputs):
    return {
        'task_id': 'synthetic-task', 'workflow_run_id': 'synthetic-run',
        'data': {'workflow_id': workflow_id, 'status': 'succeeded', 'outputs': {
            'text': text, 'finish_reason': 'stop', 'usage': dict(USAGE),
            'contract_version': 'nanhang-model-v1', 'profile_id': PROFILE, **outputs,
        }},
    }


def test_legacy_chat_model_can_select_dify():
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json=envelope())

    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as http:
        model = ChatModel(configured(model_timeout_seconds=17, v07_model_output_tokens=512), http_client=http)
        assert model('合成系统', {'sample': '中文'}) == {'ok': True}
        assert model('合成系统', {'sample': '第二次'}) == {'ok': True}
    assert len(sent) == 2
    request = sent[0]
    body = json.loads(request.content)
    assert str(request.url) == f'{BASE}/workflows/{VERSION}/run'
    assert request.headers['authorization'] == 'Bearer synthetic-app-key'
    assert body['inputs']['system_prompt'].startswith('合成系统')
    assert 'JSON' in body['inputs']['system_prompt']
    assert json.loads(body['inputs']['user_content']) == {'sample': '中文'}
    assert body['inputs']['output_tokens'] == 512
    phases = request.extensions['timeout']
    assert set(phases) == {'connect', 'read', 'write', 'pool'}
    assert len(set(phases.values())) == 1 and 0 < phases['read'] <= 17


@pytest.mark.parametrize('response', [
    httpx.Response(200, json=envelope('[]')),
    httpx.Response(200, json=envelope('null')),
    httpx.Response(200, json=envelope('invalid JSON')),
    httpx.Response(200, json=envelope(finish_reason='length')),
    httpx.Response(200, json=envelope(profile_id='different-profile')),
    httpx.Response(200, json=envelope(workflow_id='different-version')),
    httpx.Response(401, json={'error': 'synthetic-private-body'}),
    httpx.Response(503, json={'error': 'synthetic-private-body'}),
    httpx.Response(302, headers={'location': 'https://unapproved.test/'}),
])
def test_legacy_dify_failures_keep_model_failure(response):
    requests = []

    def respond(request):
        requests.append(request)
        return response

    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as http:
        with pytest.raises(ModelFailure) as caught:
            ChatModel(configured(), http_client=http)('合成', {})
    assert len(requests) == 1
    assert 'synthetic-private-body' not in str(caught.value)
    assert 'synthetic-app-key' not in str(caught.value)


def test_legacy_openai_behavior_is_unchanged(monkeypatch):
    sent = []

    def post(url, **kwargs):
        sent.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request('POST', url),
                              json={'choices': [{'message': {'content': '{"ok":true}'}}]})

    monkeypatch.setattr(httpx, 'post', post)
    settings = Settings(_env_file=None, model_backend='openai', model_base_url='https://openai.example.test/v1',
                        model_name='synthetic-openai', model_api_key='synthetic-openai-key')
    assert ChatModel(settings)('system', {'sample': '中文'}) == {'ok': True}
    assert sent[0][0] == 'https://openai.example.test/v1/chat/completions'
    assert sent[0][1]['headers'] == {'Authorization': 'Bearer synthetic-openai-key'}
    assert sent[0][1]['json']['response_format'] == {'type': 'json_object'}
    assert sent[0][1]['json']['messages'] == [
        {'role': 'system', 'content': 'system'},
        {'role': 'user', 'content': '{"sample": "中文"}'},
    ]


@pytest.mark.parametrize('timeout,want', [(None, 120.0), ('137', 137.0), ('130.5', 130.5), ('', 120.0), ('invalid', 120.0)])
def test_coverage_settings_keep_independent_defaults(coverage_config, monkeypatch, timeout, want):
    if timeout is not None:
        monkeypatch.setenv('MODEL_TIMEOUT_SECONDS', timeout)
    cfg = coverage_config()
    assert cfg.model_backend == 'dify_workflow'
    assert (cfg.timeout_seconds, cfg.max_tokens, cfg.concurrency) == (want, 16384, 5)
    assert cfg.base_url == '' and cfg.api_key == ''
    assert cfg.display()['model_binding'] == {
        'backend': 'dify_workflow', 'base': BASE, 'workflow_id': VERSION,
        'profile_id': PROFILE, 'contract': 'nanhang-model-v1',
    }
    assert 'synthetic-app-key' not in json.dumps(cfg.display())
    legacy = ModelConfig('https://openai.example.test/v1', 'legacy', '', 121, 4, 8192, False)
    assert legacy.display() == {'base_url': 'https://openai.example.test/v1', 'model': 'legacy'}
    assert legacy.model_backend == 'openai'


@pytest.mark.parametrize('base', [
    'https://synthetic-user:synthetic-password@dify.example.test/v1',
    'https://dify.example.test/v1?key=synthetic-private-query',
    'https://dify.example.test/v1#synthetic-private-fragment',
], ids=['userinfo', 'query', 'fragment'])
def test_coverage_display_does_not_expose_rejected_base(base):
    settings = configured(dify_base_url=base)
    config = ModelConfig('', 'synthetic-model', '', settings=settings)
    display = config.display()
    safe = (display['base_url'] is None and display['model_binding']['base'] is None
            and base not in json.dumps(display))
    assert safe


@pytest.mark.parametrize('cap', [512, 16384])
def test_coverage_dify_preserves_turn_order_and_usage(coverage_config, cap):
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json=envelope())

    cfg = coverage_config()
    http = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
    client = HttpChatClient(cfg, http_client=http)
    first = [{'role': 'system', 'content': '合成系统原文'}, {'role': 'user', 'content': '{"sample":"合成"}'}]
    turns = first + [{'role': 'assistant', 'content': '{"bad":true}'},
                     {'role': 'user', 'content': '纠错：只返回当前 JSON'}]
    try:
        for messages in (first, turns):
            completion = client.complete(messages, max_tokens=cap)
            assert completion.text == '{"ok":true}'
            assert completion.usage == USAGE
        assert not http.is_closed
    finally:
        client.close()
    assert http.is_closed
    assert first == turns[:2]
    inputs = [json.loads(request.content)['inputs'] for request in sent]
    assert inputs[0]['system_prompt'] == '合成系统原文'
    assert inputs[0]['user_content'] == '{"sample":"合成"}'
    assert inputs[1]['system_prompt'].startswith('合成系统原文')
    assert '已有对话记录' in inputs[1]['system_prompt']
    assert '最后一次纠错' in inputs[1]['system_prompt']
    assert json.loads(inputs[1]['user_content']) == turns[1:]
    assert all(item['output_tokens'] == cap for item in inputs)
    for request in sent:
        phases = request.extensions['timeout']
        assert set(phases) == {'connect', 'read', 'write', 'pool'}
        assert len(set(phases.values())) == 1 and 0 < phases['read'] <= 120


@pytest.mark.parametrize('usage', [
    None, {}, {'prompt_tokens': 10, 'completion_tokens': 5},
    *[dict(USAGE, **{field: value}) for field in USAGE for value in (-1, True, 1.5, '10', None)],
])
def test_coverage_dify_rejects_missing_or_invalid_usage(coverage_config, usage):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, json=envelope(usage=usage))), trust_env=False) as http:
        client = HttpChatClient(coverage_config(), http_client=http)
        try:
            with pytest.raises(ChatError, match='usage'):
                client.complete([{'role': 'system', 'content': '合成'}, {'role': 'user', 'content': '{}'}])
        finally:
            client.close()


@pytest.mark.parametrize('change,code', [
    ({'finish_reason': 'length'}, 'MODEL_OUTPUT_LIMIT'),
    ({'finish_reason': None}, 'MODEL_STRUCTURE_UNSUPPORTED'),
    ({'profile_id': 'unapproved-profile'}, 'MODEL_CONFIGURATION_CHANGED'),
    ({'workflow_id': 'unapproved-version'}, 'MODEL_CONFIGURATION_CHANGED'),
    ({'contract_version': 'unapproved-contract'}, 'MODEL_CONFIGURATION_CHANGED'),
])
def test_coverage_dify_rejects_output_limit_and_binding_drift(coverage_config, change, code):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, json=envelope(**change))), trust_env=False) as http:
        client = HttpChatClient(coverage_config(), http_client=http)
        try:
            with pytest.raises(ChatError, match=code):
                client.complete([{'role': 'system', 'content': '合成'}, {'role': 'user', 'content': '{}'}])
        finally:
            client.close()


def test_coverage_cache_cannot_reuse_another_dify_binding(coverage_config, tmp_path):
    cfg = coverage_config()
    changed = replace(cfg, settings=cfg.settings.model_copy(update={'dify_profile_id': 'synthetic-profile-v2'}))
    sent = []
    for current in (cfg, changed):
        def respond(request):
            sent.append(request)
            return httpx.Response(200, json=envelope('{"asr_quality":"high","notes":[]}',
                                                    profile_id=current.settings.dify_profile_id))

        http = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
        chat = HttpChatClient(current, http_client=http)
        judge = Judge(chat, current, cache_dir=tmp_path)
        try:
            first = judge.stage0([Segment(1, '合成', '合成签到完成')], [])
            assert first.cached is False
            assert judge.stage0([Segment(1, '合成', '合成签到完成')], []).cached is True
        finally:
            chat.close()
    assert len(sent) == 2


def test_coverage_cli_closes_client_when_pipeline_fails(coverage_config, monkeypatch, tmp_path):
    from tools.sop_coverage import cli

    coverage_config()
    transcript = tmp_path / 'synthetic.txt'
    transcript.write_text('Speaker0: 合成签到完成。\n', encoding='utf-8')
    http = httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail('Unexpected HTTP')), trust_env=False)
    monkeypatch.setattr(cli, 'HttpChatClient', lambda cfg: HttpChatClient(cfg, http_client=http))

    def fail(*args, **kwargs):
        raise RuntimeError('synthetic pipeline failure')

    monkeypatch.setattr(cli.Pipeline, 'run', fail)
    try:
        assert cli.main(['run', '--transcripts', str(transcript), '--out', str(tmp_path / 'run')]) == 2
        assert http.is_closed
    finally:
        http.close()


def test_coverage_dify_five_stages_keep_evidence_correction_and_usage(coverage_config):
    cfg = coverage_config()
    segments = [Segment(1, '合成说话人', '合成签到已经完成。')]
    rule = Rule('synthetic-rule', '合成签到', '协作确认', '低', 'any', '只用于测试', (Point('签到', '确认签到'),))
    point = {'name': '签到', 'hit': True, 'confidence': 0.9, 'reason': '合成',
             'evidence': [{'seq': 1, 'quote': '签到已经完成'}]}
    sent, tasks = [], []

    def respond(request):
        inputs = json.loads(request.content)['inputs']
        sent.append(inputs)
        data = json.loads(inputs['user_content'])
        if isinstance(data, list):
            assert [item['role'] for item in data] == ['user', 'assistant', 'user']
            assert '校验' in data[-1]['content']
            data = json.loads(data[0]['content'])
        task = data['task']
        tasks.append(task)
        if task == 'asr_review':
            result = {'asr_quality': 'high', 'notes': []}
        elif task in ('judge_rule', 'review_rule'):
            current = point
            if tasks.count('judge_rule') == 1 and task == 'judge_rule':
                current = dict(point, evidence=[{'seq': 1, 'quote': '原文没有这段引文'}])
            result = {'rule_id': rule.id, 'points': [current]}
        elif task == 'find_missing':
            result = {'results': [{'rule_id': rule.id, 'points': [
                {'name': '签到', 'found': True, 'hit': True, 'seq': 1, 'quote': '签到已经完成', 'reason': '合成'}]}]}
        else:
            assert task == 'arbitrate'
            result = {'results': [{'rule_id': rule.id, 'points': [point]}]}
        return httpx.Response(200, json=envelope(json.dumps(result, ensure_ascii=False)))

    http = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
    chat = HttpChatClient(cfg, http_client=http)
    judge = Judge(chat, cfg)
    try:
        stage0 = judge.stage0(segments, [])
        first = judge.judge_rule(rule, segments, {}, [], [])
        second = judge.review_rule(rule, segments, {}, [], [], first.value)
        missing = judge.find_missing([{'rule_id': rule.id, 'point_name': '签到'}], segments, [])
        final = judge.arbitrate([{'rule_id': rule.id, 'point_name': '签到'}], segments)
    finally:
        chat.close()
    assert tasks == ['asr_review', 'judge_rule', 'judge_rule', 'review_rule', 'find_missing', 'arbitrate']
    assert first.attempts == 2
    assert first.usage == {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30}
    assert all(outcome.usage == USAGE for outcome in (stage0, second, missing, final))
    assert first.value['points'][0]['evidence'] == [{'seq': 1, 'quote': '签到已经完成'}]
    assert [entry['output_tokens'] for entry in sent] == [32768, 16384, 16384, 16384, 16384, 16384]


@pytest.mark.parametrize('legacy', [True, False])
def test_dify_owned_connections_are_reused_or_closed_without_worker_changes(coverage_config, monkeypatch, legacy):
    real_client = httpx.Client
    opened = []

    def make_http(**kwargs):
        http = real_client(**kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(200, json=envelope())))
        opened.append(http)
        return http

    monkeypatch.setattr(httpx, 'Client', make_http)
    if legacy:
        model = ChatModel(configured())
        for index in range(3):
            assert model('合成', {'index': index}) == {'ok': True}
        assert len(opened) == 3 and all(http.is_closed for http in opened)
    else:
        client = HttpChatClient(coverage_config())
        try:
            for index in range(3):
                assert client.complete([{'role': 'system', 'content': '合成'},
                                        {'role': 'user', 'content': str(index)}]).usage == USAGE
            assert len(opened) == 1 and not opened[0].is_closed
        finally:
            client.close()
        assert opened[0].is_closed


def test_coverage_openai_keeps_json_mode_fallback_and_usage():
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(400, text='response_format unsupported')
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"ok":true}'}}], 'usage': USAGE})

    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as http:
        chat = HttpChatClient(ModelConfig('https://openai.example.test/v1', 'synthetic'), http_client=http)
        result = chat.complete([{'role': 'user', 'content': '合成'}], max_tokens=512)
        assert result.text == '{"ok":true}' and result.usage == USAGE
    assert sent[0]['response_format'] == {'type': 'json_object'}
    assert 'response_format' not in sent[1]
    assert all(body['max_tokens'] == 512 for body in sent)


@pytest.mark.parametrize('legacy', [True, False])
@pytest.mark.parametrize('error,code', [(httpx.ReadTimeout, 'MODEL_TIMEOUT'), (httpx.ConnectError, 'MODEL_UNAVAILABLE')])
def test_dify_adapters_map_transport_errors_without_inner_retry(coverage_config, legacy, error, code):
    sent = []

    def fail(request):
        sent.append(request)
        raise error('synthetic-private-transport-details', request=request)

    with httpx.Client(transport=httpx.MockTransport(fail), trust_env=False) as http:
        if legacy:
            with pytest.raises(ModelFailure, match=code):
                ChatModel(configured(), http_client=http)('合成', {})
        else:
            chat = HttpChatClient(coverage_config(), http_client=http)
            try:
                with pytest.raises(ChatError, match=code):
                    chat.complete([{'role': 'system', 'content': '合成'}, {'role': 'user', 'content': '{}'}])
            finally:
                chat.close()
    assert len(sent) == 1


def test_coverage_dify_accepts_explicit_zero_usage(coverage_config):
    zeros = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, json=envelope(usage=zeros))), trust_env=False) as http:
        chat = HttpChatClient(coverage_config(), http_client=http)
        try:
            assert chat.complete([{'role': 'system', 'content': '合成'}, {'role': 'user', 'content': '{}'}]).usage == zeros
        finally:
            chat.close()
