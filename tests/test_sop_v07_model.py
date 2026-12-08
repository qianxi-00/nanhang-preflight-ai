import json
from contextlib import contextmanager
import socket
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, ProbeResult, StructuredModel, TransportError, fit_input
from preflight_ai.platform.sop_v07_runtime import TaskRuntime


@pytest.fixture(autouse=True)
def isolate_http_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def test_input_budget_is_independent_from_the_output_cap():
    settings = Settings(_env_file=None)
    assert settings.v07_model_context_tokens == 112_000
    assert settings.v07_model_output_tokens == 16_384
    limits = {'context': settings.v07_model_context_tokens, 'output': settings.v07_model_output_tokens}
    runtime = TaskRuntime(None, {'clock_monotonic': 0, 'claimed_at': 0, 'started_at': 0,
                                'plan': {'limits': limits, 'deadline_seconds': 100}}, None, None)
    overhead = fit_input('', {}, ProbeResult)
    prompt = 'x' * (limits['context'] - overhead)
    assert runtime.fits(prompt, {}, ProbeResult)
    with pytest.raises(ExecutionError) as error:
        runtime.call('test', prompt + 'x', {}, ProbeResult)
    assert error.value.code == 'INPUT_BUDGET_EXCEEDED'


def test_deepseek_json_probe_can_disable_thinking_without_changing_gateway_defaults():
    sent = []

    def transport(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'deepseek-flash',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}',
            }}],
        })

    for mode in ('disabled', None):
        settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='deepseek-flash',
                            model_api_key='synthetic', v07_model_structure='json_mode', v07_model_thinking=mode)
        model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
        try:
            assert model.probe(3) == 'json_mode'
            model('test', 'Return JSON', {}, ProbeResult, timeout=3, output_tokens=settings.v07_model_output_tokens)
        finally:
            model.close()
    assert sent[0]['thinking'] == {'type': 'disabled'}
    assert 'thinking' not in sent[2]
    assert sent[1]['max_tokens'] == 16_384
    assert 'max_completion_tokens' not in sent[1]
    assert all(request['response_format'] == {'type': 'json_object'} for request in sent)


@pytest.mark.parametrize('method', ['json_schema', 'json_mode'])
def test_output_limit_reports_a_retryable_model_failure(method):
    def transport(request):
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'test-model',
            'choices': [{'index': 0, 'finish_reason': 'length', 'message': {
                'role': 'assistant', 'content': '{"items":[]}',
            }}],
        })

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='test-model',
                        model_api_key='synthetic', v07_model_structure=method)
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    try:
        with pytest.raises(ExecutionError) as error:
            model._invoke(method, 'Return JSON', {}, ProbeResult, 3, 256)
    finally:
        model.close()
    assert error.value.code == 'MODEL_OUTPUT_LIMIT'
    assert error.value.retryable


@pytest.mark.parametrize(('status', 'hint', 'expected'), [
    (429, '7', 7.0), (429, '120', 30.0), (503, 'Wed, 21 Oct 2026 07:28:00 GMT', None), (502, None, None),
])
def test_gateway_backpressure_keeps_its_status_and_a_bounded_retry_hint(status, hint, expected):
    def transport(request):
        return httpx.Response(status, headers={'retry-after': hint} if hint else {},
                              json={'error': {'message': 'synthetic'}})

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='test-model',
                        model_api_key='synthetic', v07_model_structure='json_mode')
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    try:
        with pytest.raises(TransportError) as error:
            model._invoke('json_mode', 'Return JSON', {}, ProbeResult, 3, 256)
    finally:
        model.close()
    assert (error.value.code, error.value.status, error.value.retry_after) == ('MODEL_UNAVAILABLE', status, expected)


class _CallStore:
    def reserve_call(self, *args):
        return None


class _OpenSlots:
    per_meeting = 1

    @contextmanager
    def take(self, meeting_id, remaining):
        yield


def _runtime(deadline, failures):
    limits = {'context': 500_000, 'output': 256, 'calls': 10, 'tokens': None, 'retries': 4, 'timeout': 5}

    def model(key, prompt, payload, schema, **options):
        if failures:
            raise failures.pop(0)
        return ProbeResult(items=[])

    claim = {'id': 'task-backoff', 'meeting_id': 'backoff', 'clock_monotonic': 0, 'claimed_at': 0, 'started_at': 0,
             'plan': {'limits': limits, 'deadline_seconds': deadline}}
    return TaskRuntime(_CallStore(), claim, _OpenSlots(), model)


