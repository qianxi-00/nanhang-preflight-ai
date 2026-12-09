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
        'hiagent_prefer_sync_capabilities': ('risk_interpretation', 'minutes_route'),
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

        assert len(srv.requests) == 1
        input_data = json.loads(srv.requests[0]['body']['InputData'])
        assert input_data['capability'] == 'sop_final_review'
        assert input_data['thinking'] == 'disabled'
        assert recorder.items[0]['cost_token'] == 100
        assert recorder.items[0]['cost_ms'] == 42
        assert recorder.items[0]['mode'] == 'sync'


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

        # Verify keys, paths, and thinking defaults per capability (no lazy probe on __call__)
        submits = [r for r in srv.requests if r['path'] == '/api/proxy/api/v1/run_app_workflow']
        assert len(submits) == 3
        assert [(r['apikey'], json.loads(r['body']['InputData'])['thinking']) for r in submits] == [
            ('hi-key-review', 'disabled'),
            ('hi-key-final', 'disabled'),
            ('hi-key-minutes', 'disabled'),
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
    assert route.thinking == 'disabled'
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
        # P2: free-text message substring must NOT trigger error_code classification; status='failed' defaults to MODEL_UNAVAILABLE.
        (httpx.Response(200, json={'runId': 'r', 'status': 'failed', 'message': 'upstream LLMOutputLimitError'}), 'MODEL_UNAVAILABLE', True, True),
        # P2: HTTP 422 (4xx outside 408/425/429) must ALWAYS be non-retryable.
        (httpx.Response(422, json={'code': 422, 'error_code': 'LLMOutputLimitError', 'message': 'truncated'}), 'MODEL_OUTPUT_LIMIT', False, False),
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
    # Initial pre-poll wait (0.2 capped by base poll 0.2) + 3 full-jittered transient backoffs (<=0.5, <=1.0, <=2.0) + 1 normal poll backoff (0.3)
    assert len(sleeps) == 5
    assert sleeps[0] == pytest.approx(0.2, abs=1e-6)
    assert 0.0 <= sleeps[1] <= 0.5
    assert 0.0 <= sleeps[2] <= 1.0
    assert 0.0 <= sleeps[3] <= 2.0
    assert sleeps[4] == pytest.approx(0.3, abs=1e-6)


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

    # Default initial=0.4s, max=1.5s (eliminates t=0ms poll and cuts idle polling QPS)
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = HiAgentWorkflowClient(_settings('https://hiagent.example.test', hiagent_poll_interval_seconds=0.5), http_client=http)
    try:
        completion = client.run('sys', '{}', timeout=30, output_tokens=256)
    finally:
        client.close()

    assert completion.status == 'success'
    expected_default = [0.4, 0.6, 0.9, 1.35, 1.5, 1.5, 1.5, 1.5]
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
        ('结果：{"decision":"retain"}', Choice, Choice(decision='retain')),
    ],
    ids=[
        'raw-json', 'qwen3-think', 'qwen3-think-fenced', 'fenced-json', 'fenced-plain', 'dict',
        'wrapped-raw-output-think', 'wrapped-raw-output-str', 'nested-output-raw-output',
        'wrapped-json-str', 'wrapped-fenced', 'wrapped-text', 'double-encoded', 'prose-prefix',
    ],
)
def test_json_output_parsing_variants(raw_output, schema, expected):
    def respond(request):
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': raw_output, 'costToken': 10, 'costMs': 5})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        assert model('k', '判断', {}, schema, timeout=3, output_tokens=256) == expected
    finally:
        model.close()


@pytest.mark.parametrize(
    'bad_output',
    [
        '',
        '{"decision": invalid}',
        '["retain"]',
        '[{"decision":"retain"}]',
        '{"decision":"unknown"}',
        '结果：无法输出合法结构',
        '{"decision":"retain"} 或 {"decision":"revoke"}',
        '{}',
        '{"unrelated":"value"}',
        {'output': 'not-json'},
    ],
    ids=[
        'empty',
        'malformed-balanced',
        'array',
        'array-of-objects',
        'bad-enum',
        'prose-no-json',
        'ambiguous-multi-object',
        'empty-object',
        'unrelated-object',
        'wrapped-bad',
    ],
)
def test_invalid_output_raises_retryable_model_invalid_output(bad_output):
    def respond(request):
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': bad_output})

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
        'hi-env-final', 'sync', None, 'disabled',
    )
    minutes_route = settings.capability_route('minutes_compose')
    assert (minutes_route.api_key, minutes_route.thinking) == ('hi-env-minutes', 'disabled')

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
    def respond(request):
        return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': raw_output})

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


