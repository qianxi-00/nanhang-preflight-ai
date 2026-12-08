from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, create_model

from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import (
    PROBE_METHOD,
    HiAgentStructuredModel,
    HiAgentWorkflowClient,
    binding,
)
from preflight_ai.platform.sop_v07_model import (
    CallCancelled,
    ExecutionError,
    ProbeResult,
    TransportError,
    create_structured_model,
    fit_input,
    model_binding,
    model_identity,
)


PROBE_JSON = '{"items":[{"status":"ok","quote":"合成"}]}'
Choice = create_model('Choice', decision=(Literal['retain', 'revoke'], ...))


class Tally(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    count: int
    labels: list[str]


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name in Settings.model_fields:
        if name == 'model_backend' or name.startswith(('hiagent_', 'v07_model_', 'sop_', 'minutes_')):
            monkeypatch.delenv(name.upper(), raising=False)


class _MockHiAgentServer:
    """Real loopback HTTP server implementing HiAgent proxy workflow endpoints."""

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
                    'method': 'POST',
                    'path': self.path,
                    'apikey': self.headers.get('Apikey'),
                    'body': body,
                }
                with outer._lock:
                    outer.requests.append(record)
                status, payload, headers = outer.handler(record)
                encoded = payload.encode('utf-8') if isinstance(payload, str) else json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.server.daemon_threads = True
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.server.server_port}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _settings(base_url: str, **overrides) -> Settings:
    values = {
        '_env_file': None,
        'model_backend': 'hiagent_workflow',
        'hiagent_base_url': base_url,
        'hiagent_api_key': 'hi-default-key',
        'hiagent_user_id': 'nanhang-preflight-ai',
        'hiagent_transport_mode': 'async',
        'hiagent_poll_interval_seconds': 0.02,
        'hiagent_no_debug': True,
    }
    return Settings(**(values | overrides))


def test_async_polling_flow_and_telemetry_over_mock_http_server():
    polls: dict[str, int] = {}
    run_counter = [0]

    def handle(req):
        if req['path'] == '/api/proxy/api/v1/run_app_workflow':
            run_counter[0] += 1
            run_id = f'run-{run_counter[0]}'
            polls[run_id] = 0
            return 200, {'runId': run_id}, {}
        if req['path'] == '/api/proxy/api/v1/query_run_app_process':
            run_id = req['body']['RunID']
            polls[run_id] += 1
            if polls[run_id] == 1:
                return 200, {'runId': run_id, 'status': 'to_start'}, {}
            if polls[run_id] == 2:
                return 200, {'runId': run_id, 'status': 'processing'}, {}
            output = PROBE_JSON if run_id == 'run-1' else '{"decision":"retain"}'
            return 200, {'runId': run_id, 'status': 'success', 'output': output, 'costToken': 321, 'costMs': 84}, {}
        return 404, {'message': 'unexpected'}, {}

    events = []
    with _MockHiAgentServer(handle) as srv:
        settings = _settings(srv.base_url)
        model = create_structured_model(settings, observer=events.append)
        try:
            assert isinstance(model, HiAgentStructuredModel)
            assert model.probe(3) == PROBE_METHOD
            result = model('sop:check', '判断。', {'n': 1}, Choice, timeout=3, output_tokens=1024, capability='sop_review')
            assert result.decision == 'retain'
        finally:
            model.close()

        run_reqs = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/run_app_workflow']
        poll_reqs = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/query_run_app_process']
        assert len(run_reqs) == 2
        assert len(poll_reqs) == 6
        assert all(r['apikey'] == 'hi-default-key' for r in srv.requests)
        assert all(r['body']['UserID'] == 'nanhang-preflight-ai' for r in srv.requests)
        assert all(r['body']['NoDebug'] is True for r in run_reqs)

        call_input = json.loads(run_reqs[1]['body']['InputData'])
        assert set(call_input) == {'system_prompt', 'user_content', 'capability', 'thinking'}
        assert all(isinstance(v, str) for v in call_input.values())
        assert call_input['capability'] == 'sop_review'
        assert call_input['thinking'] == 'disabled'
        assert call_input['user_content'] == '{"n":1}'
        assert call_input['system_prompt'].startswith('判断。')

        assert len(events) == 2
        assert events[1]['cost_token'] == 321
        assert events[1]['cost_ms'] == 84
        assert events[1]['outcome'] == 'ok'
        assert events[1]['capability'] == 'sop_review'
        assert events[1]['mode'] == 'async'
        assert events[1]['run_id'] == 'run-2'


