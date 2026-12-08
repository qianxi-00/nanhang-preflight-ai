import json
from pathlib import Path
import socket
import subprocess
import sys
from time import monotonic, sleep

import httpx
import pytest

from evals.sop_review import v08_synthetic_e2e as harness


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def gateway():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, '-B', str(ROOT / 'evals/sop_review/v08_synthetic_e2e_gateway.py'),
         '--host', '127.0.0.1', '--port', str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=2) as client:
            deadline = monotonic() + 10
            while monotonic() < deadline:
                assert process.poll() is None, process.stderr.read().decode()
                try:
                    if client.get('/healthz').status_code == 200:
                        break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    pass
                sleep(0.05)
            else:
                pytest.fail('Synthetic gateway did not become ready')
            yield client
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()


def request_model(client, payload, cap=1024):
    response = client.post('/v1/chat/completions', json={
        'model': 'synthetic-offline', 'response_format': {'type': 'json_schema'}, 'max_tokens': cap,
        'messages': [{'role': 'system', 'content': '返回合成 JSON'},
                     {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}],
    })
    response.raise_for_status()
    body = response.json()
    return json.loads(body['choices'][0]['message']['content'])


def test_gateway_records_backend_and_each_requested_output_budget(gateway):
    for cap in (512, 1024):
        assert request_model(gateway, {'sample': '合成'}, cap) == {
            'items': [{'status': 'ok', 'quote': '合成'}],
        }
    metrics = gateway.get('/metrics').json()
    assert metrics['counts'] == {'probe': 2, 'http_requests': 2}
    assert metrics['calls'] == [
        {'backend': 'openai', 'category': 'probe', 'output_tokens': cap} for cap in (512, 1024)
    ]


@pytest.fixture
def acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, '__file__', str(tmp_path / 'evals/sop_review/v08_synthetic_e2e.py'))
    for name in ('Dockerfile', 'pyproject.toml', 'uv.lock'):
        (tmp_path / name).write_text('synthetic', encoding='utf-8')
    monkeypatch.setattr(harness.shutil, 'which', lambda name: 'synthetic-openssl')

    def command(runner, arguments, **options):
        if arguments[:3] == ['docker', 'context', 'inspect']:
            return json.dumps([{'Endpoints': {'docker': {'Host': 'npipe:////./pipe/synthetic'}}}])
        if arguments[0] == 'synthetic-openssl':
            if '-keyout' in arguments:
                Path(arguments[arguments.index('-keyout') + 1]).touch()
            return ''
        if arguments[:2] == ['docker', 'compose']:
            if arguments[-1] == 'version':
                return 'Docker Compose synthetic'
            assert arguments[-3:] == ['config', '--format', 'json']
            model = read_env(runner.runtime / 'model.env')
            api = read_env(runner.runtime / 'api.env')
            return json.dumps({'networks': {'candidate': {'internal': True}, 'database': {'internal': True}},
                               'services': {'worker': {'environment': model}, 'api': {'environment': api}}})
        if arguments[:2] == ['docker', 'ps']:
            return ''
        if arguments == ['git', 'rev-parse', 'HEAD']:
            return 'synthetic-head'
        raise AssertionError('Unexpected external command')

    monkeypatch.setattr(harness.Acceptance, 'command', command)
    return harness.Acceptance


def read_env(path):
    return dict(line.split('=', 1) for line in path.read_text(encoding='utf-8').splitlines())


def test_harness_generates_same_offline_model_binding_for_api_and_worker(acceptance, monkeypatch):
    monkeypatch.setenv('MODEL_BACKEND', 'hiagent_workflow')
    runner = acceptance(5, backend='openai')
    runner.configure()
    worker = read_env(runner.runtime / 'model.env')
    api = read_env(runner.runtime / 'api.env')
    assert worker.items() <= api.items()
    assert worker['MODEL_BACKEND'] == 'openai'
    assert worker['MODEL_NAME'] == 'synthetic-offline'
    assert worker['V07_MODEL_OUTPUT_TOKENS'] == '64000'
    assert runner.report['backend'] == 'openai'
    assert worker['MODEL_BASE_URL'] == 'http://gateway:8080/v1'
    assert not worker['MODEL_API_KEY']


def test_harness_checks_frozen_binding_and_output_budget(acceptance):
    runner = acceptance(5, backend='openai')
    binding = {'backend': 'openai'}
    snapshot = {'tasks': [{'id': 'synthetic-task', 'plan': {
        'model': 'synthetic-offline', 'model_binding': binding, 'limits': {'output': 64000},
    }}]}
    runner.verify_model_plans(snapshot)
    snapshot['tasks'][0]['plan']['model_binding'] = {'backend': 'unexpected'}
    with pytest.raises(AssertionError, match='binding'):
        runner.verify_model_plans(snapshot)
    snapshot['tasks'][0]['plan']['model_binding'] = binding
    snapshot['tasks'][0]['plan']['limits']['output'] = 256
    with pytest.raises(AssertionError, match='output'):
        runner.verify_model_plans(snapshot)


