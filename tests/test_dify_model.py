import json
import logging
from typing import Literal

import certifi
import httpx
import pytest
from pydantic import BaseModel, ConfigDict, create_model

from preflight_ai.platform.config import Settings
from preflight_ai.platform.dify_model import (
    CONTRACT_VERSION, PROBE_METHOD, DifyStructuredModel, DifyWorkflowClient, WorkflowCompletion, binding,
)
from preflight_ai.platform.sop_v07_model import (
    ExecutionError, ProbeResult, StructuredModel, TransportError, create_structured_model, encoded, model_binding,
)


VERSION = '49c78d56-1b10-4b6b-994a-bfe3629499a7'
OTHER_VERSION = '0b7d7d62-3c0e-4f1e-9a51-5d0f6a1c2e3b'
BASE = 'https://dify.example.test/v1'
RUN = f'{BASE}/workflows/{VERSION}/run'
PROFILE = 'synthetic-profile-v1'
PROBE_TEXT = '{"items":[{"status":"ok","quote":"合成"}]}'
USAGE = {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}
MISSING = object()
SYSTEM = {'variable': 'system_prompt', 'label': '系统提示词', 'required': True, 'max_length': None}
USER = {'variable': 'user_content', 'label': '用户载荷', 'required': True}
CAP = {'variable': 'output_tokens', 'label': '输出上限', 'required': True}
FORM = [{'paragraph': SYSTEM}, {'paragraph': USER}, {'number': CAP}]
UNAVAILABLE, TIMEOUT, STRUCTURE, REJECTED, CHANGED, LIMIT = (
    'MODEL_UNAVAILABLE', 'MODEL_TIMEOUT', 'MODEL_STRUCTURE_UNSUPPORTED', 'MODEL_REQUEST_REJECTED',
    'MODEL_CONFIGURATION_CHANGED', 'MODEL_OUTPUT_LIMIT',
)


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name in Settings.model_fields:
        if name == 'model_backend' or name.startswith(('dify_', 'v07_model_')):
            monkeypatch.delenv(name.upper(), raising=False)


INFO = {'name': 'synthetic', 'description': '', 'tags': [], 'mode': 'workflow', 'author_name': 'synthetic'}


def configured(**overrides):
    values = {'_env_file': None, 'model_backend': 'dify_workflow', 'model_name': 'synthetic-model',
              'dify_base_url': BASE, 'dify_api_key': 'synthetic', 'dify_workflow_id': VERSION,
              'dify_profile_id': PROFILE}
    return Settings(**{**values, **overrides})


def envelope(data=None, **outputs):
    values = {'text': PROBE_TEXT, 'finish_reason': 'stop', 'usage': USAGE,
              'contract_version': CONTRACT_VERSION, 'profile_id': PROFILE, **outputs}
    body = {'id': 'synthetic-run', 'workflow_id': VERSION, 'status': 'succeeded', 'error': None,
            'outputs': {key: value for key, value in values.items() if value is not MISSING},
            'elapsed_time': 0.5, 'total_tokens': 15, 'total_steps': 3, 'created_at': 1, 'finished_at': 2,
            **(data or {})}
    return {'task_id': 'synthetic-task', 'workflow_run_id': 'synthetic-run',
            'data': {key: value for key, value in body.items() if value is not MISSING}}


def failure(status, code):
    return httpx.Response(status, json={'code': code, 'message': 'synthetic failure', 'status': status})


def gateway(*outcomes, info=INFO, parameters=None, form=FORM, url=RUN):
    """Serve GET info/parameters and the fixed run URL; the last run outcome repeats."""
    sent, queue = [], list(outcomes) or [envelope()]

    def handler(request):
        sent.append(request)
        if request.method == 'GET':
            answer = {'/v1/info': info, '/v1/parameters': parameters or {'user_input_form': form}}[request.url.path]
        else:
            assert (request.method, str(request.url)) == ('POST', url)
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    # Redirects are enabled here so a test fails if the client does not refuse them per request.
    return sent, httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def posts(sent):
    return [json.loads(request.content) for request in sent if request.method == 'POST']