def test_sync_mode_over_mock_http_server_and_node_token_fallback():
    def handle(req):
        assert req['path'] == '/api/proxy/api/v1/sync_run_app_workflow'
        input_data = json.loads(req['body']['InputData'])
        if '结构化能力探测' in input_data['system_prompt']:
            return 200, {'runId': 'sync-probe', 'status': 'success', 'output': PROBE_JSON, 'costToken': 12, 'costMs': 10}, {}
        return 200, {
            'runId': 'sync-2',
            'status': 'success',
            'output': '{"decision":"revoke"}',
            'costMs': 42,
            'nodes': {
                'n1': {'status': 'success', 'costToken': 40},
                'n2': {'status': 'success', 'costToken': 60},
            },
        }, {}

    class _Recorder:
        def __init__(self):
            self.items = []

        def record(self, event):
            self.items.append(event)

    recorder = _Recorder()
    with _MockHiAgentServer(handle) as srv:
        # Also verify base_url already containing /api/proxy/api/v1 is not duplicated.
        settings = _settings(srv.base_url + '/api/proxy/api/v1', hiagent_transport_mode='sync')
        model = create_structured_model(settings, observer=recorder)
        try:
            res = model('k', '判断。', {'x': 1}, Choice, timeout=3, output_tokens=512, capability='sop_final_review')
            assert res.decision == 'revoke'
        finally:
            model.close()

        assert len(srv.requests) == 2
        input_data = json.loads(srv.requests[1]['body']['InputData'])
        assert input_data['capability'] == 'sop_final_review'
        assert input_data['thinking'] == 'enabled'
        assert recorder.items[1]['cost_token'] == 100
        assert recorder.items[1]['cost_ms'] == 42
        assert recorder.items[1]['mode'] == 'sync'


def test_async_cancel_event_stops_workflow_and_raises_call_cancelled():
    first_poll_seen = Event()
    stop_called = Event()

    def handle(req):
        if req['path'] == '/api/proxy/api/v1/run_app_workflow':
            return 200, {'runId': 'run-cancel-1'}, {}
        if req['path'] == '/api/proxy/api/v1/query_run_app_process':
            first_poll_seen.set()
            return 200, {'runId': 'run-cancel-1', 'status': 'processing'}, {}
        if req['path'] == '/api/proxy/api/v1/stop_run_app_workflow':
            stop_called.set()
            return 200, {}, {}
        return 404, {}, {}

    cancel_event = Event()
    with _MockHiAgentServer(handle) as srv:
        settings = _settings(srv.base_url, hiagent_poll_interval_seconds=2.0)
        client = HiAgentWorkflowClient(settings)
        try:
            def trigger():
                if first_poll_seen.wait(2):
                    cancel_event.set()

            t = Thread(target=trigger, daemon=True)
            t.start()
            started = monotonic()
            with pytest.raises(CallCancelled):
                client.run('sys', '{}', timeout=5, output_tokens=512, capability='sop_review', cancel_event=cancel_event)
            elapsed = monotonic() - started
            t.join(timeout=1)
        finally:
            client.close()

        assert elapsed < 1.5
        assert stop_called.is_set()
        stop_reqs = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/stop_run_app_workflow']
        assert len(stop_reqs) == 1
        assert stop_reqs[0]['apikey'] == 'hi-default-key'
        assert stop_reqs[0]['body'] == {'RunId': 'run-cancel-1', 'UserID': 'nanhang-preflight-ai'}


def test_preset_cancel_event_aborts_before_submit():
    def handle(req):
        pytest.fail('should not hit server when cancel_event is already set')

    cancel_event = Event()
    cancel_event.set()
    with _MockHiAgentServer(handle) as srv:
        client = HiAgentWorkflowClient(_settings(srv.base_url))
        try:
            with pytest.raises(CallCancelled):
                client.run('sys', '{}', timeout=3, output_tokens=256, cancel_event=cancel_event)
        finally:
            client.close()
        assert srv.requests == []


