import json
import importlib
import os
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from evals.sop_review.v08_eval import approved_model_client
from preflight_ai.platform.config import Settings
from preflight_ai.platform.dify_model import DifyWorkflowClient
from preflight_ai.platform.sop_v07_model import ExecutionError


VERSION = '49c78d56-1b10-4b6b-994a-bfe3629499a7'
BASE = 'https://dify.example.test/gateway/v1'
PROFILE = 'synthetic-profile-v1'


def configured(**overrides):
    return Settings(**(dict(_env_file=None, model_backend='dify_workflow', model_base_url='',
                           dify_base_url=BASE, dify_api_key='synthetic-app-key', dify_workflow_id=VERSION,
                           dify_profile_id=PROFILE, dify_ca_file='', v07_model_unix_socket='') | overrides))


def client(settings=None, **overrides):
    options = dict(approved_workflow_id=VERSION, approved_profile_id=PROFILE)
    options.update(overrides)
    return approved_model_client(settings or configured(), options.pop('approved', BASE), **options)


@pytest.mark.parametrize('change', [
    {'approved': None}, {'approved': 'https://dify.example.test/v1'},
    {'approved_workflow_id': None}, {'approved_workflow_id': 'latest'},
    {'approved_profile_id': None}, {'approved_profile_id': 'different-profile'},
])
def test_eval_destination_guard_is_backend_specific(change):
    with pytest.raises(ValueError, match='approved'):
        client(**change)


@pytest.mark.parametrize('base', [
    'https://user@dify.example.test/v1', 'https://dify.example.test/v1?mode=test',
    'https://dify.example.test/v1#run', 'https://dify.example.test/admin',
])
def test_dify_guard_rejects_unsafe_bases_even_if_textually_approved(base):
    with pytest.raises(ValueError, match='approved'):
        client(configured(dify_base_url=base), approved=base)


def test_dify_guard_can_explicitly_approve_an_internal_http_base():
    base = 'http://dify.example.test/gateway/v1'
    with client(configured(dify_base_url=base), approved=base, http_transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={'mode': 'workflow'}))) as http:
        assert http.get(base + '/info').json() == {'mode': 'workflow'}


def test_dify_guard_allows_only_the_exact_published_protocol():
    sent = []

    def respond(request):
        sent.append((request.method, str(request.url)))
        if request.url.path.endswith('/info'):
            return httpx.Response(200, json={'mode': 'workflow'})
        if request.url.path.endswith('/parameters'):
            return httpx.Response(200, json={'user_input_form': [
                {kind: {'variable': name, 'required': True}}
                for kind, name in [('paragraph', 'system_prompt'), ('paragraph', 'user_content'), ('number', 'output_tokens')]
            ]})
        return httpx.Response(200, json={
            'task_id': 'synthetic-task', 'workflow_run_id': 'synthetic-run',
            'data': {'workflow_id': VERSION, 'status': 'succeeded', 'outputs': {
                'text': '{"ok":true}', 'finish_reason': 'stop', 'contract_version': 'nanhang-model-v1',
                'profile_id': PROFILE, 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
            }},
        })

    settings = configured()
    with client(settings, http_transport=httpx.MockTransport(respond)) as http:
        assert http.follow_redirects is False and http.trust_env is False
        workflow = DifyWorkflowClient(settings, http_client=http)
        workflow.check_app(timeout=3)
        result = workflow.run('合成', json.dumps({'url': 'https://unapproved.test/'}), timeout=3, output_tokens=512)
        assert result.text == '{"ok":true}'
    assert sent == [('GET', BASE + '/info'), ('GET', BASE + '/parameters'),
                    ('POST', f'{BASE}/workflows/{VERSION}/run')]