def test_balanced_brace_extraction_and_trailing_comma_recovery():
    long_lead = '根据本次航前协作会议完整转写及逐条规则定义进行逐项核对分析，下面输出最终结构化审查结果，' * 2
    long_tail = '以上为全部审查结论，请业务系统按字段直接消费并完成后续入库和界面展示。' * 2
    assert len(long_lead) > 80 and len(long_tail) > 40

    cases = [
        # Long prose >80 chars before & >40 chars after unfenced JSON with escaped quotes, backslashes, inner braces & commas
        (
            f'{long_lead}\n{{"count": 2, "labels": ["她说\\"保留,}}\\"且路径C:\\\\", "第二项, ]",],}}\n{long_tail}',
            Tally,
            Tally(count=2, labels=['她说"保留,}"且路径C:\\', '第二项, ]']),
        ),
        # Long prose around fenced JSON with trailing comma
        (
            f'{long_lead}\n```json\n{{"count": 3, "labels": ["x",],}}\n```\n{long_tail}',
            Tally,
            Tally(count=3, labels=['x']),
        ),
        # Stray non-JSON {placeholder} in prose before the real JSON object
        (
            '说明：占位符 {示例} 仅作提示，正式结果如下：{"decision":"revoke",}',
            Choice,
            Choice(decision='revoke'),
        ),
        # Unclosed stray '{' in prose before valid JSON object
        (
            '提示 { 见下：\n{"decision":"retain"}',
            Choice,
            Choice(decision='retain'),
        ),
        # Double-encoded JSON string with trailing comma
        (
            json.dumps('{"count": 5, "labels": ["ok",],}'),
            Tally,
            Tally(count=5, labels=['ok']),
        ),
    ]

    for raw_output, schema, expected in cases:
        def respond(_request, _out=raw_output):
            return httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': _out})

        http = httpx.Client(transport=httpx.MockTransport(respond))
        model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
        try:
            assert model('k', '判断', {}, schema, timeout=3, output_tokens=256) == expected
        finally:
            model.close()


def test_schema_guided_coercion_recovers_benign_format_drift_and_rejects_invalid():
    from preflight_ai.modules.meeting_minutes._v07_content import DraftOutput, RouteOutput
    from preflight_ai.modules.qa.turns import _Answer
    from preflight_ai.modules.sop_review.v07_review import _StrictFindings
    from preflight_ai.platform.hiagent_model import _validate_output

    # 1. SOP _StrictFindings: extra keys (rule_id/point_name/reasoning), string seq, null counterevidence,
    #    padded Literal, empty/null optional strings — including wrapped in raw_output with trailing comma.
    sop_wrapped = {
        'raw_output': json.dumps(
            {
                'reasoning': '模型附带解释',
                'points': [
                    {
                        'point_code': 'P01',
                        'rule_id': 'R1',
                        'point_name': '证照检查',
                        'status': ' covered ',
                        'explanation': '已确认带齐证照',
                        'evidence': [
                            {
                                'phase': ' main\n',
                                'seq': '12',
                                'quote': '',
                                'segment_id': 'null',
                                'speaker': '乘务长',
                            }
                        ],
                        'counterevidence': None,
                    }
                ],
            },
            ensure_ascii=False,
        )
    }
    sop_parsed = _validate_output(sop_wrapped, _StrictFindings, capability='sop_final_review')
    assert len(sop_parsed.points) == 1
    pt = sop_parsed.points[0]
    assert (pt.point_code, pt.status, pt.counterevidence) == ('P01', 'covered', [])
    assert (pt.evidence[0].phase, pt.evidence[0].seq, pt.evidence[0].quote, pt.evidence[0].segment_id) == (
        'main',
        12,
        None,
        None,
    )

    # 2. Minutes RouteOutput: string ints in list[int], null list -> [], rule_id="null" -> None,
    #    notes: str | None = '' preserves empty string "".
    route_raw = {
        'routes': [
            {
                'rule_id': 'null',
                'main_seqs': ['1', ' 2 '],
                'supplement_seqs': None,
                'notes': '',
                'extra_topic': 'ignored',
            }
        ]
    }
    route_parsed = _validate_output(route_raw, RouteOutput, capability='minutes_route')
    assert route_parsed.routes[0].rule_id is None
    assert route_parsed.routes[0].main_seqs == [1, 2]
    assert route_parsed.routes[0].supplement_seqs == []
    assert route_parsed.routes[0].notes == ''

    # 3. Minutes DraftOutput: nullable list fields (turns: None, source_mode: "null") MUST stay None (not []).
    draft_raw = {
        'blocks': [
            {
                'phase': ' main ',
                'kind': 'paragraph ',
                'text': '会上明确分工。',
                'evidence': [{'phase': 'main', 'seq': '3', 'quote': '会上明确分工。'}],
                'turns': None,
                'source_mode': 'null',
                'extra': True,
            }
        ]
    }
    draft_parsed = _validate_output(draft_raw, DraftOutput, capability='minutes_compose')
    assert draft_parsed.blocks[0].turns is None
    assert draft_parsed.blocks[0].source_mode is None
    assert draft_parsed.blocks[0].evidence[0].seq == 3
    assert draft_parsed.blocks[0].evidence[0].quote == '会上明确分工。'
    # Missing required SourceRef.quote must be rejected strictly.
    draft_missing_quote = {
        'blocks': [
            {
                'phase': 'main',
                'kind': 'paragraph',
                'text': '会上明确分工。',
                'evidence': [{'phase': 'main', 'seq': '3'}],
            }
        ]
    }
    with pytest.raises(ExecutionError) as quote_err:
        _validate_output(draft_missing_quote, DraftOutput, capability='minutes_compose')
    assert quote_err.value.code == 'MODEL_INVALID_OUTPUT'

    # 4. QA _Answer: non-nullable list fields uncovered=null, citations=null -> [], search_query="" -> None.
    qa_raw = {
        'paragraphs': [{'text': '按规定携带证件。', 'citations': None}],
        'uncovered': None,
        'search_query': '   ',
        'extra_note': 'x',
    }
    qa_parsed = _validate_output(qa_raw, _Answer, capability='qa')
    assert qa_parsed.paragraphs[0].citations == []
    assert qa_parsed.uncovered == []
    assert qa_parsed.search_query is None

    # 5. Strict rejections preserved:
    #    - bool MUST NOT be coerced to int
    with pytest.raises(ExecutionError) as bool_err:
        _validate_output({'count': True, 'labels': ['a']}, Tally)
    assert bool_err.value.code == 'MODEL_INVALID_OUTPUT'

    #    - float string MUST NOT be coerced to int
    with pytest.raises(ExecutionError):
        _validate_output({'count': '12.5', 'labels': ['a']}, Tally)

    #    - missing required field MUST NOT be fabricated
    with pytest.raises(ExecutionError):
        _validate_output({'labels': ['a']}, Tally)
    with pytest.raises(ExecutionError):
        _validate_output({}, ProbeResult)

    #    - completely unrelated JSON object MUST NOT be stripped to {} for all-default RouteOutput
    with pytest.raises(ExecutionError):
        _validate_output({'unrelated_key': 'unrelated_val'}, RouteOutput)

    #    - required non-empty string (explanation: min_length=1) MUST NOT be turned into None or accepted
    with pytest.raises(ExecutionError):
        _validate_output(
            {'points': [{'point_code': 'P01', 'status': 'uncovered', 'explanation': ''}]},
            _StrictFindings,
        )