def test_three_capability_key_and_thinking_routing():
    def handle(req):
        if req['path'] == '/api/proxy/api/v1/run_app_workflow':
            key = req['apikey']
            data = json.loads(req['body']['InputData'])
            tag = 'probe' if '结构化能力探测' in data['system_prompt'] else 'call'
            return 200, {'runId': f'{key}:{tag}'}, {}
        if req['path'] == '/api/proxy/api/v1/query_run_app_process':
            run_id = req['body']['RunID']
            out = PROBE_JSON if run_id.endswith(':probe') else '{"decision":"revoke"}'
            return 200, {'runId': run_id, 'status': 'success', 'output': out, 'costToken': 10, 'costMs': 6}, {}
        return 404, {}, {}

    with _MockHiAgentServer(handle) as srv:
        settings = _settings(
            srv.base_url,
            hiagent_sop_review_api_key='hi-key-review',
            hiagent_sop_final_review_api_key='hi-key-final',
            hiagent_minutes_compose_api_key='hi-key-minutes',
            hiagent_transport_mode='async',
        )
        model = create_structured_model(settings)
        try:
            r1 = model('k1', '审', {}, Choice, timeout=3, output_tokens=256, capability='sop_review')
            r2 = model('k2', '终', {}, Choice, timeout=3, output_tokens=256, capability='sop_final_review')
            r3 = model('k3', '纪', {}, Choice, timeout=3, output_tokens=256, capability='minutes_compose')
            assert (r1.decision, r2.decision, r3.decision) == ('revoke', 'revoke', 'revoke')
        finally:
            model.close()

        # Verify keys, paths, and thinking defaults per capability
        submits = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/run_app_workflow']
        # Each distinct route key probes once + runs actual call = 6 submits total
        assert len(submits) == 6
        actual_calls = [r for r in submits if '结构化能力探测' not in json.loads(r['body']['InputData'])['system_prompt']]
        assert [(r['apikey'], json.loads(r['body']['InputData'])['thinking']) for r in actual_calls] == [
            ('hi-key-review', 'disabled'),
            ('hi-key-final', 'enabled'),
            ('hi-key-minutes', 'enabled'),
        ]
        for req in submits:
            parsed = json.loads(req['body']['InputData'])
            assert set(parsed) == {'system_prompt', 'user_content', 'capability', 'thinking'}
            assert all(isinstance(v, str) for v in parsed.values())
            assert parsed['thinking'] in ('enabled', 'disabled')

        bound = model_binding(settings)
        assert bound == binding(settings)
        assert bound['backend'] == 'hiagent_workflow'
        assert 'routes' in bound and set(bound['routes']) == {'sop_review', 'sop_final_review', 'minutes_compose'}
        serialized = json.dumps(bound)
        for secret in ('hi-default-key', 'hi-key-review', 'hi-key-final', 'hi-key-minutes'):
            assert secret not in serialized


def test_hiagent_sop_final_review_route_and_identity():
    settings = _settings(
        'https://hiagent.example.test',
        model_name='deepseek-v3',
        hiagent_sop_final_review_api_key='hi-final-key',
    )
    route = settings.capability_route('sop_final_review')
    assert route.api_key == 'hi-final-key'
    assert route.thinking == 'enabled'
    assert route.transport_mode == 'async'
    assert route.timeout_seconds is None
    assert model_identity(settings) == 'hiagent:deepseek-v3'
    assert 'sop_final_review' in model_binding(settings)['routes']


@pytest.mark.parametrize(
    ('response', 'expected_code', 'is_transport', 'retryable'),
    [
        (httpx.Response(429, headers={'Retry-After': '3.5'}, json={'error_code': 'LLMRateLimitError'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(504, json={'error_code': 'LLMTimeoutError'}), 'MODEL_TIMEOUT', True, True),
        (httpx.Response(503, json={'error_code': 'LLMUnavailableError'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'LLMRateLimitError'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'LLMTimeoutError'}), 'MODEL_TIMEOUT', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'message': 'upstream LLMUnavailableError'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'nodes': {'n1': {'status': 'failed', 'message': 'LLMNetworkError'}}}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'InternalError'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'WorkflowError'}), 'MODEL_REQUEST_REJECTED', False, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'ToolError'}), 'MODEL_REQUEST_REJECTED', False, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'LLMBadRequestError'}), 'MODEL_REQUEST_REJECTED', False, False),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'LLMAuthorizationError'}), 'MODEL_REQUEST_REJECTED', False, False),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'error_code': 'LLMNotSupportedError'}), 'MODEL_STRUCTURE_UNSUPPORTED', False, False),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'code': 422, 'error_code': 'LLMOutputLimitError', 'message': 'LLMOutputLimitError: upstream response truncated at max_tokens'}), 'MODEL_OUTPUT_LIMIT', False, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'message': 'upstream LLMOutputLimitError'}), 'MODEL_OUTPUT_LIMIT', False, True),
        (httpx.Response(422, json={'code': 422, 'error_code': 'LLMOutputLimitError', 'message': 'truncated'}), 'MODEL_OUTPUT_LIMIT', False, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'timeout'}), 'MODEL_TIMEOUT', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'message': 'unknown transient error'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'stopped'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(200, json={'runId': 'r', 'status': 'interrupted'}), 'MODEL_UNAVAILABLE', True, True),
        (httpx.Response(401, json={'message': 'unauthorized'}), 'MODEL_REQUEST_REJECTED', False, False),
        (httpx.Response(422, json={'message': 'unprocessable'}), 'MODEL_STRUCTURE_UNSUPPORTED', False, False),
    ],
    ids=[
        'http-429-rate-limit', 'http-504-timeout', 'http-503-unavail',
        'wf-rate-limit', 'wf-timeout-err', 'wf-unavail-msg', 'wf-node-network', 'wf-internal',
        'wf-workflow-err', 'wf-tool-err', 'wf-bad-request', 'wf-auth', 'wf-not-supported',
        'wf-output-limit-err', 'wf-output-limit-msg', 'http-422-output-limit',
        'wf-status-timeout', 'wf-status-failed-unknown', 'wf-status-stopped', 'wf-status-interrupted',
        'http-401', 'http-422',
    ],
)
def test_error_code_mapping(response, expected_code, is_transport, retryable):
    http = httpx.Client(transport=httpx.MockTransport(lambda req: response))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            client.run('sys', '{}', timeout=3, output_tokens=256)
    finally:
        client.close()
    assert caught.value.code == expected_code
    assert isinstance(caught.value, TransportError) == is_transport
    assert caught.value.retryable is retryable