@pytest.mark.parametrize('method,url', [
    ('POST', BASE + '/workflows/run'), ('GET', f'{BASE}/workflows/{VERSION}/run'),
    ('POST', BASE + '/workflows/another-version/run'), ('POST', BASE + '/chat/completions'),
    ('GET', BASE + '/info?url=https://unapproved.test'), ('GET', BASE + '/info/'),
    ('GET', 'https://dify.example.test/info'), ('GET', 'https://unapproved.test/gateway/v1/info'),
    ('GET', BASE + '/info/../parameters/other'), ('POST', BASE + '/parameters'),
])
def test_dify_guard_rejects_other_paths_before_transport(method, url):
    def unexpected(request):
        pytest.fail('Unapproved destination reached transport')

    with client(http_transport=httpx.MockTransport(unexpected)) as http:
        with pytest.raises(httpx.RequestError, match='outside the approved'):
            http.request(method, url)


def test_dify_guard_rejects_payload_endpoints_and_mutated_profile():
    def unexpected(request):
        pytest.fail('Unapproved payload or binding reached transport')

    settings = configured()
    with client(settings, http_transport=httpx.MockTransport(unexpected)) as http:
        payload = {'inputs': {'system_prompt': '合成', 'user_content': '{}', 'output_tokens': 512},
                   'response_mode': 'blocking', 'user': settings.dify_user}
        for body in [dict(payload, url='https://unapproved.test/'),
                     dict(payload, inputs=dict(payload['inputs'], base_url='https://unapproved.test/'))]:
            with pytest.raises(httpx.RequestError, match='outside the approved'):
                http.post(f'{BASE}/workflows/{VERSION}/run', json=body)
        settings.dify_profile_id = 'unapproved-profile'
        with pytest.raises(httpx.RequestError, match='outside the approved'):
            http.post(f'{BASE}/workflows/{VERSION}/run', json=payload)


def test_dify_guard_does_not_follow_redirects():
    sent = []

    def redirect(request):
        sent.append(str(request.url))
        return httpx.Response(307, headers={'location': 'https://unapproved.test/'})

    settings = configured()
    with client(settings, http_transport=httpx.MockTransport(redirect)) as http:
        with pytest.raises(ExecutionError, match='MODEL_REQUEST_REJECTED'):
            DifyWorkflowClient(settings, http_client=http).run('合成', '{}', timeout=3, output_tokens=512)
    assert sent == [f'{BASE}/workflows/{VERSION}/run']


def test_openai_approval_still_restricts_the_original_deepseek_endpoint():
    base = 'https://api.deepseek.com/v1'
    settings = Settings(_env_file=None, model_backend='openai', model_base_url=base, v07_model_unix_socket='')
    sent = []

    def respond(request):
        sent.append(str(request.url))
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})

    with approved_model_client(settings, base, http_transport=httpx.MockTransport(respond)) as http:
        assert http.post(base + '/chat/completions').status_code == 200
        for method, url in [('GET', base + '/info'), ('POST', base + '/workflows/run'),
                            ('POST', 'https://api.deepseek.com/chat/completions')]:
            with pytest.raises(httpx.RequestError, match='outside the approved'):
                http.request(method, url)
    assert sent == [base + '/chat/completions']