def test_actual_structured_adapter_uses_local_gateway_and_preserves_call_caps(gateway):
    from preflight_ai.platform.config import Settings
    from preflight_ai.platform.sop_v07_model import ProbeResult, create_structured_model

    settings = Settings(
        _env_file=None, model_backend='openai', model_name='synthetic-offline', model_api_key='',
        model_base_url=str(gateway.base_url).rstrip('/') + '/v1',
        v07_model_structure='auto', v07_model_thinking=None, v07_model_unix_socket='',
    )
    model = create_structured_model(settings)
    try:
        assert model.probe(10) == 'json_schema'
        result = model('synthetic', '返回合成 JSON', {'sample': '合成'}, ProbeResult, timeout=10, output_tokens=1024)
        assert result.model_dump() == {'items': [{'status': 'ok', 'quote': '合成'}]}
    finally:
        model.close()
    metrics = gateway.get('/metrics').json()
    assert metrics['calls'] == [
        {'backend': 'openai', 'category': 'probe', 'output_tokens': cap} for cap in (512, 1024)
    ]


def test_both_protocols_keep_coverage_minutes_and_recovery_semantics(gateway):
    part = {'phase': 'main', 'segment_id': 's1', 'seq': 1, 'text': '已核对岗位。'}
    question = {'phase': 'main', 'segment_id': 's2', 'seq': 2, 'text': '备用终端在哪里？'}
    rule = {'id': 'r1', 'recognitionPoints': [{'name': '核对岗位'}, {'name': '清点'}]}
    reference = {'phase': 'main', 'segment_id': 's1', 'seq': 1, 'quote': '已核对岗位。'}
    for operation in ('scan', 'reread'):
        coverage = request_model(gateway, {
            'operation': operation, 'phase': 'main', 'rules': [rule], 'segments': [part, question],
        })
        assert [(point['point_name'], point['status'], point['evidence']) for point in coverage['points']] == [
            ('核对岗位', 'covered', [reference]), ('清点', 'uncovered', []),
        ]
    scan_input = {'rules': [rule], 'segments': [part, question], 'include_other': True}
    scan = request_model(gateway, scan_input)
    assert [(item['kind'], item['evidence'][0]['quote']) for item in scan['candidates']] == [
        ('statement', '已核对岗位。'), ('question', '备用终端在哪里？'),
    ]
    draft_input = {'coverage_evidence': [reference], 'candidates': scan['candidates'], 'segments': [part, question]}
    draft = request_model(gateway, draft_input)
    assert draft == {'blocks': [
        {'phase': 'main', 'kind': 'paragraph', 'text': '已核对岗位。',
         'evidence': [{'phase': 'main', 'segment_id': 's1', 'seq': 1, 'quote': '已核对岗位。'}]},
        {'phase': 'main', 'kind': 'paragraph', 'text': '备用终端在哪里？',
         'evidence': [{'phase': 'main', 'segment_id': 's2', 'seq': 2, 'quote': '备用终端在哪里？'}]},
    ]}
    assert request_model(gateway, dict(draft_input, problems=['synthetic'])) == draft
    assert gateway.post('/control', json={'mode': 'invalid_minutes'}).status_code == 200
    for payload in (scan_input, dict(scan_input, problems=['synthetic'])):
        invalid = request_model(gateway, payload)
        assert {item['evidence'][0]['quote'] for item in invalid['candidates']} == {'合成注入的不可定位引文'}
    assert gateway.post('/control', json={'mode': 'healthy'}).status_code == 200
    assert request_model(gateway, scan_input) == scan
    assert gateway.get('/metrics').json()['counts'] == {
        'coverage.scan.main': 1, 'coverage.reread.main': 1, 'minutes.scan': 3,
        'minutes.scan.repair': 1, 'minutes.draft': 1, 'minutes.draft.repair': 1, 'http_requests': 8,
    }


@pytest.mark.parametrize('method', ['json_object', 'function_calling'])
def test_openai_gateway_retains_json_schema_only_protocol(gateway, method):
    response = gateway.post('/v1/chat/completions', json={
        'model': 'synthetic-offline', 'response_format': {'type': method}, 'max_tokens': 512,
        'messages': [{'role': 'user', 'content': '{"sample":"合成"}'}],
    })
    assert response.status_code == 400
    assert gateway.get('/metrics').json()['counts'] == {}


def test_harness_cli_exposes_backend_selection_without_starting_docker():
    response = subprocess.run([sys.executable, '-B', str(ROOT / 'evals/sop_review/v08_synthetic_e2e.py'), '--help'],
                              capture_output=True, text=True, check=False)
    assert response.returncode == 0
    assert '--backend {openai}' in response.stdout


def test_harness_default_and_unique_resource_names_are_preserved(acceptance):
    first = acceptance(5)
    second = acceptance(5, backend='openai')
    assert first.backend == 'openai'
    assert first.project != second.project
    assert first.runtime != second.runtime
    assert first.image != second.image


@pytest.mark.parametrize('bad_call', [
    {'backend': 'hiagent_workflow', 'category': 'minutes.scan', 'output_tokens': 64000},
    {'backend': 'openai', 'category': 'minutes.scan', 'output_tokens': 512},
])
def test_harness_final_audit_rejects_wrong_backend_or_task_budget(acceptance, monkeypatch, bad_call):
    runner = acceptance(5, backend='openai')
    monkeypatch.setattr(harness, 'sleep', lambda seconds: None)
    monkeypatch.setattr(runner, 'metrics', lambda: {'calls': [bad_call], 'counts': {'http_requests': 1}})
    with pytest.raises(AssertionError, match='backend|budget'):
        runner.finish_audit()
    assert runner.report['result'] != 'passed'