def test_invalid_output_logs_sanitized_diagnostics_without_leaking_content_or_secrets(caplog):
    caplog.set_level(logging.WARNING, logger='preflight.hiagent')
    secret_key = 'hi-secret-diag-999'
    sensitive_text = '机密会议转写原文CZ9999不可入日志'

    # Case 1: json_parse failure (truncated output containing sensitive text)
    bad_json = f'{{"decision": "{sensitive_text}"'

    def respond(_request):
        return httpx.Response(200, json={'runId': 'r-diag-1', 'status': 'success', 'output': bad_json})

    http = httpx.Client(transport=httpx.MockTransport(respond))
    model = HiAgentStructuredModel(
        _settings('https://hiagent.example.test', hiagent_transport_mode='sync', hiagent_api_key=secret_key),
        http_client=http,
    )
    try:
        with pytest.raises(ExecutionError) as err1:
            model('k1', '判断', {}, Choice, timeout=3, output_tokens=256, capability='sop_final_review')
        # P3: unbalanced/truncated JSON classifies as MODEL_OUTPUT_LIMIT while keeping sanitized diagnostics.
        assert err1.value.code == 'MODEL_OUTPUT_LIMIT'
    finally:
        model.close()

    assert 'hiagent_invalid_output' in caplog.text
    assert 'capability=sop_final_review' in caplog.text
    assert 'schema=Choice' in caplog.text
    assert 'stage=json_parse' in caplog.text
    assert 'raw_len=' in caplog.text

    # Case 2: schema_validate failure with sensitive value AND sensitive non-ASCII extra key
    caplog.clear()
    bad_schema = json.dumps({'decision': sensitive_text, sensitive_text: 'bad'}, ensure_ascii=False)

    def respond2(_request):
        return httpx.Response(200, json={'runId': 'r-diag-2', 'status': 'success', 'output': bad_schema})

    http2 = httpx.Client(transport=httpx.MockTransport(respond2))
    model2 = HiAgentStructuredModel(
        _settings('https://hiagent.example.test', hiagent_transport_mode='sync', hiagent_api_key=secret_key),
        http_client=http2,
    )
    try:
        with pytest.raises(ExecutionError) as err2:
            model2('k2', '判断', {}, Choice, timeout=3, output_tokens=256, capability='sop_review')
        assert err2.value.code == 'MODEL_INVALID_OUTPUT'
    finally:
        model2.close()

    assert 'hiagent_invalid_output' in caplog.text
    assert 'capability=sop_review' in caplog.text
    assert 'schema=Choice' in caplog.text
    assert 'stage=schema_validate' in caplog.text
    assert 'decision:literal_error' in caplog.text
    logged = caplog.text + ''.join(repr(vars(r)) for r in caplog.records)
    assert sensitive_text not in logged
    assert secret_key not in logged