def test_polling_timeout_raises_model_timeout_and_stops_run():
    def handle(req):
        if req['path'] == '/api/proxy/api/v1/run_app_workflow':
            return 200, {'runId': 'run-slow'}, {}
        if req['path'] == '/api/proxy/api/v1/query_run_app_process':
            return 200, {'runId': 'run-slow', 'status': 'processing'}, {}
        if req['path'] == '/api/proxy/api/v1/stop_run_app_workflow':
            return 200, {}, {}
        return 404, {}, {}

    with _MockHiAgentServer(handle) as srv:
        client = HiAgentWorkflowClient(_settings(srv.base_url, hiagent_poll_interval_seconds=0.05))
        try:
            with pytest.raises(TransportError) as caught:
                client.run('sys', '{}', timeout=0.15, output_tokens=256)
        finally:
            client.close()
        assert caught.value.code == 'MODEL_TIMEOUT'
        stop_reqs = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/stop_run_app_workflow']
        assert len(stop_reqs) == 1
        assert stop_reqs[0]['body']['RunId'] == 'run-slow'


def test_polling_transient_errors_retry_same_run_id_with_backoff(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.hiagent_model.sleep', lambda s: sleeps.append(s))

    paths: list[str] = []
    poll_count = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'run-transient'})
        if req.url.path.endswith('/query_run_app_process'):
            poll_count[0] += 1
            if poll_count[0] == 1:
                return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})
            if poll_count[0] == 2:
                return httpx.Response(429, json={'error_code': 'LLMRateLimitError'})
            if poll_count[0] == 3:
                raise httpx.ConnectError('transient socket drop')
            if poll_count[0] == 4:
                return httpx.Response(200, json={'runId': 'run-transient', 'status': 'processing'})
            return httpx.Response(200, json={'runId': 'run-transient', 'status': 'success', 'output': '{"decision":"retain"}'})
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_poll_interval_seconds=0.2), http_client=http)
    try:
        completion = client.run('sys', '{}', timeout=10, output_tokens=256)
    finally:
        client.close()

    assert completion.status == 'success'
    assert completion.run_id == 'run-transient'
    assert sum(1 for p in paths if p.endswith('/run_app_workflow')) == 1
    assert sum(1 for p in paths if p.endswith('/query_run_app_process')) == 5
    assert sum(1 for p in paths if p.endswith('/stop_run_app_workflow')) == 0
    # Initial pre-poll wait (0.15) + 3 transient backoffs (0.5, 1.0, 2.0) + 1 normal poll backoff (0.225)
    assert sleeps == pytest.approx([0.15, 0.5, 1.0, 2.0, 0.225], abs=1e-6)


def test_normal_polling_interval_uses_exponential_backoff_capped_at_configured_max(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('preflight_ai.platform.hiagent_model.sleep', lambda s: sleeps.append(s))

    poll_count = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'run-backoff'})
        if req.url.path.endswith('/query_run_app_process'):
            poll_count[0] += 1
            if poll_count[0] <= 7:
                return httpx.Response(200, json={'runId': 'run-backoff', 'status': 'processing'})
            return httpx.Response(200, json={'runId': 'run-backoff', 'status': 'success', 'output': '{"decision":"retain"}'})
        return httpx.Response(404, json={})

    # Default initial=0.15s, max=0.5s (eliminates t=0ms poll and 3.0s idle tail)
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_poll_interval_seconds=0.5), http_client=http)
    try:
        completion = client.run('sys', '{}', timeout=30, output_tokens=256)
    finally:
        client.close()

    assert completion.status == 'success'
    expected_default = [0.15, 0.225, 0.3375, 0.5, 0.5, 0.5, 0.5, 0.5]
    assert sleeps == pytest.approx(expected_default, abs=1e-6)

    # Custom initial/max interval overrides work as configured
    sleeps.clear()
    poll_count[0] = 0
    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    client2 = HiAgentWorkflowClient(
        _settings(
            'https://hiagent.example.test',
            hiagent_poll_initial_interval_seconds=0.5,
            hiagent_poll_max_interval_seconds=3.0,
        ),
        http_client=http2,
    )
    try:
        completion2 = client2.run('sys', '{}', timeout=30, output_tokens=256)
    finally:
        client2.close()

    assert completion2.status == 'success'
    expected_custom = [0.5, 0.75, 1.125, 1.6875, 2.53125, 3.0, 3.0, 3.0]
    assert sleeps == pytest.approx(expected_custom, abs=1e-6)


