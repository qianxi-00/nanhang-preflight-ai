import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import (
    CallCancelled,
    ExecutionError,
    ProbeResult,
    StructuredModel,
    TransportError,
)


class _LoopbackOpenAIServer:
    """Minimal loopback OpenAI-compatible server for connection-reuse & async tests."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length else b''
                body = json.loads(raw.decode('utf-8')) if raw else {}
                outer.requests.append({'path': self.path, 'body': body, 'auth': self.headers.get('Authorization')})
                status, payload = outer.handler(body)
                encoded = json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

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


def _ok_completion(_body):
    return 200, {
        'id': 'synthetic',
        'model': 'test-model',
        'choices': [
            {
                'index': 0,
                'finish_reason': 'stop',
                'message': {'role': 'assistant', 'content': '{"items":[{"status":"ok","quote":"合成"}]}'},
            }
        ],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 8, 'total_tokens': 18},
    }


def test_sync_calls_reuse_persistent_loop_and_clients():
    with _LoopbackOpenAIServer(_ok_completion) as srv:
        settings = Settings(
            _env_file=None,
            model_base_url=srv.base_url,
            model_name='test-model',
            model_api_key='',
            v07_model_structure='json_mode',
        )
        model = StructuredModel(settings)
        try:
            r1 = model('k1', 'Return JSON', {'n': 1}, ProbeResult, timeout=5, output_tokens=256)
            first_loop = model._loop
            first_bg_http = model._bg_async_http
            first_sync_http = model._sync_http
            assert r1.items[0].status == 'ok'
            assert first_loop is not None
            assert first_bg_http is not None and not first_bg_http.is_closed
            assert first_sync_http is not None and not first_sync_http.is_closed

            r2 = model('k2', 'Return JSON', {'n': 2}, ProbeResult, timeout=5, output_tokens=256)
            assert r2.items[0].status == 'ok'
            # Same persistent background event loop, AsyncClient, and SyncClient reused
            assert model._loop is first_loop
            assert model._bg_async_http is first_bg_http
            assert model._sync_http is first_sync_http
            # No dummy Authorization header leaked when model_api_key is empty
            assert all(req['auth'] is None for req in srv.requests)
        finally:
            model.close()
        assert first_bg_http.is_closed
        assert first_sync_http.is_closed
        with pytest.raises(TransportError) as caught:
            model('k3', 'Return JSON', {'n': 3}, ProbeResult, timeout=1, output_tokens=256)
        assert caught.value.code == 'MODEL_UNAVAILABLE'
        model.close()  # Idempotent


def test_native_async_ainvoke_reuses_persistent_async_client_and_supports_cancel():
    with _LoopbackOpenAIServer(_ok_completion) as srv:
        settings = Settings(
            _env_file=None,
            model_base_url=srv.base_url,
            model_name='test-model',
            model_api_key='synthetic-key',
            v07_model_structure='json_mode',
            risk_interpretation_thinking='disabled',
        )
        model = StructuredModel(settings)

        async def run():
            try:
                r1 = await model.ainvoke(
                    'k1', 'Return JSON', {'n': 1}, ProbeResult,
                    timeout=5, output_tokens=256, capability='risk_interpretation',
                )
                first_async_http = model._async_http
                assert r1.items[0].status == 'ok'
                assert first_async_http is not None and not first_async_http.is_closed
                # Native async path should NOT spin up background sync loop
                assert model._loop is None

                r2 = await model.ainvoke(
                    'k2', 'Return JSON', {'n': 2}, ProbeResult,
                    timeout=5, output_tokens=256, capability='risk_interpretation',
                )
                assert r2.items[0].status == 'ok'
                assert model._async_http is first_async_http

                ev = asyncio.Event()
                ev.set()
                with pytest.raises(CallCancelled):
                    await model.ainvoke(
                        'k3', 'Return JSON', {'n': 3}, ProbeResult,
                        timeout=5, output_tokens=256, capability='risk_interpretation', cancel_event=ev,
                    )
            finally:
                await model.aclose()
            assert first_async_http.is_closed

        asyncio.run(run())


def test_type_error_not_masked_as_retryable_model_invalid_output(monkeypatch):
    def broken_factory():
        raise TypeError('unexpected programming bug')

    settings = Settings(
        _env_file=None,
        model_base_url='https://example.test/v1',
        model_name='test-model',
        model_api_key='synthetic',
        v07_model_structure='json_mode',
    )
    model = StructuredModel(settings, http_client_factory=broken_factory)
    model.method = 'json_mode'
    try:
        with pytest.raises(TypeError, match='unexpected programming bug'):
            model('k', 'Return JSON', {}, ProbeResult, timeout=3, output_tokens=256)
    finally:
        model.close()


def test_structured_model_recovers_trailing_comma_extra_keys_and_logs_sanitized_invalid_output(caplog):
    import logging
    from pydantic import BaseModel, ConfigDict

    class _StrictCount(BaseModel):
        model_config = ConfigDict(extra='forbid', strict=True)
        count: int
        labels: list[str]

    caplog.set_level(logging.WARNING, logger='sop.v07.model')
    secret_key = 'sk-secret-v07-diag'
    sensitive_text = '敏感航前会议转写CZ8888不可外泄'
    responses = [
        # Recoverable: prose + trailing comma + extra key + string int
        '说明如下：\n{"count": "4", "labels": ["ok",], "reasoning": "extra",}',
        # Unrecoverable: wrong type containing sensitive text
        json.dumps({'count': sensitive_text, 'labels': ['a']}, ensure_ascii=False),
    ]

    def handler(_body):
        content = responses.pop(0)
        return 200, {
            'id': 'synthetic',
            'model': 'test-model',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': content}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 8, 'total_tokens': 18},
        }

    with _LoopbackOpenAIServer(handler) as srv:
        settings = Settings(
            _env_file=None,
            model_base_url=srv.base_url,
            model_name='test-model',
            model_api_key=secret_key,
            v07_model_structure='json_mode',
        )
        model = StructuredModel(settings)
        model.method = 'json_mode'
        try:
            recovered = model('k-ok', 'Return JSON', {}, _StrictCount, timeout=5, output_tokens=256, capability='sop_review')
            assert recovered == _StrictCount(count=4, labels=['ok'])

            with pytest.raises(ExecutionError) as err:
                model('k-bad', 'Return JSON', {}, _StrictCount, timeout=5, output_tokens=256, capability='sop_final_review')
            assert (err.value.code, err.value.retryable) == ('MODEL_INVALID_OUTPUT', True)
        finally:
            model.close()

    assert 'model_invalid_output' in caplog.text
    assert 'capability=sop_final_review' in caplog.text
    assert 'stage=schema_validate' in caplog.text
    assert 'count:int_type' in caplog.text
    logged = caplog.text + ''.join(repr(vars(r)) for r in caplog.records)
    assert sensitive_text not in logged
    assert secret_key not in logged