@pytest.mark.parametrize(('deadline', 'expected'), [(100, [3.0, 2.0, 4.0, 8.0]), (2.5, [2.5, 2.0, 2.5, 2.5])])
def test_transport_failures_back_off_within_the_task_deadline(monkeypatch, deadline, expected):
    slept = []
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: 0.0)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', slept.append)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.random.uniform', lambda low, high: high)
    failures = [TransportError('MODEL_UNAVAILABLE', status=429, retry_after=3.0), TransportError('MODEL_TIMEOUT'),
                TransportError('MODEL_UNAVAILABLE', status=503), TransportError('MODEL_UNAVAILABLE', status=502)]
    assert _runtime(deadline, failures).call('test', 'Return JSON', {}, ProbeResult) == ProbeResult(items=[])
    assert slept == expected


def test_transport_failures_surface_after_the_last_retry(monkeypatch):
    slept = []
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.monotonic', lambda: 0.0)
    monkeypatch.setattr('preflight_ai.platform.sop_v07_runtime.sleep', slept.append)
    failures = [TransportError('MODEL_TIMEOUT') for _ in range(5)]
    with pytest.raises(TransportError) as error:
        _runtime(100, failures).call('test', 'Return JSON', {}, ProbeResult)
    assert error.value.code == 'MODEL_TIMEOUT' and len(slept) == 4 and not failures
@pytest.mark.parametrize('fallback', [False, True])
def test_probe_fallbacks_and_generation_share_one_timeout(monkeypatch, fallback):
    from preflight_ai.platform import sop_v07_model

    now, waits = [0.0], []
    monkeypatch.setattr(sop_v07_model, 'monotonic', lambda: now[0], raising=False)
    settings = Settings(_env_file=None, v07_model_structure='auto' if fallback else 'json_mode')
    model = StructuredModel(settings)

    def invoke(method, prompt, payload, schema, timeout, output_tokens):
        waits.append(timeout)
        now[0] += min(timeout, 4)
        if timeout < 4:
            raise TransportError('MODEL_TIMEOUT')
        if fallback and len(waits) == 1:
            raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
        return schema(items=[{'status': 'ok'}])

    monkeypatch.setattr(model, '_invoke', invoke)
    try:
        with pytest.raises(TransportError) as failure:
            model('test', 'Return JSON', {}, ProbeResult, timeout=5, output_tokens=256)
        assert failure.value.code == 'MODEL_TIMEOUT'
        assert waits == [5, 1] and now[0] == 5
    finally:
        model.close()


def test_structure_probe_lock_wait_obeys_the_call_timeout(monkeypatch):
    model = StructuredModel(Settings(_env_file=None))
    monkeypatch.setattr(model, '_invoke', lambda *args: ProbeResult(items=[{'status': 'ok'}]))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            model.lock.acquire()
            task = pool.submit(model.probe, 0.1)
            try:
                with pytest.raises(TransportError) as failure:
                    task.result(1)
                assert failure.value.code == 'MODEL_TIMEOUT'
            finally:
                model.lock.release()
    finally:
        model.close()


@pytest.mark.parametrize('cached_method', [False, True])
def test_loopback_trickling_completion_obeys_total_call_deadline(cached_method):
    trickle = Event()
    stop = Event()
    slow_request_started = Event()
    peer_disconnected = Event()
    handler_finished = Event()
    completion = json.dumps({
        'id': 'synthetic', 'object': 'chat.completion', 'created': 0, 'model': 'test-model',
        'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}',
        }}],
    }).encode()

    class CompletionHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.settimeout(2)
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(completion)))
            self.send_header('Connection', 'close')
            self.end_headers()
            if not trickle.is_set():
                self.wfile.write(completion)
                return

            slow_request_started.set()
            chunk_size = (len(completion) + 11) // 12
            try:
                for offset in range(0, len(completion), chunk_size):
                    if offset and stop.wait(0.07):
                        return
                    self.wfile.write(completion[offset:offset + chunk_size])
                    self.wfile.flush()
            except OSError:
                peer_disconnected.set()
            finally:
                handler_finished.set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), CompletionHandler)
    server.daemon_threads = False
    server_thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
    server_thread.start()
    try:
        settings = Settings(_env_file=None, model_base_url=f'http://127.0.0.1:{server.server_port}/v1',
                            model_name='test-model', model_api_key='', v07_model_structure='json_mode')
        model = StructuredModel(settings)
        try:
            if cached_method:
                assert model.probe(3) == 'json_mode'
            trickle.set()

            started = monotonic()
            with pytest.raises(TransportError) as failure:
                model('test', 'Return JSON', {}, ProbeResult, timeout=0.3, output_tokens=256)
            elapsed = monotonic() - started

            assert failure.value.code == 'MODEL_TIMEOUT'
            assert elapsed < 0.5, f'trickling response exceeded the call budget: {elapsed:.3f}s'
            assert slow_request_started.is_set()
            assert handler_finished.wait(1)
            assert peer_disconnected.is_set()
        finally:
            model.close()
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=1)
    assert not server_thread.is_alive()