@pytest.mark.parametrize(('status_code', 'error_code'), [(503, 'LLMUnavailableError'), (429, 'LLMRateLimitError')])
def test_polling_5xx_and_429_exhaustion_stops_run(status_code, error_code):
    stop_reqs: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': f'run-{status_code}'})
        if req.url.path.endswith('/query_run_app_process'):
            return httpx.Response(status_code, json={'error_code': error_code})
        if req.url.path.endswith('/stop_run_app_workflow'):
            stop_reqs.append(json.loads(req.content.decode('utf-8')))
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_poll_interval_seconds=0.05), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            client.run('sys', '{}', timeout=0.15, output_tokens=256)
    finally:
        client.close()

    assert caught.value.code == 'MODEL_UNAVAILABLE'
    assert caught.value.status == status_code
    assert len(stop_reqs) == 1
    assert stop_reqs[0]['RunId'] == f'run-{status_code}'


def test_budget_expiry_and_stop_failure_swallowed(caplog):
    caplog.set_level(logging.WARNING)
    stop_calls = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'run-budget-expire'})
        if req.url.path.endswith('/query_run_app_process'):
            # Delay long enough for budget to expire before _handle_terminal checks budget.remaining()
            from time import sleep as real_sleep
            real_sleep(0.18)
            return httpx.Response(200, json={'runId': 'run-budget-expire', 'status': 'success', 'output': '{"decision":"retain"}'})
        if req.url.path.endswith('/stop_run_app_workflow'):
            stop_calls[0] += 1
            raise httpx.ConnectError('stop endpoint down')
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(
        _settings('https://hiagent.example.test', hiagent_api_key='hi-top-secret-stop'),
        http_client=http,
    )
    try:
        with pytest.raises(TransportError) as caught:
            client.run('sys', '{}', timeout=0.1, output_tokens=256)
    finally:
        client.close()

    assert caught.value.code == 'MODEL_TIMEOUT'
    assert stop_calls[0] == 1
    assert 'hi-top-secret-stop' not in caplog.text


@pytest.mark.parametrize(
    ('raw_output', 'schema', 'expected'),
    [
        ('{"decision":"retain"}', Choice, Choice(decision='retain')),
        ('<think>先思考一下\n多行推理</think>\n{"decision":"retain"}', Choice, Choice(decision='retain')),
        ('<think>推理</think>```json\n{"decision":"revoke"}\n```', Choice, Choice(decision='revoke')),
        ('```json\n{"count":2,"labels":["第一行\\n第二行"]}\n```', Tally, Tally(count=2, labels=['第一行\n第二行'])),
        ('```\n{"decision":"revoke"}\n```', Choice, Choice(decision='revoke')),
        ({'decision': 'retain'}, Choice, Choice(decision='retain')),
        ({'raw_output': '<think>推理</think>{"decision":"retain"}'}, Choice, Choice(decision='retain')),
        ('{"raw_output":"{\\"decision\\":\\"revoke\\"}"}', Choice, Choice(decision='revoke')),
        ('{"output":"{\\"raw_output\\":\\"<think>x</think>{\\\\\\"decision\\\\\\":\\\\\\"retain\\\\\\"}\\"}"}', Choice, Choice(decision='retain')),
        ('{"output":"{\\"decision\\":\\"retain\\"}"}', Choice, Choice(decision='retain')),
        ({'output': '```json\n{"decision":"revoke"}\n```'}, Choice, Choice(decision='revoke')),
        ({'text': '{"count":1,"labels":["a"]}'}, Tally, Tally(count=1, labels=['a'])),
        (json.dumps('{"decision":"retain"}'), Choice, Choice(decision='retain')),
    ],
    ids=[
        'raw-json', 'qwen3-think', 'qwen3-think-fenced', 'fenced-json', 'fenced-plain', 'dict',
        'wrapped-raw-output-think', 'wrapped-raw-output-str', 'nested-output-raw-output',
        'wrapped-json-str', 'wrapped-fenced', 'wrapped-text', 'double-encoded',
    ],
)
def test_json_output_parsing_variants(raw_output, schema, expected):
    outputs = [PROBE_JSON, raw_output]

    def respond(request):
        out = outputs.pop(0) if len(outputs) > 1 else outputs[0]
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': out, 'costToken': 10, 'costMs': 5})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        assert model('k', '判断', {}, schema, timeout=3, output_tokens=256) == expected
    finally:
        model.close()


