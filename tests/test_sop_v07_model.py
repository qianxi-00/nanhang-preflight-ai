import json
import socket
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, StructuredModel, TransportError, fit_input
from preflight_ai.platform.sop_v07_runtime import TaskRuntime


@pytest.fixture(autouse=True)
def isolate_http_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def test_input_budget_is_independent_from_the_output_cap():
    settings = Settings(_env_file=None)
    assert settings.v07_model_context_tokens == 500_000
    assert settings.v07_model_output_tokens == 64_000
    limits = {'context': settings.v07_model_context_tokens, 'output': settings.v07_model_output_tokens}
    runtime = TaskRuntime(None, {'plan': {'limits': limits}}, None, None)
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
    assert sent[1]['max_completion_tokens'] == 64_000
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
                            model_name='test-model', model_api_key='', v07_model_structure='json_mode',
                            v07_model_unix_socket='')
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
                        model_api_key='', v07_model_structure='json_mode', v07_model_unix_socket='')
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
