"""Unit tests for v2.0.0 Stage 1 foundation primitives and upgrades."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from typing import Annotated, TypedDict

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from pydantic import BaseModel
import pytest

from preflight_ai.app.allinone import build_process_specs
from preflight_ai.platform import db_compat, retry
from preflight_ai.platform.asgi_auth import BearerAuthMiddleware, check_bearer_auth
from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import HiAgentStructuredModel, HiAgentWorkflowClient, _strip_fence
from preflight_ai.platform.qa_embedding import DEFAULT_QWEN3_QUERY_INSTRUCTION, EmbeddingClient, EmbeddingError
from preflight_ai.platform.sop_v07_model import ProbeResult, StructuredModel, schema_json
from preflight_ai.platform.sop_v07_runtime import END, START, Send, StateGraph
from preflight_ai.platform.wakeup import (
    TOPIC_ENV_VARS,
    TOPIC_QA_TURN_EVENT,
    TOPIC_QA_WORK,
    TOPIC_SOP_OUTBOX,
    TOPIC_SOP_TASK,
    AdaptivePoll,
    WakeupBus,
    allocate_wakeup_env,
    notify_wakeup,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


# ── 1. retry.parse_retry_after ───────────────────────────────────────────────


def test_parse_retry_after_handles_responses_dicts_scalars_and_bounds():
    assert retry.parse_retry_after(None) is None
    assert retry.parse_retry_after('') is None
    assert retry.parse_retry_after('   ') is None
    assert retry.parse_retry_after(True) is None
    assert retry.parse_retry_after(-1.0) is None
    assert retry.parse_retry_after('nan') is None
    assert retry.parse_retry_after('inf') is None
    assert retry.parse_retry_after('Wed, 21 Oct 2026 07:28:00 GMT') is None
    assert retry.parse_retry_after('2.5') == 2.5
    assert retry.parse_retry_after(120, max_seconds=30.0) == 30.0
    assert retry.parse_retry_after({'Retry-After': ' 4.25 '}) == 4.25
    assert retry.parse_retry_after(httpx.Response(429, headers={'Retry-After': '7.5'})) == 7.5
    assert retry.parse_retry_after(httpx.Response(429, headers={'Retry-After': '90'}), max_seconds=30.0) == 30.0
    assert retry.parse_retry_after(httpx.Response(429)) is None


# ── 2. wakeup.py (WakeupBus + AdaptivePoll + allocate_wakeup_env) ────────────


def test_wakeup_bus_loopback_udp_multi_topic_and_fallback():
    allocated = allocate_wakeup_env({})
    assert set(allocated.keys()) == set(TOPIC_ENV_VARS.values())
    ports = [int(v) for v in allocated.values()]
    assert len(set(ports)) == 4
    assert all(1 <= p <= 65535 for p in ports)

    received: dict[str, list[str]] = {t: [] for t in TOPIC_ENV_VARS}
    events: dict[str, Event] = {t: Event() for t in TOPIC_ENV_VARS}
    bus = WakeupBus(env=allocated)
    listeners = {}
    try:
        for topic in TOPIC_ENV_VARS:
            def _on_msg(payload: str, _t=topic) -> None:
                received[_t].append(payload)
                events[_t].set()

            listeners[topic] = bus.listen(topic, on_wakeup=_on_msg)
            assert listeners[topic].active is True

        for topic in (TOPIC_SOP_TASK, TOPIC_SOP_OUTBOX, TOPIC_QA_WORK, TOPIC_QA_TURN_EVENT):
            started = monotonic()
            assert bus.notify(topic, 'ping') is True
            assert events[topic].wait(1.0), f'topic {topic} did not wake'
            assert monotonic() - started < 0.5
            assert received[topic] == [f'{topic}:ping']

        # One-shot notify_wakeup helper with fallback PREFLIGHT_WAKEUP_PORT
        fallback_port = int(allocated[TOPIC_ENV_VARS[TOPIC_SOP_TASK]])
        events[TOPIC_SOP_TASK].clear()
        assert notify_wakeup('custom_topic', 'ok', env={'PREFLIGHT_WAKEUP_PORT': str(fallback_port)}) is True
        assert events[TOPIC_SOP_TASK].wait(1.0)
    finally:
        for listener in listeners.values():
            listener.close()
            listener.close()  # idempotent
        bus.close()
        bus.close()  # idempotent

    # Disabled bus never raises and returns False
    disabled_bus = WakeupBus(env={})
    assert disabled_bus.enabled() is False
    assert disabled_bus.notify(TOPIC_SOP_TASK) is False
    with disabled_bus.listen(TOPIC_SOP_TASK) as noop_listener:
        assert noop_listener.active is False
    disabled_bus.close()


def test_adaptive_poll_backoff_and_instant_wake():
    poll = AdaptivePoll(initial=0.02, max_interval=0.08, factor=2.0, active_interval=0.01)
    assert poll.interval == pytest.approx(0.02)

    # Idle waits grow exponentially up to max_interval
    assert poll.wait() is False
    assert poll.interval == pytest.approx(0.04)
    assert poll.wait() is False
    assert poll.interval == pytest.approx(0.08)
    assert poll.wait() is False
    assert poll.interval == pytest.approx(0.08)

    # Wake unblocks a long wait immediately and resets to active_interval (0.05 default / 0.01 here)
    poll_long = AdaptivePoll(initial=0.25, max_interval=1.5, factor=1.5, active_interval=0.05)

    def _trigger() -> None:
        sleep(0.03)
        poll_long.wake()

    t = Thread(target=_trigger, daemon=True)
    t.start()
    started = monotonic()
    woken = poll_long.wait(max_wait=2.0)
    elapsed = monotonic() - started
    t.join(timeout=1.0)

    assert woken is True
    assert elapsed < 0.5
    assert poll_long.interval == pytest.approx(0.05)


# ── 3. asgi_auth.py (BearerAuthMiddleware) ───────────────────────────────────


def test_asgi_bearer_auth_middleware_enforces_tokens_exempts_healthz_and_redacts_logs(caplog):
    caplog.set_level(logging.INFO, logger='preflight.test.auth')
    app = FastAPI()

    @app.get('/healthz')
    def healthz():
        return {'status': 'ok'}

    @app.post('/api/v1/demo/echo')
    async def echo():
        return {'ok': True}

    secret_token = 'secret-good-token-999'
    forbidden_token = 'secret-other-module-token-888'
    app.add_middleware(
        BearerAuthMiddleware,
        expected_token=secret_token,
        forbidden_tokens=(forbidden_token,),
        logger=logging.getLogger('preflight.test.auth'),
        log_prefix='demo',
        max_post_bytes=32,
    )

    with TestClient(app) as client:
        # /healthz exempt from auth
        assert client.get('/healthz').status_code == 200

        # Missing / wrong token -> 401 with WWW-Authenticate: Bearer
        r401 = client.post('/api/v1/demo/echo', json={'a': 1})
        assert r401.status_code == 401
        assert r401.headers.get('www-authenticate') == 'Bearer'
        assert r401.json()['code'] == 'UNAUTHENTICATED'

        # Wrong-module token -> 403
        r403 = client.post('/api/v1/demo/echo', json={'a': 1}, headers={'Authorization': f'Bearer {forbidden_token}'})
        assert r403.status_code == 403
        assert r403.json()['code'] == 'FORBIDDEN'

        # Valid token + small payload -> 200
        r200 = client.post('/api/v1/demo/echo', json={'a': 1}, headers={'Authorization': f'Bearer {secret_token}'})
        assert r200.status_code == 200

        # Valid token + oversized payload -> 413
        r413 = client.post(
            '/api/v1/demo/echo',
            content=b'x' * 64,
            headers={'Authorization': f'Bearer {secret_token}'},
        )
        assert r413.status_code == 413

    # Duplicate authorization headers rejected even if one matches
    dup_scope = {
        'type': 'http',
        'headers': [(b'authorization', f'Bearer {secret_token}'.encode()), (b'authorization', b'Bearer extra')],
    }
    assert check_bearer_auth(dup_scope, expected_token=secret_token).status_code == 401
    assert check_bearer_auth({'type': 'http', 'headers': []}, expected_token='').status_code == 503
    assert check_bearer_auth({'type': 'http', 'headers': []}, expected_token='', auth_disabled=True).allowed is True

    # No secret token ever appears in logs
    assert secret_token not in caplog.text
    assert forbidden_token not in caplog.text


# ── 4. qa_embedding.py (EmbeddingClient) ─────────────────────────────────────


def test_embedding_client_float_format_qwen3_instruction_retry_and_sanitized_logs(monkeypatch, caplog):
    from preflight_ai.platform import retry as retry_mod

    caplog.set_level(logging.WARNING, logger='preflight.qa.embedding')
    sleeps: list[float] = []
    monkeypatch.setattr(retry_mod, 'sleep_with_cancel', lambda delay, cancel=None: sleeps.append(delay) or False)

    seen: list[dict] = []
    attempts = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        body = json.loads(req.content.decode('utf-8'))
        seen.append({'path': req.url.path, 'auth': req.headers.get('Authorization'), 'body': body})
        if attempts[0] == 1:
            return httpx.Response(429, headers={'Retry-After': '1.25'}, json={'error': 'rate limit'})
        # Return out-of-order indices to verify ordering preservation
        n = len(body['input'])
        return httpx.Response(
            200,
            json={
                'data': [
                    {'index': i, 'embedding': [float(i + 1)] * 4}
                    for i in reversed(range(n))
                ],
            },
        )

    secret_key = 'sk-secret-siliconflow-embedding-key'
    client = EmbeddingClient(
        'https://api.siliconflow.cn/v1',
        'Qwen/Qwen3-Embedding-4B',
        secret_key,
        dimensions=4,
        timeout=15.0,
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )
    try:
        # Document embedding: no Instruct prefix, encoding_format=float, dimensions=4, retried once
        doc_vecs = client.embed(['条款一', '条款二'])
        assert doc_vecs == [[1.0] * 4, [2.0] * 4]
        assert sleeps == [1.25]
        assert seen[0]['path'] == '/v1/embeddings'
        assert seen[0]['body'] == {
            'model': 'Qwen/Qwen3-Embedding-4B',
            'input': ['条款一', '条款二'],
            'encoding_format': 'float',
            'dimensions': 4,
        }

        # Query embedding: auto-applies Qwen3 asymmetric instruction
        q_vec = client.embed_query('充电宝携带规定')
        assert q_vec == [1.0] * 4
        q_input = seen[-1]['body']['input'][0]
        assert q_input == f'Instruct: {DEFAULT_QWEN3_QUERY_INSTRUCTION}\nQuery: 充电宝携带规定'
        # Already prefixed query is not double-prefixed
        assert client.format_query(q_input) == q_input

        # Empty list makes zero HTTP calls
        before = len(seen)
        assert client.embed([]) == []
        assert len(seen) == before

        # Expired remaining_fn fails fast before HTTP call
        with pytest.raises(TimeoutError):
            client.embed(['timeout'], remaining_fn=lambda: 0.0)
    finally:
        client.close()

    # Closed client raises EmbeddingError
    with pytest.raises(EmbeddingError):
        client.embed(['after-close'])

    # Logs never leak API key
    assert secret_key not in caplog.text


def test_embedding_client_non_retryable_4xx_and_dimension_mismatch():
    def bad_400(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={'error': 'bad request'})

    c1 = EmbeddingClient('https://embed.test/v1/embeddings', 'bge-m3', 'k1', max_retries=3, transport=httpx.MockTransport(bad_400))
    try:
        assert c1.url.path == '/v1/embeddings'  # no /embeddings/embeddings duplication
        assert c1.query_instruction == ''
        with pytest.raises(EmbeddingError) as err:
            c1.embed(['x'])
        assert err.value.status_code == 400 and err.value.retryable is False
    finally:
        c1.close()

    def wrong_dim(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'data': [{'index': 0, 'embedding': [0.1, 0.2]}]})

    c2 = EmbeddingClient('https://embed.test/v1', 'bge-m3', 'k1', dimensions=4, transport=httpx.MockTransport(wrong_dim))
    try:
        with pytest.raises(ValueError, match='QA_EMBEDDING_DIMENSIONS'):
            c2.embed(['x'])
    finally:
        c2.close()


# ── 5. db_compat.py shared_server_engine & release_shared_engine ─────────────


def test_shared_server_engine_refcounting_roles_and_mysql_timeouts():
    dsn = 'mysql://u:p@127.0.0.1:3306/preflight_test_shared'
    e1 = db_compat.shared_server_engine(dsn, role='api')
    e2 = db_compat.shared_server_engine(dsn, role='api')
    e_worker = db_compat.shared_server_engine(dsn, role='worker')
    e_health = db_compat.shared_server_engine(dsn, role='health')
    try:
        assert e1 is e2
        assert e1 is not e_worker
        assert e1 is not e_health
        assert e1.pool.size() == 12
        assert e1.pool._max_overflow == 12
        assert e_worker.pool.size() == 6
        assert e_health.pool.size() == 1
        assert e_health.pool._max_overflow == 0

        # Releasing one ref keeps shared engine alive; second ref disposes it
        assert db_compat.release_shared_engine(e1) is False
        assert db_compat.release_shared_engine(e2) is True
    finally:
        db_compat.release_shared_engine(e_worker)
        db_compat.release_shared_engine(e_health)

    # SQLite returns distinct non-shared engines
    s1 = db_compat.shared_server_engine('sqlite:///:memory:', role='api')
    s2 = db_compat.shared_server_engine('sqlite:///:memory:', role='api')
    assert s1 is not s2
    assert db_compat.release_shared_engine(s1) is True
    assert db_compat.release_shared_engine(s2) is True

    with pytest.raises(ValueError, match='unknown engine role'):
        db_compat.shared_server_engine(dsn, role='nonexistent')


# ── 6. hiagent_model.py upgrades (no lazy probe, 504 fallback, orphan </think>, CA cache) ──


def test_hiagent_504_single_fallback_orphan_think_and_ca_cache(monkeypatch, tmp_path):
    # Orphan </think> without opening <think> tag is stripped cleanly
    assert _strip_fence('内部思考文本...\n</think>\n{"items":[]}') == '{"items":[]}'

    # prefer_sync encountering 504 falls back to async for that call ONLY (does NOT permanently disable sync)
    paths: list[str] = []
    sync_calls = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            sync_calls[0] += 1
            if sync_calls[0] == 1:
                return httpx.Response(504, json={'message': 'gateway timeout'})
            return httpx.Response(200, json={'runId': 'sync-2', 'status': 'success', 'output': '{"items":[]}'})
        if req.url.path.endswith('/run_app_workflow'):
            # Verify compact InputData JSON (no spaces after ':' / ',')
            raw_body = json.loads(req.content.decode('utf-8'))
            assert '": ' not in raw_body['InputData']
            return httpx.Response(200, json={'runId': 'async-after-504'})
        if req.url.path.endswith('/query_run_app_process'):
            return httpx.Response(200, json={'runId': 'async-after-504', 'status': 'success', 'output': '{"items":[]}'})
        return httpx.Response(404, json={})

    settings = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_base_url='https://hiagent.example.test',
        hiagent_api_key='hi-key',
        hiagent_transport_mode='async',
        hiagent_poll_initial_interval_seconds=0.0,
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    model = HiAgentStructuredModel(settings, http_client=http)
    try:
        r1 = model('k1', 'sys', {'n': 1}, ProbeResult, timeout=5, output_tokens=256, capability='sop_review')
        r2 = model('k2', 'sys', {'n': 2}, ProbeResult, timeout=5, output_tokens=256, capability='sop_review')
        assert r1.items == [] and r2.items == []
    finally:
        model.close()

    # Sync was attempted on BOTH calls (504 did NOT blacklist sync), and NO lazy probe was sent
    assert sync_calls[0] == 2
    assert paths == [
        '/api/proxy/api/v1/sync_run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
        '/api/proxy/api/v1/query_run_app_process',
        '/api/proxy/api/v1/sync_run_app_workflow',
    ]

    # Verify CA file stat/SSL creation is cached across multiple calls
    fake_ca = tmp_path / 'ca.pem'
    fake_ca.write_text('dummy', encoding='utf-8')
    stat_calls = [0]
    real_isfile = Path.is_file

    def counting_isfile(path):
        if str(path) == str(fake_ca):
            stat_calls[0] += 1
            return True
        return real_isfile(Path(path))

    monkeypatch.setattr('preflight_ai.platform.hiagent_model.os.path.isfile', counting_isfile)
    monkeypatch.setattr('preflight_ai.platform.hiagent_model.ssl.create_default_context', lambda cafile=None: object())

    client = HiAgentWorkflowClient(
        Settings(
            _env_file=None,
            hiagent_base_url='https://hiagent.example.test',
            hiagent_api_key='hi-key',
            hiagent_ca_file=str(fake_ca),
            hiagent_transport_mode='sync',
        ),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json={'runId': 'r', 'status': 'success', 'output': '{"items":[]}'})
            )
        ),
    )
    try:
        for _ in range(5):
            client.run('sys', '{}', timeout=3, output_tokens=128)
    finally:
        client.close()
    assert stat_calls[0] == 1


# ── 7. sop_v07_model.py native httpx function_calling & schema_json cache ────


def test_openai_native_function_calling_and_schema_json_cache():
    class _Mini(BaseModel):
        answer: str

    s1 = schema_json(_Mini)
    s2 = schema_json(_Mini)
    assert s1 is s2  # lru_cache identity hit

    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode('utf-8'))
        sent.append(body)
        if 'response_format' in body and body['response_format'].get('type') == 'json_schema':
            return httpx.Response(400, json={'error': {'type': 'invalid_request_error', 'code': 'unsupported'}})
        if 'tools' in body:
            tool_name = body['tools'][0]['function']['name']
            args = '{"items":[{"status":"ok","quote":"合成"}]}' if tool_name == 'ProbeResult' else '{"answer":"正常"}'
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'finish_reason': 'stop',
                        'message': {
                            'role': 'assistant',
                            'tool_calls': [{'function': {'name': tool_name, 'arguments': args}}],
                        },
                    }],
                    'usage': {'prompt_tokens': 5, 'completion_tokens': 4},
                },
            )
        return httpx.Response(500, json={})

    settings = Settings(
        _env_file=None,
        model_backend='openai',
        model_base_url='https://openai.test/v1',
        model_name='gpt-test',
        model_api_key='sk-test',
        v07_model_structure='auto',
    )
    model = StructuredModel(settings, http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        assert model.probe(5) == 'function_calling'
        res = model('k', 'sys', {'q': 1}, _Mini, timeout=5, output_tokens=128)
        assert res == _Mini(answer='正常')
    finally:
        model.close()


# ── 8. sop_v07_runtime.py transitional StateGraph without langgraph ──────────


def _merge_test_map(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {**left, **right}


class _ParallelState(TypedDict, total=False):
    keys: list[str]
    results: Annotated[dict[str, int], _merge_test_map]
    total: int


def test_transitional_state_graph_supports_parallel_send_and_reducers():
    def dispatch(state: _ParallelState):
        return [Send('worker', {'key': k}) for k in state['keys']] or 'reduce'

    def worker(inp: dict):
        return {'results': {inp['key']: len(inp['key'])}}

    def reduce(state: _ParallelState):
        return {'total': sum(state.get('results', {}).values())}

    g = StateGraph(_ParallelState)
    g.add_node(worker)
    g.add_node(reduce)
    g.add_conditional_edges(START, dispatch, ['worker', 'reduce'])
    g.add_edge('worker', 'reduce')
    g.add_edge('reduce', END)

    out = g.compile().invoke({'keys': ['a', 'bb', 'ccc']}, {'max_concurrency': 2})
    assert out['results'] == {'a': 1, 'bb': 2, 'ccc': 3}
    assert out['total'] == 6


# ── 9. allinone.py stdlib-only healthcheck, v07_api target, wakeup injection ─


def test_allinone_healthcheck_imports_only_stdlib_and_specs_use_v07_api_with_wakeup():
    # Fresh subprocess verifies importing allinone does NOT load sqlalchemy / pydantic / config
    code = (
        "import sys, preflight_ai.app.allinone as a; "
        "heavy = [m for m in ('sqlalchemy', 'pydantic', 'httpx', 'pymupdf', 'jieba') if m in sys.modules]; "
        "assert not heavy, f'heavy modules imported: {heavy}'"
    )
    proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

    wakeup = allocate_wakeup_env({})
    specs = build_process_specs(
        {'QA_ENABLED': 'true', 'CONSOLE_ENABLED': 'true', 'SOP_RESULT_URL': 'https://cb.test'},
        wakeup_env=wakeup,
    )
    api_spec = next(s for s in specs if s.name == 'api')
    assert 'preflight_ai.app.v07_api:create_app' in api_spec.cmd
    assert 'sop_primary' not in ' '.join(api_spec.cmd)
    for spec in specs:
        assert spec.env is not None
        for key, val in wakeup.items():
            assert spec.env[key] == val


# ── 10. Dockerfile multi-stage & pyproject.toml dependency slimming ──────────


def test_dockerfile_multistage_and_pyproject_slimming():
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'AS builder' in dockerfile
    assert 'AS runtime' in dockerfile
    assert 'UV_NO_CACHE=1' in dockerfile
    assert 'uv sync --frozen --no-dev' in dockerfile
    assert 'rm -f /app/tools/test_console/web_test.mjs' in dockerfile
    assert 'USER 10001:10001' in dockerfile
    runtime_part = dockerfile.split('FROM python:3.12-slim AS runtime', 1)[1]
    assert '/usr/local/bin/uv' not in runtime_part

    pyproject = (REPO_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    assert 'pymupdf>=1.25,<2' in pyproject
    assert '[project.optional-dependencies]' in pyproject
    assert 'postgres = [' in pyproject
    for removed in ('openpyxl', 'grpcio', 'protobuf', 'langgraph', 'langchain-openai'):
        assert removed not in pyproject