def test_run_posts_one_blocking_request_with_utf8_inputs_and_per_call_caps():
    sent, http = gateway()
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        results = [client.run('仅返回 JSON：合成', '{"sample":"合成"}', timeout=3, output_tokens=cap)
                   for cap in (512, 1024)]
    finally:
        client.close()
    expected = WorkflowCompletion(PROBE_TEXT, 'stop', USAGE, VERSION, 'synthetic-run', 'synthetic-task')
    assert results == [expected, expected]
    assert [(request.method, str(request.url)) for request in sent] == [('POST', RUN)] * 2
    for request, cap in zip(sent, (512, 1024)):
        assert request.headers['authorization'] == 'Bearer synthetic'
        phases = request.extensions['timeout']
        assert set(phases) == {'connect', 'read', 'write', 'pool'}
        assert len(set(phases.values())) == 1 and 0 < phases['read'] <= 3
        assert json.loads(request.content) == {
            'inputs': {'system_prompt': '仅返回 JSON：合成', 'user_content': '{"sample":"合成"}', 'output_tokens': cap},
            'response_mode': 'blocking', 'user': 'preflight-ai-test',
        }
    assert http.is_closed


def test_run_reports_absent_metadata_as_empty_values():
    body = envelope(usage='not-a-dict')
    del body['task_id'], body['workflow_run_id']
    _, http = gateway(body)
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        result = client.run('s', 'u', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert (result.text, result.usage, result.task_id, result.workflow_run_id) == (PROBE_TEXT, None, '', '')


FAILURES = [
    ('connect-error', httpx.ConnectError('synthetic'), UNAVAILABLE),
    ('read-timeout', httpx.ReadTimeout('synthetic'), TIMEOUT),
    ('408', httpx.Response(408), UNAVAILABLE),
    ('429', failure(429, 'too_many_requests'), UNAVAILABLE),
    ('500', failure(500, 'internal_server_error'), UNAVAILABLE),
    ('503', httpx.Response(503, text='Service Unavailable'), UNAVAILABLE),
    ('400-invalid-param', failure(400, 'invalid_param'), STRUCTURE),
    ('400-provider-not-initialize', failure(400, 'provider_not_initialize'), REJECTED),
    ('400-not-workflow-app', failure(400, 'not_workflow_app'), REJECTED),
    ('400-not-json', httpx.Response(400, text='Bad Request'), REJECTED),
    ('401', failure(401, 'unauthorized'), REJECTED),
    ('403', failure(403, 'forbidden'), REJECTED),
    ('404', failure(404, 'not_found'), REJECTED),
    ('415', httpx.Response(415), STRUCTURE),
    ('422', httpx.Response(422), STRUCTURE),
    ('302', httpx.Response(302, headers={'location': 'https://elsewhere.example.test/v1/run'}), REJECTED),
    ('200-non-json', httpx.Response(200, text='<html>synthetic</html>'), STRUCTURE),
    ('200-non-object', httpx.Response(200, json=['synthetic']), STRUCTURE),
    ('200-missing-data', {'task_id': 'synthetic-task'}, STRUCTURE),
    ('200-missing-workflow-id', envelope({'workflow_id': MISSING}), STRUCTURE),
    ('200-missing-outputs', envelope({'outputs': MISSING}), STRUCTURE),
    ('200-null-outputs', envelope({'outputs': None}), STRUCTURE),
    ('failed', envelope({'status': 'failed', 'outputs': {}, 'error': 'synthetic node failure'}), REJECTED),
    ('failed-null-outputs', envelope({'status': 'failed', 'outputs': None}), REJECTED),
    ('failed-without-outputs', {'data': {'status': 'failed', 'error': 'synthetic'}}, REJECTED),
    ('stopped', envelope({'status': 'stopped', 'outputs': {}}), REJECTED),
    ('partial-succeeded', envelope({'status': 'partial-succeeded'}), REJECTED),
    ('paused', envelope({'status': 'paused', 'outputs': {}}), REJECTED),
    ('unknown-status', envelope({'status': 'new-terminal-state'}), STRUCTURE),
    ('missing-status', envelope({'status': MISSING}), STRUCTURE),
    ('nonterminal-status', envelope({'status': 'running'}), STRUCTURE),
    ('workflow-mismatch', envelope({'workflow_id': OTHER_VERSION}), CHANGED),
    ('contract-mismatch', envelope(contract_version='nanhang-model-v0'), CHANGED),
    ('profile-mismatch', envelope(profile_id='synthetic-profile-v2'), CHANGED),
    ('profile-missing', envelope(profile_id=MISSING), CHANGED),
    ('mismatch-before-length', envelope({'workflow_id': OTHER_VERSION}, finish_reason='length'), CHANGED),
    ('length-with-valid-json', envelope(finish_reason='length'), LIMIT),
    ('finish-reason-none', envelope(finish_reason=None), STRUCTURE),
    ('finish-reason-missing', envelope(finish_reason=MISSING), STRUCTURE),
    ('finish-reason-unknown', envelope(finish_reason='tool_calls'), STRUCTURE),
    ('content-filter', envelope(finish_reason='content_filter'), REJECTED),
    ('text-not-str', envelope(text={'items': []}), STRUCTURE),
    ('text-missing', envelope(text=MISSING), STRUCTURE),
]


@pytest.mark.parametrize(('outcome', 'code'), [case[1:] for case in FAILURES], ids=[case[0] for case in FAILURES])
def test_run_maps_each_failure_after_exactly_one_request(outcome, code):
    sent, http = gateway(outcome)
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            client.run('仅返回 JSON', '{}', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert caught.value.code == code
    assert isinstance(caught.value, TransportError) == (code in (UNAVAILABLE, TIMEOUT))
    assert caught.value.retryable == (code in (UNAVAILABLE, TIMEOUT, CHANGED, LIMIT))
    assert len(sent) == 1


@pytest.mark.parametrize('status', [408, 429, 500, 503, 599])
def test_transient_http_failures_keep_status_and_retry_after_without_client_retry(status, caplog):
    caplog.set_level(logging.INFO, logger='preflight.dify')
    sent, http = gateway(httpx.Response(status, headers={'Retry-After': '2.5'}, text='private-error-body'))
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            client.run('合成', '{}', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert (caught.value.code, caught.value.retryable) == (UNAVAILABLE, True)
    assert (caught.value.status, caught.value.retry_after) == (status, 2.5)
    assert len(sent) == 1
    assert f'code={UNAVAILABLE} http={status}' in caplog.text
    assert 'tokens=-' in caplog.text
    assert 'private-error-body' not in caplog.text


@pytest.mark.parametrize(('value', 'expected'), [
    (None, None), ('0', 0), ('2', 2), ('0.5', 0.5), ('30', 30), ('31', 30), ('99999', 30),
    (' 3 ', 3), ('', None), ('invalid', None), ('-1', None), ('-0.1', None),
    ('NaN', None), ('inf', None), ('-inf', None), ('1e9999', None),
    ('Wed, 21 Oct 2015 07:28:00 GMT', None), ('private-retry-header', None),
])
def test_retry_after_accepts_only_finite_nonnegative_seconds_and_caps_at_30(value, expected, caplog):
    caplog.set_level(logging.DEBUG)
    headers = {} if value is None else {'Retry-After': value}
    sent, http = gateway(httpx.Response(429, headers=headers, text='private-error-body'))
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            client.run('合成', '{}', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert (caught.value.status, caught.value.retry_after) == (429, expected)
    assert len(sent) == 1
    assert 'private-retry-header' not in caplog.text
    assert 'private-error-body' not in caplog.text


@pytest.mark.parametrize('endpoint', ['info', 'parameters'])
def test_app_check_preserves_transport_diagnostics(endpoint):
    response = httpx.Response(503, headers={'Retry-After': '4'}, text='private-error-body')
    sent, http = gateway(**{endpoint: response})
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            client.check_app(3)
    finally:
        client.close()
    assert (caught.value.code, caught.value.status, caught.value.retry_after) == (UNAVAILABLE, 503, 4)
    assert len(sent) == (1 if endpoint == 'info' else 2)


@pytest.mark.parametrize(('outcome', 'code'), [(httpx.ConnectError('private-error'), UNAVAILABLE),
                                            (httpx.ReadTimeout('private-error'), TIMEOUT)])
def test_network_errors_keep_unknown_status_and_retry_after_for_legacy_constructor(outcome, code):
    sent, http = gateway(outcome)
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            client.run('合成', '{}', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert (caught.value.code, caught.value.retryable) == (code, True)
    assert (caught.value.status, caught.value.retry_after) == (None, None)
    assert len(sent) == 1


def test_default_backend_keeps_the_openai_model_and_needs_no_dify_fields():
    settings = Settings(_env_file=None)
    assert settings.model_backend == 'openai'
    model = create_structured_model(settings)
    try:
        assert type(model) is StructuredModel
    finally:
        model.close()
    assert model_binding(settings) == {'backend': 'openai'}
    sent, http = gateway()
    dify = create_structured_model(configured(), http_client=http)
    assert isinstance(dify, DifyStructuredModel) and dify.client.http is http
    dify.close()


def test_dify_settings_use_upper_case_environment_names(monkeypatch):
    values = {'MODEL_BACKEND': 'dify_workflow', 'DIFY_BASE_URL': BASE, 'DIFY_API_KEY': 'synthetic',
              'DIFY_WORKFLOW_ID': VERSION, 'DIFY_PROFILE_ID': PROFILE, 'DIFY_CA_FILE': certifi.where(),
              'DIFY_USER': 'synthetic-user'}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)
    assert (settings.model_backend, settings.dify_base_url, settings.dify_api_key.get_secret_value(),
            settings.dify_workflow_id, settings.dify_profile_id, settings.dify_ca_file, settings.dify_user) == (
        'dify_workflow', BASE, 'synthetic', VERSION, PROFILE, certifi.where(), 'synthetic-user')
    monkeypatch.delenv('DIFY_USER')
    assert Settings(_env_file=None).dify_user == 'preflight-ai-test'


INVALID = [
    ('base-empty', {'dify_base_url': ''}),
    ('base-scheme', {'dify_base_url': 'ftp://dify.example.test/v1'}),
    ('base-no-host', {'dify_base_url': 'https:///v1'}),
    ('base-userinfo', {'dify_base_url': 'https://user:pw@dify.example.test/v1'}),
    ('base-empty-userinfo', {'dify_base_url': 'https://@dify.example.test/v1'}),
    ('base-query', {'dify_base_url': BASE + '?token=x'}),
    ('base-empty-query', {'dify_base_url': BASE + '?'}),
    ('base-fragment', {'dify_base_url': BASE + '#x'}),
    ('base-path', {'dify_base_url': 'https://dify.example.test/v2'}),
    ('base-root', {'dify_base_url': 'https://dify.example.test'}),
    ('base-host-named-v1', {'dify_base_url': 'https://v1'}),
    ('base-port', {'dify_base_url': 'https://dify.example.test:99999/v1'}),
    ('base-space', {'dify_base_url': BASE + ' '}),
    ('key-empty', {'dify_api_key': ''}),
    ('key-space', {'dify_api_key': 'synthetic key'}),
    ('key-non-ascii', {'dify_api_key': 'synthetic合成'}),
    ('workflow-empty', {'dify_workflow_id': ''}),
    ('workflow-latest', {'dify_workflow_id': 'latest'}),
    ('workflow-upper-case', {'dify_workflow_id': VERSION.upper()}),
    ('workflow-braces', {'dify_workflow_id': '{' + VERSION + '}'}),
    ('workflow-path', {'dify_workflow_id': '../' + VERSION}),
    ('profile-empty', {'dify_profile_id': ''}),
    ('profile-template', {'dify_profile_id': '__SET_PROFILE_ID_BEFORE_PUBLISH__'}),
    ('ca-missing', {'dify_ca_file': 'missing-dify-ca.pem'}),
    ('ca-directory', {'dify_ca_file': '.'}),
    ('unix-socket', {'v07_model_unix_socket': '/run/model.sock'}),
    ('structure-json-schema', {'v07_model_structure': 'json_schema'}),
    ('structure-function-calling', {'v07_model_structure': 'function_calling'}),
]


@pytest.mark.parametrize('overrides', [case[1] for case in INVALID], ids=[case[0] for case in INVALID])
def test_invalid_dify_configuration_fails_before_any_request(overrides, caplog):
    calls = []
    DifyStructuredModel(configured(**overrides)).close()
    http = httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500)))
    model = DifyStructuredModel(configured(**overrides), http_client=http)
    attempts = (lambda: model.probe(3), lambda: model('test', 'p', {}, ProbeResult, timeout=3, output_tokens=512),
                lambda: model.client.check_app(3), lambda: model.client.run('s', 'u', timeout=3, output_tokens=512))
    try:
        for attempt in attempts:
            with pytest.raises(ExecutionError) as caught:
                attempt()
            assert (caught.value.code, caught.value.retryable) == ('MODEL_NOT_CONFIGURED', False)
    finally:
        model.close()
    assert calls == []
    assert model.method is None
    assert next(iter(overrides)) in caplog.text


@pytest.mark.parametrize(('overrides', 'url'), [
    ({'dify_base_url': 'http://10.0.0.5:8080/v1/'}, f'http://10.0.0.5:8080/v1/workflows/{VERSION}/run'),
    ({'dify_base_url': 'https://dify.example.test/gateway/v1'},
     f'https://dify.example.test/gateway/v1/workflows/{VERSION}/run'),
    ({'v07_model_structure': 'json_mode', 'dify_ca_file': certifi.where()}, RUN),
], ids=['intranet-http-trailing-slash', 'path-prefix', 'json-mode-and-ca-file'])
def test_compatible_dify_configuration_is_accepted(overrides, url):
    sent, http = gateway(url=url)
    client = DifyWorkflowClient(configured(**overrides), http_client=http)
    try:
        assert client.run('s', 'u', timeout=3, output_tokens=512).text == PROBE_TEXT
    finally:
        client.close()
    assert [str(request.url) for request in sent] == [url]


@pytest.mark.parametrize('ca_file', ['', certifi.where()], ids=['system-ca', 'ca-file'])
def test_own_client_ignores_proxy_environment_and_redirects(ca_file):
    model = DifyStructuredModel(configured(dify_ca_file=ca_file))
    try:
        http = model.client._http()
        assert http.trust_env is False
        assert http.follow_redirects is False
    finally:
        model.close()
    assert http.is_closed


def test_unreadable_ca_file_is_a_configuration_error(tmp_path):
    ca = tmp_path / 'ca.pem'
    ca.write_text('not a certificate', encoding='utf-8')
    model = DifyStructuredModel(configured(dify_ca_file=str(ca)))
    try:
        with pytest.raises(ExecutionError) as caught:
            model.probe(3)
    finally:
        model.close()
    assert caught.value.code == 'MODEL_NOT_CONFIGURED'


def test_probe_checks_the_app_without_a_model_call_then_runs_one_synthetic_request():
    sent, http = gateway()
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        assert model.probe(3) == PROBE_METHOD == 'workflow_json'
        assert model.probe(3) == PROBE_METHOD
        result = model('sop:test', '返回 items。', {'sample': '合成'}, ProbeResult, timeout=3, output_tokens=1024)
    finally:
        model.close()
    assert result == ProbeResult.model_validate_json(PROBE_TEXT)
    run = f'/v1/workflows/{VERSION}/run'
    assert [(request.method, request.url.path) for request in sent] == [
        ('GET', '/v1/info'), ('GET', '/v1/parameters'), ('POST', run), ('POST', run)]
    assert all(request.headers['authorization'] == 'Bearer synthetic' for request in sent)
    probe, call = (body['inputs'] for body in posts(sent))
    assert (probe['output_tokens'], probe['user_content']) == (512, '{"sample":"合成"}')
    assert probe['system_prompt'].startswith('结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。')
    assert probe['system_prompt'].endswith(encoded(ProbeResult.model_json_schema()))
    assert call['output_tokens'] == 1024


APP_PROBLEMS = [
    ('mode', {'info': {**INFO, 'mode': 'advanced-chat'}}),
    ('missing-variable', {'form': [{'paragraph': SYSTEM}, {'paragraph': USER}]}),
    ('wrong-control-type', {'form': [{'paragraph': SYSTEM}, {'text-input': USER}, {'number': CAP}]}),
    ('not-required', {'form': [{'paragraph': {**SYSTEM, 'required': False}}, {'paragraph': USER}, {'number': CAP}]}),
    ('extra-required', {'form': [*FORM, {'text-input': {'variable': 'meeting', 'label': '会议', 'required': True}}]}),
    ('small-max-length', {'form': [{'paragraph': SYSTEM}, {'paragraph': {**USER, 'max_length': 48_000}}, {'number': CAP}]}),
    ('form-not-a-list', {'form': {'paragraph': SYSTEM}}),
    ('form-item-not-single-key', {'form': [{'paragraph': SYSTEM, 'number': CAP}, {'paragraph': USER}]}),
    ('variable-not-a-string', {'form': [*FORM, {'paragraph': {'variable': ['note'], 'label': '备注'}}]}),
]


@pytest.mark.parametrize('problem', [case[1] for case in APP_PROBLEMS], ids=[case[0] for case in APP_PROBLEMS])
def test_app_check_rejects_an_incompatible_app_without_posting(problem):
    sent, http = gateway(**problem)
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            model.probe(3)
    finally:
        model.close()
    assert caught.value.code == STRUCTURE
    assert model.method is None
    assert sent and all(request.method == 'GET' for request in sent)


@pytest.mark.parametrize('limit', [MISSING, None, 0, 500_000], ids=['absent', 'none', 'zero', 'context-budget'])
def test_app_check_accepts_paragraphs_without_a_small_limit(limit):
    user = USER if limit is MISSING else {**USER, 'max_length': limit}
    optional = {'text-input': {'variable': 'note', 'label': '备注', 'required': False, 'max_length': 10}}
    sent, http = gateway(form=[{'number': CAP}, {'paragraph': user}, optional, {'paragraph': SYSTEM}])
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        assert model.probe(3) == PROBE_METHOD
    finally:
        model.close()
    assert len(posts(sent)) == 1


@pytest.mark.parametrize(('answers', 'code'), [
    ({'info': failure(401, 'unauthorized')}, REJECTED),
    ({'info': httpx.ConnectError('synthetic')}, UNAVAILABLE),
    ({'parameters': httpx.ReadTimeout('synthetic')}, TIMEOUT),
    ({'parameters': failure(503, 'internal_server_error')}, UNAVAILABLE),
    ({'info': httpx.Response(200, text='<html>synthetic</html>')}, STRUCTURE),
], ids=['info-401', 'info-connect-error', 'parameters-timeout', 'parameters-503', 'info-not-json'])
def test_app_check_maps_http_failures_like_run(answers, code):
    sent, http = gateway(**answers)
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            client.check_app(3)
    finally:
        client.close()
    assert caught.value.code == code
    assert all(request.method == 'GET' for request in sent)


Choice = create_model('Choice', decision=(Literal['retain', 'revoke'], ...))


class Tally(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    count: int
    labels: list[str]


def test_structured_calls_validate_each_call_schema_on_one_model():
    sent, http = gateway(envelope(), envelope(text='{"decision":"retain"}'),
                         envelope(text='```json\n{"count":2,"labels":["第一行\n第二行"]}\n```'),
                         envelope(text='```\n{"decision":"revoke"}\n```'))
    model = DifyStructuredModel(configured(), http_client=http)
    schemas = (Choice, Tally, Choice)
    try:
        results = [model('k', '判断。', {'n': n}, schema, timeout=3, output_tokens=1024)
                   for n, schema in enumerate(schemas)]
    finally:
        model.close()
    assert [type(result) for result in results] == list(schemas)
    assert (results[0].decision, results[2].decision) == ('retain', 'revoke')
    assert results[1] == Tally(count=2, labels=['第一行\n第二行'])
    assert [request.method for request in sent] == ['GET', 'GET'] + ['POST'] * 4
    calls = [body['inputs'] for body in posts(sent)][1:]
    for n, (inputs, schema) in enumerate(zip(calls, schemas)):
        assert inputs['system_prompt'] == '判断。\n请只返回 JSON 对象，符合以下结构：\n' + encoded(schema.model_json_schema())
        assert inputs['user_content'] == encoded({'n': n})


@pytest.mark.parametrize(('schema', 'text'), [
    (Choice, '{"decision":"retain"'),
    (Choice, '["retain"]'),
    (Choice, '{"decision":"keep"}'),
    (Tally, '{"count":1,"labels":[],"extra":true}'),
    (Tally, '{"count":"1","labels":[]}'),
    (Choice, ''),
    (Choice, '结果：{"decision":"retain"}'),
], ids=['truncated', 'array', 'enum', 'extra-field', 'strict-type', 'empty', 'prose-around-json'])
def test_invalid_structured_output_is_a_retryable_model_failure(schema, text):
    sent, http = gateway(envelope(), envelope(text=text))
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            model('k', '判断。', {}, schema, timeout=3, output_tokens=1024)
    finally:
        model.close()
    assert (caught.value.code, caught.value.retryable) == ('MODEL_INVALID_OUTPUT', True)
    assert len(posts(sent)) == 2


def test_large_chinese_payload_reaches_the_transport_unchanged():
    payload = {'head': '首段哨兵', 'text': '合成转写' * 20_834, 'tail': '尾段哨兵'}
    prompt = '审查全部合成转写。' * 100
    sent, http = gateway()
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        model('sop:large', prompt, payload, ProbeResult, timeout=3, output_tokens=64_000)
    finally:
        model.close()
    request = sent[-1]
    inputs = json.loads(request.content.decode('utf-8'))['inputs']
    assert len(inputs['user_content'].encode('utf-8')) > 250_000
    assert inputs['user_content'] == encoded(payload)
    assert json.loads(inputs['user_content']) == payload
    assert inputs['system_prompt'].startswith(prompt)
    assert inputs['output_tokens'] == 64_000
    assert int(request.headers['content-length']) == len(request.content)


def test_logs_carry_no_key_prompt_payload_output_or_platform_error(caplog):
    caplog.set_level(logging.DEBUG)
    key, work_key = 'synthetic-log-key', 'qa:log-work-key'
    prompt, payload = '日志探针提示词', {'note': '日志探针载荷'}
    good = '{"items":[{"status":"ok","quote":"日志探针输出"}]}'
    bad = '{"items":[{"status":"bad","quote":"日志探针输出"}]}'
    error = '日志探针平台错误 Traceback synthetic'
    sent, http = gateway(envelope(), envelope(text=good), envelope(text=bad),
                         envelope({'status': 'failed', 'outputs': {}, 'error': error}),
                         envelope(text=good, finish_reason='length'))
    model = DifyStructuredModel(configured(dify_api_key=key), http_client=http)
    try:
        assert model(work_key, prompt, payload, ProbeResult, timeout=3, output_tokens=512).items[0].quote == '日志探针输出'
        for code in ('MODEL_INVALID_OUTPUT', REJECTED, LIMIT):
            with pytest.raises(ExecutionError) as caught:
                model(work_key, prompt, payload, ProbeResult, timeout=3, output_tokens=512)
            assert caught.value.code == code
    finally:
        model.close()
    assert [record.levelno for record in caplog.records if record.name == 'preflight.dify'].count(logging.INFO) >= 5
    logged = caplog.text + ''.join(repr(vars(record)) for record in caplog.records)
    for secret in (key, work_key, prompt, payload['note'], '日志探针输出', error):
        assert secret not in logged
    assert all(work_key not in request.content.decode('utf-8') + str(request.headers) for request in sent)


def test_truncated_response_keeps_usage_and_reports_exceeded_output_cap(caplog):
    caplog.set_level(logging.INFO, logger='preflight.dify')
    _, http = gateway(envelope(finish_reason='length', usage={
        'prompt_tokens': 100, 'completion_tokens': 1024, 'total_tokens': 1124,
    }))
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            client.run('合成', '{}', timeout=3, output_tokens=512)
    finally:
        client.close()
    assert caught.value.code == LIMIT
    assert 'tokens=100/1024/1124' in caplog.text
    assert 'dify_output_cap_exceeded requested=512 actual=1024' in caplog.text


def test_bindings_identify_the_backend_without_secrets():
    settings = configured(dify_api_key='synthetic-binding-key', dify_base_url=BASE + '/')
    expected = {'backend': 'dify_workflow', 'base': BASE, 'workflow_id': VERSION, 'profile_id': PROFILE,
                'contract': CONTRACT_VERSION}
    assert CONTRACT_VERSION == 'nanhang-model-v1'
    assert binding(settings) == model_binding(settings) == expected
    openai = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='synthetic-model',
                      model_api_key='synthetic-openai-key', dify_api_key='synthetic-binding-key')
    assert model_binding(openai) == {'backend': 'openai'}


def test_per_capability_routing_and_sse_streaming():
    from threading import Event
    sent = []

    def handler(request):
        sent.append((request.method, str(request.url), request.headers.get('authorization')))
        if request.method == 'GET':
            if request.url.path.endswith('/info'):
                return httpx.Response(200, json={'mode': 'workflow'})
            return httpx.Response(200, json={'user_input_form': [
                {kind: {'variable': key, 'required': True}}
                for kind, key in [('paragraph', 'system_prompt'), ('paragraph', 'user_content'), ('number', 'output_tokens')]
            ]})
        body = json.loads(request.content)
        assert body['response_mode'] == 'streaming'
        wf = str(request.url).split('/')[-2]
        prof = 'prof-minutes' if wf == OTHER_VERSION else PROFILE
        text = PROBE_TEXT if 'items' in body['inputs']['system_prompt'] else '{"ok":true}'
        sse = (
            'event: message\ndata: {"event":"workflow_started"}\n\n'
            f'data: {json.dumps({"event":"workflow_finished","workflow_run_id":"synthetic-run","task_id":"synthetic-task","data":{"workflow_id":wf,"status":"succeeded","outputs":{"text":text,"finish_reason":"stop","contract_version":CONTRACT_VERSION,"profile_id":prof,"usage":USAGE}}})}\n\n'
        )
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=sse)

    settings = configured(
        dify_transport_mode='streaming',
        minutes_workflow_id=OTHER_VERSION,
        minutes_api_key='minutes-key',
        minutes_profile_id='prof-minutes',
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    model = DifyStructuredModel(settings, http_client=http)
    try:
        Choice2 = create_model('Choice2', ok=(bool, ...))
        res_default = model('k1', '判断', {}, Choice2, timeout=3, output_tokens=512, capability='sop_review')
        res_minutes = model('k2', '判断', {}, Choice2, timeout=3, output_tokens=512, capability='minutes_compose')
        assert res_default.ok is True and res_minutes.ok is True
    finally:
        model.close()
    posts_only = [item for item in sent if item[0] == 'POST']
    assert posts_only[0][1] == RUN and posts_only[0][2] == 'Bearer synthetic'
    assert posts_only[2][1] == f'{BASE}/workflows/{OTHER_VERSION}/run' and posts_only[2][2] == 'Bearer minutes-key'
    assert 'routes' in binding(settings) and binding(settings)['routes']['minutes_compose']['workflow_id'] == OTHER_VERSION
    assert 'minutes-key' not in json.dumps(binding(settings))

    # Cooperative cancellation aborts streaming cleanly
    ev = Event()
    ev.set()
    from preflight_ai.platform.sop_v07_model import CallCancelled
    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    client2 = DifyWorkflowClient(settings, http_client=http2)
    try:
        with pytest.raises(CallCancelled):
            client2.run('s', '{}', timeout=3, output_tokens=512, capability='minutes_compose', cancel_event=ev)
    finally:
        client2.close()


def test_dify_sop_final_review_falls_back_to_sop_adjudicate_route():
    sent = []

    def handler(request):
        sent.append((request.method, str(request.url), request.headers.get('authorization')))
        if request.method == 'GET':
            if request.url.path.endswith('/info'):
                return httpx.Response(200, json={'mode': 'workflow'})
            return httpx.Response(200, json={'user_input_form': FORM})
        wf = str(request.url).split('/')[-2]
        prof = 'prof-adj' if wf == OTHER_VERSION else PROFILE
        return httpx.Response(200, json=envelope({'workflow_id': wf}, profile_id=prof))

    settings = configured(
        sop_adjudicate_workflow_id=OTHER_VERSION,
        sop_adjudicate_api_key='adj-legacy-key',
        sop_adjudicate_profile_id='prof-adj',
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    model = DifyStructuredModel(settings, http_client=http)
    try:
        res = model('k-final', '判断', {}, ProbeResult, timeout=3, output_tokens=512, capability='sop_final_review')
        assert res.items[0].status == 'ok'
    finally:
        model.close()
    posts_only = [item for item in sent if item[0] == 'POST']
    assert all(url == f'{BASE}/workflows/{OTHER_VERSION}/run' and auth == 'Bearer adj-legacy-key' for _, url, auth in posts_only)
    assert binding(settings)['routes']['sop_final_review']['workflow_id'] == OTHER_VERSION