@pytest.mark.parametrize(
    'bad_output',
    ['', '{"decision":"retain"', '["retain"]', '{"decision":"unknown"}', '结果：{"decision":"retain"}', {'output': 'not-json'}],
    ids=['empty', 'truncated', 'array', 'bad-enum', 'prose-around', 'wrapped-bad'],
)
def test_invalid_output_raises_retryable_model_invalid_output(bad_output):
    outputs = [PROBE_JSON, bad_output]

    def respond(request):
        out = outputs.pop(0) if len(outputs) > 1 else outputs[0]
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': out})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        with pytest.raises(ExecutionError) as caught:
            model('k', '判断', {}, Choice, timeout=3, output_tokens=256)
    finally:
        model.close()
    assert (caught.value.code, caught.value.retryable) == ('MODEL_INVALID_OUTPUT', True)


def test_fits_and_invalid_config_and_log_secret_hygiene(caplog):
    caplog.set_level(logging.DEBUG)
    settings = _settings('https://hiagent.example.test', hiagent_transport_mode='sync', hiagent_api_key='hi-super-secret')

    def respond(request):
        return httpx.Response(200, json={'runId': 'r-hygiene', 'status': 'success', 'output': PROBE_JSON, 'costToken': 9, 'costMs': 4})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(settings, http_client=http)
    try:
        overhead = fit_input('', {}, ProbeResult)
        assert model.fits('x' * (settings.v07_model_context_tokens - overhead), {}, ProbeResult)
        assert not model.fits('x' * (settings.v07_model_context_tokens - overhead + 1), {}, ProbeResult)
        res = model('work-secret-key', '隐私提示词', {'note': '隐私载荷'}, ProbeResult, timeout=3, output_tokens=256)
        assert res.items[0].status == 'ok'
    finally:
        model.close()

    logged = caplog.text + ''.join(repr(vars(r)) for r in caplog.records)
    for secret in ('hi-super-secret', 'work-secret-key', '隐私提示词', '隐私载荷'):
        assert secret not in logged

    # Invalid configuration fails before any HTTP call
    calls = []
    bad_http = httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(500)))
    bad_model = HiAgentStructuredModel(_settings('', hiagent_api_key=''), http_client=bad_http)
    try:
        with pytest.raises(ExecutionError) as caught:
            bad_model.probe(3)
        assert (caught.value.code, caught.value.retryable) == ('MODEL_NOT_CONFIGURED', False)
    finally:
        bad_model.close()
    assert calls == []


def test_hiagent_env_vars_and_factory_guards(monkeypatch):
    env_values = {
        'MODEL_BACKEND': 'hiagent_workflow',
        'HIAGENT_BASE_URL': 'https://hiagent.example.test',
        'HIAGENT_API_KEY': 'hi-env-default',
        'HIAGENT_USER_ID': 'env-user',
        'HIAGENT_TRANSPORT_MODE': 'sync',
        'HIAGENT_POLL_INTERVAL_SECONDS': '0.25',
        'HIAGENT_NO_DEBUG': 'false',
        'HIAGENT_SOP_REVIEW_API_KEY': 'hi-env-review',
        'HIAGENT_SOP_FINAL_REVIEW_API_KEY': 'hi-env-final',
        'HIAGENT_MINUTES_COMPOSE_API_KEY': 'hi-env-minutes',
    }
    for k, v in env_values.items():
        monkeypatch.setenv(k, v)

    settings = Settings(_env_file=None)
    assert settings.model_backend == 'hiagent_workflow'
    assert settings.hiagent_user_id == 'env-user'
    assert settings.hiagent_transport_mode == 'sync'
    assert settings.hiagent_poll_interval_seconds == 0.25
    assert settings.hiagent_no_debug is False
    assert settings.capability_route('sop_review').api_key == 'hi-env-review'
    assert settings.capability_route('sop_review').transport_mode == 'sync'
    final_route = settings.capability_route('sop_final_review')
    assert (final_route.api_key, final_route.transport_mode, final_route.timeout_seconds, final_route.thinking) == (
        'hi-env-final', 'sync', None, 'enabled',
    )
    minutes_route = settings.capability_route('minutes_compose')
    assert (minutes_route.api_key, minutes_route.thinking) == ('hi-env-minutes', 'enabled')

    with pytest.raises(ValueError, match='http_client'):
        create_structured_model(settings, http_client_factory=lambda: None)