@pytest.mark.parametrize('cached_method', [False, True])
def test_slow_dns_does_not_hold_the_model_worker_after_its_deadline(monkeypatch, cached_method):
    original = socket.getaddrinfo
    resolver_started, release_resolver, resolver_finished = Event(), Event(), Event()

    def resolve(host, *args, **kwargs):
        if host not in ('slow-dns.test', b'slow-dns.test'):
            return original(host, *args, **kwargs)
        resolver_started.set()
        try:
            if not release_resolver.wait(3):
                raise OSError('synthetic resolver was not released')
            return original('127.0.0.1', *args, **kwargs)
        finally:
            resolver_finished.set()

    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    settings = Settings(_env_file=None, model_base_url='http://slow-dns.test:9/v1', model_name='test-model',
                        model_api_key='', v07_model_structure='json_mode')
    model = StructuredModel(settings)
    if cached_method:
        model.method = 'json_mode'
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(model, 'test', 'Return JSON', {}, ProbeResult, timeout=0.3, output_tokens=256)
        try:
            assert resolver_started.wait(1)
            with pytest.raises(TransportError) as failure:
                task.result(timeout=0.6)
            assert failure.value.code == 'MODEL_TIMEOUT'
            assert not resolver_finished.is_set()
        finally:
            release_resolver.set()
            assert resolver_finished.wait(1)
            model.close()


def test_per_capability_thinking_setting_controls_request_payload():
    sent = []

    def transport(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            'id': 'synthetic', 'model': 'deepseek-flash',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant',
                        'content': '{"items": [{"status": "ok", "quote": "test"}]}'}}],
        })

    settings = Settings(
        _env_file=None, model_base_url='https://example.test/v1', model_name='deepseek-flash',
        model_api_key='test-key', v07_model_structure='json_schema',
        sop_review_thinking='disabled', sop_final_review_thinking='enabled',
    )
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    model.method = 'json_schema'
    try:
        model('k1', 'p', {'a': 1}, ProbeResult, timeout=5, output_tokens=128, capability='sop_review')
        model('k2', 'p', {'a': 2}, ProbeResult, timeout=5, output_tokens=128, capability='sop_final_review')
        assert sent[0].get('thinking') == {'type': 'disabled'}
        assert sent[1].get('thinking') == {'type': 'enabled'}
    finally:
        model.close()


def test_cooperative_cancel_event_aborts_inflight_call():
    import asyncio

    cancel_event = Event()
    entered = Event()

    class SlowAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            entered.set()
            await asyncio.sleep(5)
            return httpx.Response(200, json={'choices': []})

    settings = Settings(_env_file=None, model_base_url='https://example.test/v1', model_name='deepseek-flash',
                        model_api_key='test-key', v07_model_structure='json_schema')
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=SlowAsyncTransport()))
    model.method = 'json_schema'
    try:
        def trigger():
            if entered.wait(2):
                cancel_event.set()

        t = Thread(target=trigger, daemon=True)
        t.start()
        started = monotonic()
        with pytest.raises(CallCancelled):
            model('k', 'p', {'a': 1}, ProbeResult, timeout=5, output_tokens=128, cancel_event=cancel_event)
        assert monotonic() - started < 1.5
    finally:
        model.close()


def test_capability_thinking_defaults_and_sop_final_review_override():
    from preflight_ai.platform.sop_v07_model import model_identity

    defaults = Settings(_env_file=None, model_name='deepseek-chat')
    assert defaults.model_backend == 'hiagent_workflow'
    assert defaults.sop_group_max_points == 16
    assert defaults.sop_final_group_max_points == 16
    assert (defaults.v07_model_per_meeting, defaults.v07_model_global) == (10, 20)
    assert (defaults.main_review_min_segments, defaults.main_review_max_wait_seconds, defaults.main_review_overlap_segments) == (50, 300, 10)
    assert (defaults.supplement_review_min_segments, defaults.supplement_review_max_wait_seconds, defaults.supplement_review_overlap_segments) == (5, 30, 2)
    assert defaults.capability_route('sop_live_review').thinking == 'disabled'
    assert defaults.capability_route('sop_review').thinking == 'disabled'
    assert defaults.capability_route('sop_final_review').thinking == 'disabled'
    assert defaults.capability_route('minutes_compose').thinking == 'disabled'
    assert defaults.capability_route('qa').thinking == 'disabled'
    assert model_identity(defaults) == 'hiagent:deepseek-chat'
    assert model_identity(Settings(_env_file=None, model_backend='openai', model_name='deepseek-chat')) == 'deepseek-chat'

    inherited = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_sop_review_api_key='hi-rev-key',
    )
    live_route = inherited.capability_route('sop_live_review')
    assert (live_route.thinking, live_route.api_key) == ('disabled', 'hi-rev-key')

    explicit = Settings(_env_file=None, sop_final_review_thinking='enabled')
    assert explicit.capability_route('sop_final_review').thinking == 'enabled'
