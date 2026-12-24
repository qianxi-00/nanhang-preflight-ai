from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Literal

import httpx
import pytest
from pydantic import create_model
import uvicorn

from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import HiAgentStructuredModel, HiAgentWorkflowClient
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, TransportError, create_structured_model
from tools.hiagent_mock_proxy import (
    API_PREFIX,
    ProxyConfig,
    RunRecord,
    RunStore,
    WorkflowInput,
    build_upstream_payload,
    create_app,
)


PROBE_JSON = '{"items":[{"status":"ok","quote":"合成"}]}'
Choice = create_model('Choice', decision=(Literal['retain', 'revoke'], ...))


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv('CONFIG_FILE', raising=False)
    for name in Settings.model_fields:
        if name == 'model_backend' or name.startswith(('hiagent_', 'v07_model_', 'sop_', 'minutes_', 'qa_')):
            monkeypatch.delenv(name.upper(), raising=False)


class _FakeOpenAIUpstream:
    """Loopback fake OpenAI `/v1/chat/completions` server."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []
        self._lock = Lock()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length else b''
                body = json.loads(raw.decode('utf-8')) if raw else {}
                record = {
                    'path': self.path,
                    'authorization': self.headers.get('Authorization', ''),
                    'body': body,
                }
                with outer._lock:
                    outer.requests.append(record)
                status, payload = outer.handler(record)
                encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                try:
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.server.daemon_threads = True
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.server.server_port}/v1'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _RunningProxy:
    """Runs the real FastAPI `hiagent_mock_proxy` app on an ephemeral loopback port."""

    def __init__(self, config: ProxyConfig):
        self.config = config
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        app = create_app(config)
        uv_cfg = uvicorn.Config(app, host='127.0.0.1', port=self.port, log_level='warning', access_log=False)
        self.server = uvicorn.Server(uv_cfg)
        self.thread = Thread(target=self._serve, daemon=True)

    def _serve(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self.server.serve(sockets=[self.sock]))
        finally:
            loop.close()

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    def __enter__(self):
        self.thread.start()
        deadline = monotonic() + 5.0
        with httpx.Client(trust_env=False) as client:
            while monotonic() < deadline:
                try:
                    resp = client.get(f'{self.base_url}/healthz', timeout=0.5)
                    if resp.status_code == 200:
                        return self
                except httpx.HTTPError:
                    sleep(0.02)
        raise RuntimeError('hiagent_mock_proxy failed to start in time')

    def __exit__(self, *_args):
        self.server.should_exit = True
        self.thread.join(timeout=5)
        try:
            self.sock.close()
        except OSError:
            pass


def _settings(base_url: str, **overrides) -> Settings:
    values = {
        '_env_file': None,
        'model_backend': 'hiagent_workflow',
        'hiagent_base_url': base_url,
        'hiagent_api_key': 'mock-unified-key',
        'hiagent_user_id': 'nanhang-preflight-ai',
        'hiagent_transport_mode': 'async',
        'hiagent_poll_interval_seconds': 0.02,
        'hiagent_no_debug': True,
        'model_timeout_seconds': 10.0,
    }
    return Settings(**(values | overrides))


def _default_openai_handler(req: dict):
    system_msg = req['body']['messages'][0]['content']
    if '结构化能力探测' in system_msg:
        content = PROBE_JSON
        total_tokens = 25
    else:
        thinking_type = req['body'].get('thinking', {}).get('type')
        content = '{"decision":"revoke"}' if thinking_type == 'enabled' else '{"decision":"retain"}'
        total_tokens = 432
    return 200, {
        'id': 'chatcmpl-test',
        'object': 'chat.completion',
        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}],
        'usage': {'prompt_tokens': 100, 'completion_tokens': total_tokens - 100, 'total_tokens': total_tokens},
    }


def test_healthz_and_apikey_auth_rejection():
    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            extra_keys=('mock-extra-qa-key',),
            upstream_base_url=upstream.base_url,
            upstream_api_key='upstream-secret',
            upstream_model='deepseek-flash',
        )
        with _RunningProxy(cfg) as proxy:
            with httpx.Client(trust_env=False) as http:
                health = http.get(f'{proxy.base_url}/healthz')
                assert health.status_code == 200
                assert health.json() == {'status': 'ok'}

                for path in (
                    '/run_app_workflow',
                    '/query_run_app_process',
                    '/sync_run_app_workflow',
                    '/stop_run_app_workflow',
                ):
                    r_missing = http.post(f'{proxy.base_url}{API_PREFIX}{path}', json={})
                    assert r_missing.status_code == 401
                    assert r_missing.json()['error_code'] == 'LLMAuthorizationError'

                    r_wrong = http.post(
                        f'{proxy.base_url}{API_PREFIX}{path}',
                        headers={'Apikey': 'wrong-key'},
                        json={},
                    )
                    assert r_wrong.status_code == 401
                    assert r_wrong.json()['error_code'] == 'LLMAuthorizationError'

            # Real HiAgentWorkflowClient rejects wrong Apikey cleanly as non-retryable ExecutionError
            bad_client = HiAgentWorkflowClient(_settings(proxy.base_url, hiagent_api_key='bad-key'))
            try:
                with pytest.raises(ExecutionError) as caught:
                    bad_client.run('sys', '{}', timeout=3, output_tokens=256, capability='sop_review')
                assert caught.value.code == 'MODEL_REQUEST_REJECTED'
                assert caught.value.retryable is False
            finally:
                bad_client.close()

            # Extra configured key works end-to-end
            extra_client = HiAgentWorkflowClient(
                _settings(proxy.base_url, hiagent_api_key='mock-extra-qa-key', hiagent_transport_mode='sync')
            )
            try:
                comp = extra_client.run('sys', '{}', timeout=3, output_tokens=256, capability='qa')
                assert comp.status == 'success'
                assert json.loads(comp.output) == {'output': '{"decision":"retain"}'}
            finally:
                extra_client.close()


def test_async_submit_poll_thinking_branches_and_telemetry():
    events: list[dict] = []
    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_api_key='upstream-secret',
            upstream_model='deepseek-flash',
        )
        with _RunningProxy(cfg) as proxy:
            settings = _settings(
                proxy.base_url,
                hiagent_transport_mode='async',
                hiagent_prefer_sync_capabilities=(),
                sop_final_review_thinking='enabled',
                minutes_thinking='enabled',
            )
            model = create_structured_model(settings, observer=events.append)
            try:
                assert isinstance(model, HiAgentStructuredModel)
                r_review = model('k1', '判断。', {'n': 1}, Choice, timeout=5, output_tokens=1024, capability='sop_review')
                r_final = model('k2', '终审。', {'n': 2}, Choice, timeout=5, output_tokens=1024, capability='sop_final_review')
                r_min = model('k3', '纪要。', {'n': 3}, Choice, timeout=5, output_tokens=1024, capability='minutes_compose')
                r_qa = model('k4', '问答。', {'n': 4}, Choice, timeout=5, output_tokens=1024, capability='qa')
            finally:
                model.close()

        assert (r_review.decision, r_final.decision, r_min.decision, r_qa.decision) == (
            'retain',
            'revoke',
            'revoke',
            'retain',
        )

        # Zero implicit probe calls + 4 capability calls = 4 upstream requests
        assert len(upstream.requests) == 4
        assert all(r['path'] == '/v1/chat/completions' for r in upstream.requests)
        assert all(r['authorization'] == 'Bearer upstream-secret' for r in upstream.requests)
        assert all(r['body']['model'] == 'deepseek-flash' for r in upstream.requests)
        assert all(r['body']['temperature'] == 0 for r in upstream.requests)
        assert all(r['body']['response_format'] == {'type': 'json_object'} for r in upstream.requests)

        actual_calls = [r['body'] for r in upstream.requests if '结构化能力探测' not in r['body']['messages'][0]['content']]
        assert [(b['thinking'], b['max_tokens'], b.get('reasoning_effort')) for b in actual_calls] == [
            ({'type': 'disabled'}, 16384, None),
            ({'type': 'enabled'}, 32768, 'low'),
            ({'type': 'enabled'}, 32768, 'low'),
            ({'type': 'disabled'}, 16384, None),
        ]

        # Telemetry checks
        assert len(events) == 4
        for ev in events:
            assert ev['mode'] == 'async'
            assert ev['outcome'] == 'ok'
            assert ev['cost_token'] == 432
            assert isinstance(ev['cost_ms'], int) and ev['cost_ms'] >= 0
            assert ev['run_id'].startswith('run-')


def test_sync_call_end_to_end():
    events: list[dict] = []
    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_api_key='upstream-secret',
            upstream_model='deepseek-flash',
        )
        with _RunningProxy(cfg) as proxy:
            settings = _settings(proxy.base_url, hiagent_transport_mode='sync', minutes_thinking='enabled')
            model = create_structured_model(settings, observer=events.append)
            try:
                res_min = model('k1', '纪要。', {'x': 1}, Choice, timeout=5, output_tokens=512, capability='minutes_compose')
                res_review = model('k2', '初审。', {'x': 2}, Choice, timeout=5, output_tokens=512, capability='sop_review')
            finally:
                model.close()

        assert (res_min.decision, res_review.decision) == ('revoke', 'retain')
        actual_calls = [r['body'] for r in upstream.requests if '结构化能力探测' not in r['body']['messages'][0]['content']]
        assert [(b['thinking'], b['max_tokens'], b.get('reasoning_effort')) for b in actual_calls] == [
            ({'type': 'enabled'}, 32768, 'low'),
            ({'type': 'disabled'}, 16384, None),
        ]
        assert events[-1]['mode'] == 'sync'
        assert events[-1]['cost_token'] == 432
        assert isinstance(events[-1]['cost_ms'], int) and events[-1]['cost_ms'] >= 0


def test_stop_run_app_workflow_active_cancel():
    upstream_entered = Event()
    release_upstream = Event()

    def slow_handler(req: dict):
        upstream_entered.set()
        release_upstream.wait(timeout=10.0)
        return _default_openai_handler(req)

    events: list[dict] = []
    cancel_event = Event()
    with _FakeOpenAIUpstream(slow_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
        )
        try:
            with _RunningProxy(cfg) as proxy:
                client = HiAgentWorkflowClient(
                    _settings(
                        proxy.base_url,
                        hiagent_transport_mode='async',
                        hiagent_prefer_sync_capabilities=(),
                        hiagent_poll_interval_seconds=0.05,
                    ),
                    observer=events.append,
                )
                try:
                    def trigger_cancel():
                        if upstream_entered.wait(timeout=3.0):
                            cancel_event.set()

                    canceller = Thread(target=trigger_cancel, daemon=True)
                    canceller.start()
                    started = monotonic()
                    with pytest.raises(CallCancelled):
                        client.run(
                            'sys',
                            '{}',
                            timeout=10,
                            output_tokens=256,
                            capability='sop_review',
                            cancel_event=cancel_event,
                        )
                    elapsed = monotonic() - started
                    canceller.join(timeout=2.0)
                finally:
                    client.close()

                assert elapsed < 2.5
                assert len(events) == 1
                run_id = events[0]['run_id']
                assert run_id.startswith('run-')

                # Verify proxy marked run as stopped and will not flip it back to success
                with httpx.Client(trust_env=False) as http:
                    polled = http.post(
                        f'{proxy.base_url}{API_PREFIX}/query_run_app_process',
                        headers={'Apikey': 'mock-unified-key'},
                        json={'RunID': run_id, 'UserID': 'nanhang-preflight-ai'},
                    )
                    assert polled.status_code == 200
                    assert polled.json()['status'] == 'stopped'

                    logs = http.get(
                        f'{proxy.base_url}/admin/logs',
                        headers={'Apikey': 'mock-unified-key'},
                    )
                    assert logs.status_code == 200
                    log_data = logs.json()
                    assert log_data['summary']['stopped'] == 1
                    assert log_data['items'][0]['run_id'] == run_id
                    assert log_data['items'][0]['status'] == 'stopped'
        finally:
            release_upstream.set()


def test_upstream_429_maps_to_llm_rate_limit_error():
    def rate_limit_handler(_req: dict):
        return 429, {'error': {'message': 'rate limit exceeded'}}

    with _FakeOpenAIUpstream(rate_limit_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
        )
        with _RunningProxy(cfg) as proxy:
            with httpx.Client(trust_env=False) as http:
                raw = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key'},
                    json={
                        'UserID': 'u1',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': 'sys',
                            'user_content': '{}',
                            'capability': 'sop_review',
                            'thinking': 'disabled',
                        }),
                    },
                )
                assert raw.status_code == 200
                body = raw.json()
                assert body['status'] == 'failed'
                assert body['code'] == 429
                assert body['error_code'] == 'LLMRateLimitError'

            for mode in ('async', 'sync'):
                client = HiAgentWorkflowClient(_settings(proxy.base_url, hiagent_transport_mode=mode))
                try:
                    with pytest.raises(TransportError) as caught:
                        client.run('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
                    assert caught.value.code == 'MODEL_UNAVAILABLE'
                    assert caught.value.status == 429
                    assert caught.value.retryable is True
                finally:
                    client.close()


def test_upstream_503_and_timeout_error_mapping():
    mode_flag = {'behavior': '503'}
    release_slow = Event()

    def handler(_req: dict):
        if mode_flag['behavior'] == '503':
            return 503, {'error': {'message': 'service unavailable'}}
        release_slow.wait(timeout=5.0)
        return 200, {'choices': [{'message': {'content': '{}'}}]}

    with _FakeOpenAIUpstream(handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
            upstream_timeout_seconds=0.35,
        )
        try:
            with _RunningProxy(cfg) as proxy:
                # 503 -> LLMUnavailableError -> TransportError('MODEL_UNAVAILABLE')
                client = HiAgentWorkflowClient(_settings(proxy.base_url, hiagent_transport_mode='async'))
                try:
                    with pytest.raises(TransportError) as caught_503:
                        client.run('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
                    assert caught_503.value.code == 'MODEL_UNAVAILABLE'
                    assert caught_503.value.retryable is True

                    # Timeout -> status='timeout' / LLMTimeoutError -> TransportError('MODEL_TIMEOUT')
                    mode_flag['behavior'] = 'timeout'
                    with pytest.raises(TransportError) as caught_to:
                        client.run('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
                    assert caught_to.value.code == 'MODEL_TIMEOUT'
                    assert caught_to.value.retryable is True
                finally:
                    client.close()
        finally:
            release_slow.set()


def test_capability_fallback_lru_eviction_and_safe_logging(caplog):
    # 1. Bounded LRU eviction
    store = RunStore(max_runs=3)
    for i in range(5):
        rec = RunRecord(run_id=f'run-{i}', user_id='u1', capability='qa', thinking='disabled', started_at=0.0, status='success')
        store.put(rec)
    assert store.get('run-0') is None
    assert store.get('run-1') is None
    assert store.get('run-2') is not None
    assert store.get('run-4') is not None

    # 2. Capability fallback when `thinking` is omitted + verify zero secret/content leakage in logs
    secret_apikey = 'super-secret-hiagent-key-999'
    secret_upstream_key = 'sk-upstream-secret-888'
    sensitive_prompt = 'CONFIDENTIAL_SYSTEM_PROMPT_SENTINEL'
    sensitive_transcript = 'CONFIDENTIAL_TRANSCRIPT_SENTINEL_CA1234'

    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key=secret_apikey,
            upstream_base_url=upstream.base_url,
            upstream_api_key=secret_upstream_key,
            upstream_model='deepseek-flash',
        )
        with caplog.at_level(logging.INFO, logger='hiagent.mock_proxy'):
            with _RunningProxy(cfg) as proxy:
                with httpx.Client(trust_env=False) as http:
                    resp = http.post(
                        f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                        headers={'Apikey': secret_apikey},
                        json={
                            'UserID': 'u1',
                            'NoDebug': True,
                            'InputData': json.dumps({
                                'system_prompt': sensitive_prompt,
                                'user_content': sensitive_transcript,
                                'capability': 'sop_final_review',
                                'thinking': '',
                            }),
                        },
                    )
                    assert resp.status_code == 200
                    assert resp.json()['status'] == 'success'

        assert upstream.requests[0]['body']['thinking'] == {'type': 'enabled'}
        assert upstream.requests[0]['body']['max_tokens'] == 32768
        assert upstream.requests[0]['body']['reasoning_effort'] == 'low'

        log_text = '\n'.join(rec.getMessage() for rec in caplog.records)
        assert 'hiagent_mock_run' in log_text
        assert 'capability=sop_final_review' in log_text
        assert 'thinking=enabled' in log_text
        assert 'status=success' in log_text
        assert 'costToken=432' in log_text
        for forbidden in (secret_apikey, secret_upstream_key, sensitive_prompt, sensitive_transcript):
            assert forbidden not in log_text


def test_cli_entrypoint_starts_and_serves_healthz():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]

    script = Path(__file__).resolve().parents[1] / 'tools' / 'hiagent_mock_proxy.py'
    env = dict(os.environ)
    env.update(
        HIAGENT_MOCK_API_KEY='cli-smoke-key',
        UPSTREAM_BASE_URL='http://127.0.0.1:1/v1',
        UPSTREAM_MODEL='deepseek-flash',
    )
    proc = subprocess.Popen(
        [sys.executable, str(script), '--host', '127.0.0.1', '--port', str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = monotonic() + 8.0
        ok = False
        with httpx.Client(trust_env=False) as http:
            while monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    resp = http.get(f'http://127.0.0.1:{port}/healthz', timeout=0.5)
                    if resp.status_code == 200 and resp.json() == {'status': 'ok'}:
                        ok = True
                        break
                except httpx.HTTPError:
                    sleep(0.05)
        assert ok, f'CLI proxy failed to become healthy (rc={proc.poll()})'
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_safer_defaults_require_upstream_base_url_and_loopback_host(monkeypatch):
    monkeypatch.delenv('UPSTREAM_BASE_URL', raising=False)
    monkeypatch.delenv('HIAGENT_MOCK_HOST', raising=False)
    assert ProxyConfig().upstream_base_url == ''
    with pytest.raises(ValueError, match='UPSTREAM_BASE_URL'):
        ProxyConfig.from_env()

    monkeypatch.setenv('UPSTREAM_BASE_URL', '   ')
    with pytest.raises(ValueError, match='UPSTREAM_BASE_URL'):
        ProxyConfig.from_env()

    script = Path(__file__).resolve().parents[1] / 'tools' / 'hiagent_mock_proxy.py'
    env = dict(os.environ)
    env.pop('UPSTREAM_BASE_URL', None)
    env.pop('HIAGENT_MOCK_HOST', None)
    res = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode != 0
    assert 'UPSTREAM_BASE_URL' in res.stderr

    # Verify default CLI --host binds to 127.0.0.1 when HIAGENT_MOCK_HOST is unset
    import tools.hiagent_mock_proxy as proxy_mod

    recorded: dict = {}

    def fake_run(app, *, host, port, access_log, server_header=True):
        recorded['host'] = host
        recorded['port'] = port
        recorded['server_header'] = server_header

    monkeypatch.setenv('UPSTREAM_BASE_URL', 'http://127.0.0.1:9/v1')
    monkeypatch.setattr(proxy_mod.uvicorn, 'run', fake_run)
    proxy_mod.main(['--port', '18099'])
    assert recorded == {'host': '127.0.0.1', 'port': 18099, 'server_header': False}


def test_admin_logs_jsonl_persistence_reload_rotation_and_redaction(tmp_path, monkeypatch):
    log_file = tmp_path / 'nested' / 'logs' / 'runs.jsonl'
    secret_apikey = 'proxy-secret-apikey-777'
    secret_upstream = 'sk-upstream-secret-666'
    secret_system = 'CONFIDENTIAL_SYSTEM_PROMPT_LOG_GUARD'
    secret_user = 'CONFIDENTIAL_TRANSCRIPT_LOG_GUARD_CZ3101'
    secret_llm_output = 'CONFIDENTIAL_RAW_LLM_RESPONSE_SENTINEL'

    mode = {'status': 200}

    def custom_handler(req: dict):
        if mode['status'] == 429:
            return 429, {'error': {'message': 'too many requests'}}
        return 200, {
            'id': 'chatcmpl-log-test',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': json.dumps({'note': secret_llm_output})}}],
            'usage': {'prompt_tokens': 120, 'completion_tokens': 80, 'total_tokens': 200},
        }

    # Verify ProxyConfig.from_env() reads HIAGENT_MOCK_LOG_FILE (default empty)
    monkeypatch.setenv('UPSTREAM_BASE_URL', 'http://127.0.0.1:9/v1')
    monkeypatch.delenv('HIAGENT_MOCK_LOG_FILE', raising=False)
    assert ProxyConfig.from_env().log_file == ''
    monkeypatch.setenv('HIAGENT_MOCK_LOG_FILE', str(log_file))
    assert ProxyConfig.from_env().log_file == str(log_file)

    with _FakeOpenAIUpstream(custom_handler) as upstream:
        cfg = ProxyConfig(
            api_key=secret_apikey,
            extra_keys=('extra-admin-key',),
            upstream_base_url=upstream.base_url,
            upstream_api_key=secret_upstream,
            upstream_model='deepseek-flash',
            log_file=str(log_file),
            max_runs=50,
        )
        with _RunningProxy(cfg) as proxy:
            with httpx.Client(trust_env=False) as http:
                # 1. /admin/logs requires Apikey (401 without or with wrong key)
                assert http.get(f'{proxy.base_url}/admin/logs').status_code == 401
                assert http.get(f'{proxy.base_url}/admin/logs', headers={'Apikey': 'wrong'}).status_code == 401

                # 2. Execute sync success (sop_final_review -> thinking=enabled)
                r1 = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': secret_apikey},
                    json={
                        'UserID': 'u1',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': secret_system,
                            'user_content': secret_user,
                            'capability': 'sop_final_review',
                            'thinking': 'enabled',
                        }),
                    },
                )
                assert r1.status_code == 200 and r1.json()['status'] == 'success'
                run1_id = r1.json()['runId']

                # 3. Execute async success (qa -> thinking=disabled)
                r2_start = http.post(
                    f'{proxy.base_url}{API_PREFIX}/run_app_workflow',
                    headers={'Apikey': secret_apikey},
                    json={
                        'UserID': 'u2',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': secret_system,
                            'user_content': secret_user,
                            'capability': 'qa',
                            'thinking': 'disabled',
                        }),
                    },
                )
                assert r2_start.status_code == 200
                run2_id = r2_start.json()['runId']
                for _ in range(50):
                    q = http.post(
                        f'{proxy.base_url}{API_PREFIX}/query_run_app_process',
                        headers={'Apikey': secret_apikey},
                        json={'RunID': run2_id},
                    ).json()
                    if q['status'] != 'processing':
                        break
                    sleep(0.02)
                assert q['status'] == 'success'

                # 4. Execute sync failed (upstream 429)
                mode['status'] = 429
                r3 = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': secret_apikey},
                    json={
                        'UserID': 'u3',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': secret_system,
                            'user_content': secret_user,
                            'capability': 'sop_review',
                            'thinking': 'disabled',
                        }),
                    },
                )
                assert r3.status_code == 200 and r3.json()['status'] == 'failed'
                run3_id = r3.json()['runId']

                # 5. Query /admin/logs with extra key -> 200, newest first, exact summary
                admin_resp = http.get(
                    f'{proxy.base_url}/admin/logs',
                    headers={'Apikey': 'extra-admin-key'},
                    params={'limit': 50},
                )
                assert admin_resp.status_code == 200
                payload = admin_resp.json()
                summary = payload['summary']
                items = payload['items']
                assert summary['total'] == 3
                assert summary['success'] == 2
                assert summary['stopped'] == 0
                assert summary['failed'] == 1
                assert summary['total_tokens'] == 400
                assert isinstance(summary['avg_cost_ms'], float)
                assert summary['by_capability'] == {'sop_final_review': 1, 'qa': 1, 'sop_review': 1}
                assert summary['by_thinking'] == {'enabled': 1, 'disabled': 2}
                assert [it['run_id'] for it in items] == [run3_id, run2_id, run1_id]
                assert items[0]['http_status'] == 429
                assert items[0]['error_code'] == 'LLMRateLimitError'
                assert items[1]['transport'] == 'async'
                assert items[2]['transport'] == 'sync'
                assert items[2]['upstream_model'] == 'deepseek-flash'

                # Filter by capability / status / limit
                cap_only = http.get(
                    f'{proxy.base_url}/admin/logs',
                    headers={'Apikey': secret_apikey},
                    params={'capability': 'qa', 'status': 'success', 'limit': 1},
                ).json()
                assert cap_only['summary']['total'] == 1
                assert len(cap_only['items']) == 1
                assert cap_only['items'][0]['run_id'] == run2_id

                # Redaction check on /admin/logs response
                raw_admin_text = admin_resp.text
                for forbidden in (secret_apikey, secret_upstream, secret_system, secret_user, secret_llm_output):
                    assert forbidden not in raw_admin_text

        # Verify JSONL file persisted cleanly with zero secrets/transcripts/LLM output
        assert log_file.is_file()
        raw_jsonl = log_file.read_text(encoding='utf-8')
        lines = [json.loads(line) for line in raw_jsonl.splitlines() if line.strip()]
        assert len(lines) == 3
        expected_keys = {
            'timestamp', 'run_id', 'capability', 'thinking', 'transport',
            'status', 'cost_ms', 'cost_token', 'code', 'http_status',
            'error_code', 'upstream_model',
        }
        for row in lines:
            assert set(row.keys()) == expected_keys
        for forbidden in (secret_apikey, secret_upstream, secret_system, secret_user, secret_llm_output):
            assert forbidden not in raw_jsonl

        # 6. Restart a fresh proxy pointing at the same log_file -> startup tail reload works
        reloaded_cfg = ProxyConfig(
            api_key=secret_apikey,
            upstream_base_url=upstream.base_url,
            upstream_api_key=secret_upstream,
            upstream_model='deepseek-flash',
            log_file=str(log_file),
            max_runs=2,  # Tail reload honors max_runs bound
        )
        with _RunningProxy(reloaded_cfg) as proxy2:
            with httpx.Client(trust_env=False) as http:
                reloaded = http.get(
                    f'{proxy2.base_url}/admin/logs',
                    headers={'Apikey': secret_apikey},
                )
                assert reloaded.status_code == 200
                data = reloaded.json()
                assert data['summary']['total'] == 2
                assert [it['run_id'] for it in data['items']] == [run3_id, run2_id]

    # 7. Verify safe size-based rotation creates .1 backup and keeps writing
    from tools.hiagent_mock_proxy import RunLogStore

    rot_file = tmp_path / 'rot' / 'runs.jsonl'
    log_store = RunLogStore(str(rot_file), max_entries=50, max_bytes=1024)
    for i in range(15):
        log_store.append({
            'timestamp': '2026-12-03T00:00:00.000Z',
            'run_id': f'run-rot-{i}',
            'capability': 'sop_review',
            'thinking': 'disabled',
            'transport': 'async',
            'status': 'success',
            'cost_ms': 123,
            'cost_token': 50,
            'code': 0,
            'http_status': 200,
            'error_code': '',
            'upstream_model': 'deepseek-flash',
        })
    backup = rot_file.with_name(rot_file.name + '.1')
    assert rot_file.is_file()
    assert backup.is_file()
    assert backup.stat().st_size > 0
    assert rot_file.stat().st_size <= 1024


def test_proxy_config_env_max_tokens_and_reasoning_effort(monkeypatch):
    monkeypatch.setenv('UPSTREAM_BASE_URL', 'http://127.0.0.1:9/v1')
    for key in (
        'HIAGENT_MOCK_ENABLED_MAX_TOKENS',
        'HIAGENT_MOCK_DISABLED_MAX_TOKENS',
        'HIAGENT_MOCK_REASONING_EFFORT',
        'HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT',
    ):
        monkeypatch.delenv(key, raising=False)

    default_cfg = ProxyConfig.from_env()
    assert default_cfg.enabled_max_tokens == 32768
    assert default_cfg.disabled_max_tokens == 16384
    assert default_cfg.reasoning_effort == 'low'
    assert default_cfg.capability_reasoning_efforts == ()

    wf_enabled = WorkflowInput('u1', True, 'sys', '{}', 'minutes_compose', 'enabled')
    wf_sop_review = WorkflowInput('u1', True, 'sys', '{}', 'sop_review', 'enabled')
    wf_disabled = WorkflowInput('u1', True, 'sys', '{}', 'sop_review', 'disabled')
    wf_live_disabled = WorkflowInput('u1', True, 'sys', '{}', 'sop_live_review', 'disabled')
    _, payload_en = build_upstream_payload(default_cfg, wf_enabled)
    _, payload_rev = build_upstream_payload(default_cfg, wf_sop_review)
    _, payload_dis = build_upstream_payload(default_cfg, wf_disabled)
    _, payload_live = build_upstream_payload(default_cfg, wf_live_disabled)
    assert payload_en['max_tokens'] == 32768 and payload_en['reasoning_effort'] == 'low'
    assert payload_rev['max_tokens'] == 32768 and payload_rev['reasoning_effort'] == 'low'
    assert payload_dis['max_tokens'] == 16384 and 'reasoning_effort' not in payload_dis
    assert payload_live['max_tokens'] == 16384 and 'reasoning_effort' not in payload_live

    # Per-capability overrides can map multiple capabilities and even clear reasoning_effort
    monkeypatch.setenv('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT', 'sop_review=medium, minutes_compose=low, sop_final_review=')
    cap_cfg = ProxyConfig.from_env()
    assert cap_cfg.reasoning_effort_for('sop_review') == 'medium'
    assert cap_cfg.reasoning_effort_for('minutes_compose') == 'low'
    assert cap_cfg.reasoning_effort_for('sop_final_review') == ''
    _, payload_final_empty = build_upstream_payload(cap_cfg, WorkflowInput('u1', True, 'sys', '{}', 'sop_final_review', 'enabled'))
    assert 'reasoning_effort' not in payload_final_empty

    # Empty HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT clears capability overrides
    monkeypatch.setenv('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT', '')
    assert ProxyConfig.from_env().capability_reasoning_efforts == ()

    # Malformed capability override rejected
    monkeypatch.setenv('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT', 'sop_review=ultra')
    with pytest.raises(ValueError, match='HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT'):
        ProxyConfig.from_env()
    monkeypatch.setenv('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT', 'bad-no-equals')
    with pytest.raises(ValueError, match='HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT'):
        ProxyConfig.from_env()
    monkeypatch.setenv('HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT', 'sop_review=high')

    monkeypatch.setenv('HIAGENT_MOCK_ENABLED_MAX_TOKENS', '24576')
    monkeypatch.setenv('HIAGENT_MOCK_DISABLED_MAX_TOKENS', '12288')
    monkeypatch.setenv('HIAGENT_MOCK_REASONING_EFFORT', 'high')
    custom_cfg = ProxyConfig.from_env()
    assert (custom_cfg.enabled_max_tokens, custom_cfg.disabled_max_tokens, custom_cfg.reasoning_effort) == (
        24576, 12288, 'high',
    )
    _, payload_custom = build_upstream_payload(custom_cfg, wf_enabled)
    assert payload_custom['max_tokens'] == 24576 and payload_custom['reasoning_effort'] == 'high'

    # Explicitly setting HIAGENT_MOCK_REASONING_EFFORT="" omits reasoning_effort even on enabled branch
    monkeypatch.setenv('HIAGENT_MOCK_REASONING_EFFORT', '')
    no_effort_cfg = ProxyConfig.from_env()
    assert no_effort_cfg.reasoning_effort == ''
    _, payload_no_effort = build_upstream_payload(no_effort_cfg, wf_enabled)
    assert 'reasoning_effort' not in payload_no_effort

    # Invalid bounds / values rejected
    monkeypatch.setenv('HIAGENT_MOCK_ENABLED_MAX_TOKENS', '255')
    with pytest.raises(ValueError, match='HIAGENT_MOCK_ENABLED_MAX_TOKENS'):
        ProxyConfig.from_env()
    monkeypatch.setenv('HIAGENT_MOCK_ENABLED_MAX_TOKENS', '32768')
    monkeypatch.setenv('HIAGENT_MOCK_DISABLED_MAX_TOKENS', 'not-an-int')
    with pytest.raises(ValueError, match='HIAGENT_MOCK_DISABLED_MAX_TOKENS'):
        ProxyConfig.from_env()
    monkeypatch.setenv('HIAGENT_MOCK_DISABLED_MAX_TOKENS', '16384')
    monkeypatch.setenv('HIAGENT_MOCK_REASONING_EFFORT', 'ultra')
    with pytest.raises(ValueError, match='HIAGENT_MOCK_REASONING_EFFORT'):
        ProxyConfig.from_env()


def test_upstream_finish_reason_length_maps_to_llm_output_limit_error(tmp_path):
    log_file = tmp_path / 'truncated.jsonl'

    def truncated_handler(_req: dict):
        return 200, {
            'id': 'chatcmpl-trunc',
            'choices': [
                {
                    'index': 0,
                    'message': {'role': 'assistant', 'content': '{"decision":"ret'},
                    'finish_reason': 'length',
                }
            ],
            'usage': {'prompt_tokens': 1000, 'completion_tokens': 3096, 'total_tokens': 4096},
        }

    with _FakeOpenAIUpstream(truncated_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
            log_file=str(log_file),
        )
        with _RunningProxy(cfg) as proxy:
            with httpx.Client(trust_env=False) as http:
                raw = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key'},
                    json={
                        'UserID': 'u1',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': 'sys',
                            'user_content': '{}',
                            'capability': 'minutes_compose',
                            'thinking': 'enabled',
                        }),
                    },
                )
                assert raw.status_code == 200
                body = raw.json()
                assert body['status'] == 'failed'
                assert body['code'] == 422
                assert body['error_code'] == 'LLMOutputLimitError'
                assert body['message'] == 'LLMOutputLimitError: upstream response truncated at max_tokens'
                assert body['output'] == ''
                assert body['costToken'] == 4096

                logs = http.get(
                    f'{proxy.base_url}/admin/logs',
                    headers={'Apikey': 'mock-unified-key'},
                ).json()
                assert logs['summary']['failed'] == 1
                assert logs['items'][0]['error_code'] == 'LLMOutputLimitError'
                assert logs['items'][0]['code'] == 422
                assert logs['items'][0]['cost_token'] == 4096

            for mode in ('async', 'sync'):
                client = HiAgentWorkflowClient(_settings(proxy.base_url, hiagent_transport_mode=mode))
                try:
                    with pytest.raises(ExecutionError) as caught:
                        client.run('sys', '{}', timeout=5, output_tokens=256, capability='minutes_compose')
                    assert caught.value.code == 'MODEL_OUTPUT_LIMIT'
                    assert caught.value.retryable is True
                    assert not isinstance(caught.value, TransportError)
                finally:
                    client.close()

    rows = [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines() if line.strip()]
    assert len(rows) == 3
    assert all(r['status'] == 'failed' and r['code'] == 422 and r['error_code'] == 'LLMOutputLimitError' for r in rows)


def test_transient_transport_error_retries_and_succeeds(monkeypatch):
    import asyncio
    from tools import hiagent_mock_proxy as proxy_mod

    monkeypatch.setattr(proxy_mod, '_TRANSPORT_RETRY_DELAYS', (0.01, 0.01))
    attempts = {'count': 0}

    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
        )
        with _RunningProxy(cfg) as proxy:
            app = proxy.server.config.app
            rt = app.state.proxy_runtime
            orig_post = rt.client.post

            async def flaky_post(*args, **kwargs):
                attempts['count'] += 1
                if attempts['count'] == 1:
                    raise httpx.ConnectError('transient connect reset')
                return await orig_post(*args, **kwargs)

            monkeypatch.setattr(rt.client, 'post', flaky_post)
            with httpx.Client(trust_env=False) as http:
                raw = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key'},
                    json={
                        'UserID': 'u1',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': 'sys',
                            'user_content': '{}',
                            'capability': 'minutes_compose',
                            'thinking': 'enabled',
                        }),
                    },
                )
            assert raw.status_code == 200
            assert raw.json()['status'] == 'success'
            assert attempts['count'] == 2
            _ = asyncio  # keep flake linters happy if unused


def test_timeout_not_retried_processing_not_evicted_and_body_limit(monkeypatch):
    from tools import hiagent_mock_proxy as proxy_mod

    monkeypatch.setattr(proxy_mod, '_TRANSPORT_RETRY_DELAYS', (0.01, 0.01))

    # 1. RunStore NEVER evicts active 'processing' runs
    store = RunStore(max_runs=2)
    for i in range(4):
        store.put(
            RunRecord(
                run_id=f'active-{i}',
                user_id='u1',
                capability='qa',
                thinking='disabled',
                started_at=0.0,
                status='processing',
            )
        )
    assert all(store.get(f'active-{i}') is not None for i in range(4))

    # 2. TimeoutException is NOT retried as TransportError (strictly 1 attempt) + Retry-After/413 checks
    attempts = {'count': 0}

    with _FakeOpenAIUpstream(_default_openai_handler) as upstream:
        cfg = ProxyConfig(
            api_key='mock-unified-key',
            upstream_base_url=upstream.base_url,
            upstream_model='deepseek-flash',
            max_request_bytes=2048,
        )
        with _RunningProxy(cfg) as proxy:
            app = proxy.server.config.app
            rt = app.state.proxy_runtime

            async def timeout_post(*_args, **_kwargs):
                attempts['count'] += 1
                raise httpx.ReadTimeout('simulated read timeout')

            monkeypatch.setattr(rt.client, 'post', timeout_post)
            with httpx.Client(trust_env=False) as http:
                resp = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key'},
                    json={
                        'UserID': 'u1',
                        'NoDebug': True,
                        'InputData': json.dumps({
                            'system_prompt': 'sys',
                            'user_content': '{}',
                            'capability': 'risk_interpretation',
                            'thinking': 'disabled',
                        }),
                    },
                )
                assert resp.status_code == 200
                assert resp.json()['status'] == 'timeout'
                assert attempts['count'] == 1

                # Oversized request rejected with 413
                big_resp = http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key'},
                    content=('{"x":"' + ('A' * 3000) + '"}').encode('utf-8'),
                    headers_extra=None,
                ) if False else http.post(
                    f'{proxy.base_url}{API_PREFIX}/sync_run_app_workflow',
                    headers={'Apikey': 'mock-unified-key', 'Content-Type': 'application/json'},
                    content=('{"x":"' + ('A' * 3000) + '"}').encode('utf-8'),
                )
                assert big_resp.status_code == 413