def test_output_format_json_dict_and_str_across_sync_and_async_paths():
    import asyncio

    # Verify both direct dict output and JSON str output (and wrapped dict) work on sync and async paths
    def sync_handler(req: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(req.content.decode('utf-8'))['InputData'])
        if '结构化能力探测' in data['system_prompt']:
            return httpx.Response(200, json={'runId': 'p', 'status': 'success', 'output': {'items': [{'status': 'ok'}]}})
        return httpx.Response(
            200,
            json={'runId': 'c', 'status': 'success', 'output': {'raw_output': {'count': '7', 'labels': ['a'], 'extra': 1}}},
        )

    http = httpx.Client(transport=httpx.MockTransport(sync_handler))
    model = HiAgentStructuredModel(_settings('https://hiagent.example.test', hiagent_transport_mode='sync'), http_client=http)
    try:
        res = model('k-sync', '判断', {}, Tally, timeout=3, output_tokens=256, capability='sop_review')
        assert res == Tally(count=7, labels=['a'])
    finally:
        model.close()

    async def run_async():
        async def async_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith('/run_app_workflow'):
                data = json.loads(json.loads(req.content.decode('utf-8'))['InputData'])
                rid = 'probe-run' if '结构化能力探测' in data['system_prompt'] else 'call-run'
                return httpx.Response(200, json={'runId': rid})
            if req.url.path.endswith('/query_run_app_process'):
                rid = json.loads(req.content.decode('utf-8'))['RunID']
                if rid == 'probe-run':
                    return httpx.Response(200, json={'runId': rid, 'status': 'success', 'output': {'items': [{'status': 'ok'}]}})
                return httpx.Response(
                    200,
                    json={'runId': rid, 'status': 'success', 'output': '{"output": "{\\"count\\": \\"9\\", \\"labels\\": [\\"b\\",], \\"extra\\": 1}"}'},
                )
            return httpx.Response(404, json={})

        async_http = httpx.AsyncClient(transport=httpx.MockTransport(async_handler))
        amodel = HiAgentStructuredModel(
            _settings('https://hiagent.example.test', hiagent_transport_mode='async', hiagent_poll_initial_interval_seconds=0.01),
            async_http_client=async_http,
        )
        try:
            ares = await amodel.ainvoke('k-async', '判断', {}, Tally, timeout=3, output_tokens=256, capability='sop_final_review')
            assert ares == Tally(count=9, labels=['b'])
        finally:
            await amodel.aclose()

    asyncio.run(run_async())


def test_hiagent_dsl_yaml_uses_json_output_format_and_documents_minutes_route():
    from pathlib import Path
    import yaml

    dsl_path = Path(__file__).resolve().parents[1] / 'docs' / '生产HiAgentDSL' / '南航航前协作.yaml'
    raw_text = dsl_path.read_text(encoding='utf-8')
    assert '生产' not in raw_text
    assert '内网' not in raw_text
    doc = yaml.safe_load(raw_text)
    assert 'minutes_route' in doc['Desc']
    nodes = {node['Type']: node for node in doc['Nodes']}
    cap_in = next(item for item in nodes['Start']['Configs']['Start']['InputSchema'] if item['Name'] == 'capability')
    cap_out = next(item for item in nodes['Start']['Configs']['Start']['OutputSchema'] if item['Name'] == 'capability')
    assert 'minutes_route' in cap_in['Desc']
    assert 'minutes_route' in cap_out['Desc']
    llm_cfg = nodes['LLM']['Configs']['LLM']
    assert llm_cfg['OutputFormat'] == 'json'
    assert llm_cfg['OutputSchema'] == [{'Name': 'raw_output', 'Type': 0}]
    assert llm_cfg['Temperature'] == 0
    assert llm_cfg['MaxTokens'] == 16384
    assert llm_cfg['Retries'] == 0
    assert llm_cfg['TimeoutSeconds'] == 180