@pytest.mark.parametrize(
    'raw_output',
    [
        '好的，以下是 JSON 结果：\n```json\n{"decision":"retain"}\n```',
        '```json\n{"decision":"retain"}\n```\n以上。',
    ],
    ids=['short-lead-in-fence', 'short-tail-fence'],
)
def test_relaxed_fence_allows_short_lead_in_around_fenced_json(raw_output):
    outputs = [PROBE_JSON, raw_output]

    def respond(request):
        out = outputs.pop(0) if len(outputs) > 1 else outputs[0]
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': out})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        assert model('k', '判断', {}, Choice, timeout=3, output_tokens=256) == Choice(decision='retain')
    finally:
        model.close()


@pytest.mark.parametrize('terminal_status', ['failed', 'timeout', 'stopped', 'interrupted'])
def test_remote_terminal_failure_skips_redundant_stop_run(terminal_status):
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': f'run-{terminal_status}'})
        if req.url.path.endswith('/query_run_app_process'):
            return httpx.Response(200, json={'runId': f'run-{terminal_status}', 'status': terminal_status})
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test'), http_client=http)
    try:
        with pytest.raises(ExecutionError):
            client.run('sys', '{}', timeout=3, output_tokens=256, capability='sop_review')
    finally:
        client.close()

    assert sum(1 for p in paths if p.endswith('/stop_run_app_workflow')) == 0


def test_prefer_sync_capability_direct_and_auto_downgrade_remembered():
    # 1. Supported gateway: risk_interpretation uses /sync_run_app_workflow even when transport_mode=async.
    paths: list[str] = []
    events: list[dict] = []

    def sync_ok_handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(200, json={'runId': 'sync-fast', 'status': 'success', 'output': '{"decision":"retain"}'})
        return httpx.Response(404, json={})

    http = httpx.Client(transport=httpx.MockTransport(sync_ok_handler))
    client = HiAgentWorkflowClient(
        _settings('https://hiagent.example.test', hiagent_transport_mode='async'),
        http_client=http,
        observer=events.append,
    )
    try:
        comp = client.run('sys', '{}', timeout=3, output_tokens=256, capability='risk_interpretation')
        assert comp.status == 'success'
        assert paths == ['/api/proxy/api/v1/sync_run_app_workflow']
        assert events[-1]['mode'] == 'sync'
    finally:
        client.close()

    # 2. Unsupported gateway (404/405/501): degrades to async within same call and remembers downgrade.
    paths2: list[str] = []
    events2: list[dict] = []

    def sync_404_handler(req: httpx.Request) -> httpx.Response:
        paths2.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(404, json={'message': 'not found'})
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'async-fb'})
        if req.url.path.endswith('/query_run_app_process'):
            return httpx.Response(200, json={'runId': 'async-fb', 'status': 'success', 'output': '{"decision":"revoke"}'})
        return httpx.Response(404, json={})

    http2 = httpx.Client(transport=httpx.MockTransport(sync_404_handler))
    client2 = HiAgentWorkflowClient(
        _settings('https://hiagent.example.test', hiagent_transport_mode='async'),
        http_client=http2,
        observer=events2.append,
    )
    try:
        comp1 = client2.run('sys', '{}', timeout=3, output_tokens=256, capability='minutes_route')
        comp2 = client2.run('sys', '{}', timeout=3, output_tokens=256, capability='minutes_route')
        assert comp1.status == 'success' and comp2.status == 'success'
        # Only tried /sync_run_app_workflow ONCE; second call went straight to /run_app_workflow
        assert sum(1 for p in paths2 if p.endswith('/sync_run_app_workflow')) == 1
        assert sum(1 for p in paths2 if p.endswith('/run_app_workflow')) == 2
        assert all(ev['mode'] == 'async' for ev in events2)
    finally:
        client2.close()