@pytest.mark.parametrize('name', ['v08_eval', 'v08_final_replay'])
def test_eval_clis_select_dify_with_explicit_approval_and_record_binding(name, monkeypatch, tmp_path, capsys):
    from preflight_ai.platform.sop_v07_model import ProbeResult

    module = importlib.import_module('evals.sop_review.' + name)
    settings = configured(model_name='synthetic-model', model_api_key='')
    clients, sent = [], []

    def respond(request):
        sent.append((request.method, str(request.url)))
        if request.method == 'GET':
            if request.url.path.endswith('/info'):
                return httpx.Response(200, json={'mode': 'workflow'})
            return httpx.Response(200, json={'user_input_form': [
                {kind: {'variable': key, 'required': True}}
                for kind, key in [('paragraph', 'system_prompt'), ('paragraph', 'user_content'), ('number', 'output_tokens')]
            ]})
        text = '{"items":[{"status":"ok","quote":"合成"}]}'
        return httpx.Response(200, json={'data': {'status': 'succeeded', 'workflow_id': VERSION, 'outputs': {
            'text': text, 'finish_reason': 'stop', 'profile_id': PROFILE, 'contract_version': 'nanhang-model-v1',
        }}})

    def approved(*args, **kwargs):
        http = approved_model_client(*args, **kwargs, http_transport=httpx.MockTransport(respond))
        clients.append(http)
        return http

    def run(model):
        result = model('synthetic-eval', '合成系统', {'sample': '合成'}, ProbeResult, timeout=3, output_tokens=512)
        return {'status': result.items[0].status}

    monkeypatch.setattr(module, 'Settings', lambda **kwargs: settings)
    monkeypatch.setattr(module, 'approved_model_client', approved)
    manifest, output = tmp_path / 'manifest.json', tmp_path / 'report.json'
    manifest.write_text('{"version":1,"samples":[{"id":"synthetic"}]}', encoding='utf-8')
    if name == 'v08_eval':
        monkeypatch.setattr(module, 'run_manifest', lambda manifest, settings, model, **kwargs: [run(model)])
    else:
        monkeypatch.setattr(module, 'run_final', lambda sample, settings, model, **kwargs: run(model))
    arguments = ['eval', '--approved-model-base', BASE, '--approved-workflow-id', VERSION,
                 '--approved-profile-id', PROFILE,
                 '--manifest', str(manifest), '--output', str(output), '--scratch', str(tmp_path / 'scratch')]
    if name == 'v08_final_replay':
        arguments += ['--approved-model', '--repeats', '1']
    monkeypatch.setattr('sys.argv', arguments)
    module.main()
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['model_binding'] == {
        'backend': 'dify_workflow', 'base': BASE, 'workflow_id': VERSION,
        'profile_id': PROFILE, 'contract': 'nanhang-model-v1',
    }
    assert 'synthetic-app-key' not in json.dumps(report)
    assert clients and all(http.is_closed for http in clients)
    assert ('POST', f'{BASE}/workflows/{VERSION}/run') in sent


@pytest.mark.parametrize('name', ['v08_eval', 'v08_final_replay'])
def test_eval_cli_releases_transport_when_manifest_is_invalid(name, monkeypatch, tmp_path):
    module = importlib.import_module('evals.sop_review.' + name)
    clients = []
    monkeypatch.setattr(module, 'Settings', lambda **kwargs: configured(model_name='synthetic'))

    def approved(*args, **kwargs):
        http = approved_model_client(*args, **kwargs, http_transport=httpx.MockTransport(
            lambda request: pytest.fail('Invalid manifest must not reach transport')))
        clients.append(http)
        return http

    monkeypatch.setattr(module, 'approved_model_client', approved)
    manifest = tmp_path / 'invalid.json'
    manifest.write_text('{', encoding='utf-8')
    args = ['eval', '--approved-model-base', BASE, '--approved-workflow-id', VERSION, '--approved-profile-id', PROFILE,
            '--manifest', str(manifest), '--output', str(tmp_path / 'report.json'), '--scratch', str(tmp_path / 'scratch')]
    if name == 'v08_final_replay':
        args += ['--approved-model']
    monkeypatch.setattr('sys.argv', args)
    try:
        with pytest.raises(json.JSONDecodeError):
            module.main()
        assert all(http.is_closed for http in clients)
    finally:
        for http in clients:
            http.close()


def test_approved_model_client_validates_multi_workflow_streaming_routes():
    wf2 = '11111111-1111-4111-8111-111111111112'
    prof2 = 'dify-minutes-deepseek-flash-v1'
    multi = configured(
        dify_transport_mode='streaming',
        minutes_workflow_id=wf2,
        minutes_api_key='app-minutes-key',
        minutes_profile_id=prof2,
    )
    client = approved_model_client(
        multi, BASE,
        approved_workflow_ids={VERSION, wf2},
        approved_profile_ids={PROFILE, prof2},
        http_transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    try:
        res = client.post(
            f'{BASE}/workflows/{wf2}/run',
            json={'inputs': {'system_prompt': 's', 'user_content': 'u', 'output_tokens': 16},
                  'response_mode': 'streaming', 'user': multi.dify_user},
        )
        assert res.status_code == 200
    finally:
        client.close()

    with pytest.raises(ValueError, match='approved Dify base, workflow and profile'):
        approved_model_client(multi, BASE, approved_workflow_id=VERSION, approved_profile_id=PROFILE)