def test_close_concurrent_with_inflight_request_does_not_crash():
    entered = Event()
    release = Event()

    def handler(req: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(2)
        return httpx.Response(200, json={'runId': 'r-inflight', 'status': 'success', 'output': '{"decision":"retain"}'})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    outcome: dict = {}

    def worker():
        try:
            outcome['result'] = client.run('sys', '{}', timeout=3, output_tokens=256)
        except Exception as exc:
            outcome['error'] = exc

    t = Thread(target=worker)
    t.start()
    assert entered.wait(2)
    client.close()
    assert not http.is_closed  # Still held by in-flight request
    release.set()
    t.join(timeout=3)
    assert 'error' not in outcome
    assert outcome['result'].status == 'success'
    assert http.is_closed
    # Subsequent call after close fails cleanly with TransportError
    with pytest.raises(TransportError) as caught:
        client.run('sys', '{}', timeout=1, output_tokens=256)
    assert caught.value.code == 'MODEL_UNAVAILABLE'
    client.close()  # Idempotent


def test_probe_cancel_event_and_singleflight_without_global_lock_herd():
    probe_started = Event()
    release_probe = Event()
    probe_calls = [0]
    probe_lock = Lock()

    def handler(req: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(req.content.decode('utf-8'))['InputData'])
        if '结构化能力探测' in data['system_prompt']:
            with probe_lock:
                probe_calls[0] += 1
            probe_started.set()
            release_probe.wait(2)
            return httpx.Response(200, json={'runId': 'p', 'status': 'success', 'output': PROBE_JSON})
        return httpx.Response(200, json={'runId': 'c', 'status': 'success', 'output': '{"decision":"retain"}'})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    results: list = []

    def follower(ev=None):
        try:
            results.append(model.probe(3, capability='sop_review', cancel_event=ev))
        except Exception as exc:
            results.append(exc)

    try:
        t1 = Thread(target=follower)
        t2 = Thread(target=follower)
        cancel_ev = Event()
        t3 = Thread(target=follower, args=(cancel_ev,))
        t1.start()
        assert probe_started.wait(2)
        t2.start()
        t3.start()
        # Cancel t3 while waiting on t1's in-flight probe
        cancel_ev.set()
        t3.join(timeout=1.5)
        assert not t3.is_alive()
        release_probe.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
    finally:
        model.close()

    assert probe_calls[0] == 1  # Singleflight: only 1 probe sent for concurrent threads
    assert results.count(PROBE_METHOD) == 2
    assert any(isinstance(r, CallCancelled) for r in results)


def test_hiagent_native_async_ainvoke_cancel_and_sync_fallback():
    import asyncio

    paths: list[str] = []
    stop_called = []

    async def run_scenario():
        async def handler(req: httpx.Request) -> httpx.Response:
            paths.append(req.url.path)
            if req.url.path.endswith('/sync_run_app_workflow'):
                return httpx.Response(405, json={'message': 'method not allowed'})
            if req.url.path.endswith('/run_app_workflow'):
                return httpx.Response(200, json={'runId': 'async-run-1'})
            if req.url.path.endswith('/query_run_app_process'):
                body = json.loads(req.content.decode('utf-8'))
                if body['RunID'] == 'async-run-1':
                    # Probe or call depending on count
                    if sum(1 for p in paths if p.endswith('/run_app_workflow')) == 1:
                        return httpx.Response(200, json={'runId': 'async-run-1', 'status': 'success', 'output': PROBE_JSON})
                    return httpx.Response(200, json={'runId': 'async-run-1', 'status': 'success', 'output': '{"decision":"retain"}'})
            if req.url.path.endswith('/stop_run_app_workflow'):
                stop_called.append(req.url.path)
                return httpx.Response(200, json={})
            return httpx.Response(404, json={})

        async_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        settings = _settings('https://hiagent.example.test', hiagent_transport_mode='async')
        model = create_structured_model(settings, async_http_client=async_http)
        try:
            res = await model.ainvoke(
                'k-async', '判断。', {'n': 1}, Choice,
                timeout=3, output_tokens=512, capability='risk_interpretation',
            )
            assert res.decision == 'retain'
            res2 = await model.ainvoke(
                'k-async-2', '判断。', {'n': 2}, Choice,
                timeout=3, output_tokens=512, capability='risk_interpretation',
            )
            assert res2.decision == 'retain'
        finally:
            await model.aclose()
        assert async_http.is_closed
        # Sync attempted once then remembered as unsupported
        assert sum(1 for p in paths if p.endswith('/sync_run_app_workflow')) == 1

        # Verify CancelledError stops active async run
        poll_started = asyncio.Event()

        async def slow_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith('/run_app_workflow'):
                return httpx.Response(200, json={'runId': 'run-cancel-async'})
            if req.url.path.endswith('/query_run_app_process'):
                poll_started.set()
                return httpx.Response(200, json={'runId': 'run-cancel-async', 'status': 'processing'})
            if req.url.path.endswith('/stop_run_app_workflow'):
                stop_called.append('stopped-async')
                return httpx.Response(200, json={})
            return httpx.Response(404, json={})

        slow_http = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
        client = HiAgentWorkflowClient(
            _settings('https://hiagent.example.test', hiagent_poll_initial_interval_seconds=0.01, hiagent_poll_max_interval_seconds=0.5),
            async_http_client=slow_http,
        )
        try:
            task = asyncio.create_task(
                client.arun('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
            )
            await asyncio.wait_for(poll_started.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await client.aclose()
        assert 'stopped-async' in stop_called

    asyncio.run(run_scenario())
