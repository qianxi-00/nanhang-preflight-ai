from concurrent.futures import ThreadPoolExecutor
import logging
import ssl
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from preflight_ai.app import qa_worker
from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform import qa_embedding, qa_provider, qa_rerank, retry as retry_mod
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_embedding import EmbeddingError
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_provider import ProviderError, ProviderUnavailable, QaProvider
from preflight_ai.platform.qa_rerank import Reranker, RerankError
from preflight_ai.platform.qa_turn_store import TurnStore
from preflight_ai.platform.sop_v07_model import ExecutionError, TransportError
from test_qa_knowledge import Provider as StubDocProvider, parse
from test_qa_turns import EVIDENCE, SESSION, Knowledge as StubKnowledge, ask, snapshot


def _settings(**overrides):
    defaults = {
        'qa_provider_base_url': 'https://business.example',
        'qa_file_origin': 'https://files.example',
        'qa_provider_token': 'provider-token',
    }
    return Settings(_env_file=None, **(defaults | overrides))


@pytest.fixture
def fast_retry_sleep(monkeypatch):
    delays: list[float] = []

    def fake_sleep(delay, cancel_event=None):
        delays.append(delay)
        return bool(cancel_event is not None and cancel_event.is_set())

    monkeypatch.setattr(retry_mod, 'sleep_with_cancel', fake_sleep)
    monkeypatch.setattr(qa_turns, 'sleep_with_cancel', fake_sleep)
    return delays


def test_model_adapter_retries_transport_and_hiagent_errors_without_retrying_invalid_output(
    fast_retry_sleep, monkeypatch, caplog,
):
    cfg = _settings(model_timeout_seconds=45, qa_model_retries=3)
    calls = []

    def flaky_transport(key, prompt, payload, schema, *, timeout, output_tokens, capability=None):
        calls.append((key, timeout, capability))
        if len(calls) == 1:
            raise TransportError('MODEL_UNAVAILABLE')
        if len(calls) == 2:
            raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)
        return schema(faq_id=None)

    invoke = qa_worker._model_adapter(flaky_transport, cfg)
    with caplog.at_level(logging.WARNING, logger='preflight_ai.app.qa_worker'):
        result = invoke('faq_match', {'question': 'q', 'history': [], 'candidates': []}, qa_turns._FaqMatch)
    assert result.faq_id is None
    assert len(calls) == 3
    assert len(fast_retry_sleep) == 2
    assert all(cap == 'qa' for _, _, cap in calls)
    assert any('qa_model_transport_retry' in rec.message for rec in caplog.records)

    # MODEL_INVALID_OUTPUT must NOT be retried in _model_adapter (owned by Turns._call).
    invalid_calls = []

    def invalid_output_model(key, prompt, payload, schema, *, timeout, output_tokens):
        invalid_calls.append(timeout)
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    fast_retry_sleep.clear()
    with pytest.raises(ExecutionError) as invalid_exc:
        qa_worker._model_adapter(invalid_output_model, cfg)('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite)
    assert invalid_exc.value.code == 'MODEL_INVALID_OUTPUT'
    assert len(invalid_calls) == 1
    assert fast_retry_sleep == []

    # Non-retryable ExecutionError (e.g. 403/content_filter), MODEL_CONFIGURATION_CHANGED, and MODEL_OUTPUT_LIMIT must NOT be retried.
    for exc in (
        ExecutionError('MODEL_REQUEST_REJECTED', retryable=False),
        ExecutionError('MODEL_CONFIGURATION_CHANGED', retryable=True),
        ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True),
    ):
        err_calls = []

        def fail_once(key, prompt, payload, schema, *, timeout, output_tokens, _exc=exc):
            err_calls.append(timeout)
            raise _exc

        with pytest.raises(ExecutionError) as caught:
            qa_worker._model_adapter(fail_once, cfg)('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite)
        assert caught.value.code == exc.code
        assert len(err_calls) == 1

    # Deadline guard: recomputes timeout per retry, aborts immediately if expired or below min_remaining_seconds.
    rem_iter = iter([10.0, 9.0, 5.0, 1.0])
    monkeypatch.setattr(qa_worker, 'remaining_seconds', lambda: next(rem_iter))
    seen_timeouts = []

    def timeout_tracking_model(key, prompt, payload, schema, *, timeout, output_tokens):
        seen_timeouts.append(timeout)
        raise TransportError('MODEL_TIMEOUT')

    fast_retry_sleep.clear()
    with pytest.raises(TransportError):
        qa_worker._model_adapter(timeout_tracking_model, cfg)('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite)
    # 1st attempt sees 10.0 -> check remaining 9.0 (>1.5) -> retry -> 2nd attempt sees 5.0 -> check remaining 1.0 (<=1.5) -> stop!
    assert seen_timeouts == [10.0, 5.0]
    assert len(fast_retry_sleep) == 1

    monkeypatch.setattr(qa_worker, 'remaining_seconds', lambda: 0.0)
    expired_calls = []
    with pytest.raises(ExecutionError) as expired:
        qa_worker._model_adapter(
            lambda *a, **kw: expired_calls.append(1), cfg,
        )('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite)
    assert expired.value.code == 'MODEL_TIMEOUT'
    assert expired_calls == []


def test_turns_call_retries_invalid_output_and_validation_error_with_deadline_guard_and_no_multiplication(
    tmp_path, fast_retry_sleep, caplog,
):
    dsn = f'sqlite:///{(tmp_path / "turns_retry.sqlite").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        # 1. ExecutionError('MODEL_INVALID_OUTPUT') x2 -> 3rd attempt succeeds (outside turn deadline, remaining=None).
        calls = []

        def flaky_invalid(operation, payload, schema):
            calls.append(operation)
            if len(calls) <= 2:
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return {'query': '客舱安全检查'}

        turns = Turns(store, knowledge=StubKnowledge(), model=flaky_invalid)
        with caplog.at_level(logging.WARNING, logger='preflight_ai.modules.qa.turns'):
            res = turns._call('rewrite', {'question': '绝密航班CZ8888怎么处理', 'history': []}, qa_turns._Rewrite, 'RETRIEVAL_FAILED')
        assert res.query == '客舱安全检查'
        assert len(calls) == 3
        retry_logs = [rec.message for rec in caplog.records if 'qa_model_invalid_output_retry' in rec.message]
        assert len(retry_logs) == 2
        assert all('CZ8888' not in msg and '绝密' not in msg for msg in retry_logs)

        # 2. Pydantic ValidationError x3 -> 4th attempt succeeds (default model_retries=3 => 1 + 3 attempts).
        val_calls = []

        def flaky_schema(operation, payload, schema):
            val_calls.append(operation)
            if len(val_calls) <= 3:
                return {'paragraphs': 'not-a-list', '绝密敏感字段': 'CZ7777'}
            return {'paragraphs': [], 'uncovered': []}

        caplog.clear()
        fast_retry_sleep.clear()
        turns_val = Turns(store, knowledge=StubKnowledge(), model=flaky_schema)
        with caplog.at_level(logging.WARNING, logger='preflight_ai.modules.qa.turns'):
            ans = turns_val._call('answer', {'question': '绝密问题', 'history': [], 'evidence': []}, qa_turns._Answer, 'GENERATION_FAILED')
        assert ans.paragraphs == []
        assert len(val_calls) == 4
        assert len(fast_retry_sleep) == 3
        val_logs = [rec.message for rec in caplog.records if 'qa_model_invalid_output_retry' in rec.message]
        assert len(val_logs) == 3
        assert all('CZ7777' not in msg and '绝密' not in msg for msg in val_logs)

        # 3. Anti-multiplication: _model_adapter(qa_model_retries=3) + Turns(model_retries=3) calls underlying model
        #    at most 4 times (1 + 3), NEVER 4x4=16, on persistent MODEL_INVALID_OUTPUT!
        underlying_calls = []

        def always_invalid_raw(key, prompt, payload, schema, *, timeout, output_tokens):
            underlying_calls.append(key)
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

        cfg = _settings(qa_model_retries=3)
        wrapped = qa_worker._model_adapter(always_invalid_raw, cfg)
        turns_wrapped = Turns(store, knowledge=StubKnowledge(), model=wrapped, model_retries=cfg.qa_model_retries)
        with pytest.raises(qa_turns._TurnFailure) as fail_exc:
            turns_wrapped._call('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite, 'RETRIEVAL_FAILED')
        assert fail_exc.value.code == 'RETRIEVAL_FAILED'
        assert len(underlying_calls) == 4

        # 4. Deadline guard: remaining <= 2.0s stops retrying after the first ValidationError.
        tight_calls = []

        def always_bad_schema(operation, payload, schema):
            tight_calls.append(operation)
            return {'bad': True}

        turns_tight = Turns(store, knowledge=StubKnowledge(), model=always_bad_schema, model_retries=3)
        fast_retry_sleep.clear()
        with qa_turns._turn_deadline(1.5):
            with pytest.raises(qa_turns._TurnFailure):
                turns_tight._call('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite, 'RETRIEVAL_FAILED')
        assert len(tight_calls) == 1
        assert fast_retry_sleep == []

        # 5. model_retries=0 disables format retries explicitly.
        zero_calls = []
        turns_zero = Turns(store, knowledge=StubKnowledge(), model=lambda *a: (zero_calls.append(1) or {'bad': 1}), model_retries=0)
        with pytest.raises(qa_turns._TurnFailure):
            turns_zero._call('rewrite', {'question': 'q', 'history': []}, qa_turns._Rewrite, 'RETRIEVAL_FAILED')
        assert len(zero_calls) == 1
    finally:
        store.close()


def test_turns_answer_source_validation_failure_self_heals_and_respects_deadline(
    tmp_path, fast_retry_sleep, caplog,
):
    dsn = f'sqlite:///{(tmp_path / "source_heal.sqlite").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        # 1. Self-heals on repair attempt #2 (initial + 2 repairs = 3 total calls), with feedback only on repairs.
        seen_payloads = []

        def healing_model(operation, payload, schema):
            assert operation == 'answer'
            seen_payloads.append(dict(payload))
            attempt = len(seen_payloads)
            if attempt == 1:
                return schema(paragraphs=[{
                    'text': '进入演示记录页即可查看。',
                    'citations': [{'chunk_id': 'chunk-01', 'quote': '完全虚构的句子内容。'}],
                }], uncovered=[])
            if attempt == 2:
                return schema(paragraphs=[{
                    'text': '进入演示记录页即可查看。',
                    'citations': [{'chunk_id': 'chunk-nonexistent', 'quote': '进入演示记录页即可查看。'}],
                }], uncovered=[])
            return schema(paragraphs=[{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
            }], uncovered=[])

        turns = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=healing_model)
        turns.refresh_faq(snapshot())
        turns.submit(ask('heal-1', '怎么查看演示记录？'))
        with caplog.at_level(logging.WARNING, logger='preflight_ai.modules.qa.turns'):
            assert turns.once() is True
        events = turns.events(SESSION, 'heal-1')
        done = events[-1][1]
        assert done['status'] == 'supported'
        assert done['answer'] == '进入演示记录页即可查看。[1]'
        assert len(seen_payloads) == 3
        assert 'validation_feedback' not in seen_payloads[0]
        assert 'validation_feedback' in seen_payloads[1]
        assert 'validation_feedback' in seen_payloads[2]
        assert len(fast_retry_sleep) == 2
        assert sum('qa_source_validation_retry' in rec.message for rec in caplog.records) == 2

        # 2. Exhausts 2 repair retries (total 3 calls) -> fails cleanly with SOURCE_VALIDATION_FAILED.
        exhaust_calls = []

        def always_ungrounded(operation, payload, schema):
            exhaust_calls.append(operation)
            return schema(paragraphs=[{
                'text': '编造答案。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '与原文无关的虚构内容。'}],
            }], uncovered=[])

        fast_retry_sleep.clear()
        turns_fail = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=always_ungrounded)
        turns_fail.submit(ask('heal-2', '怎么查看演示记录？'))
        assert turns_fail.once() is True
        fail_events = turns_fail.events(SESSION, 'heal-2')
        assert fail_events[-1][1]['status'] == 'failed'
        assert fail_events[-1][1]['error']['code'] == 'SOURCE_VALIDATION_FAILED'
        assert len(exhaust_calls) == 3
        assert len(fast_retry_sleep) == 2

        # 3. Deadline guard: when turn_timeout_seconds < 4.0s, skips source-validation repair retries immediately.
        tight_calls = []

        def tight_ungrounded(operation, payload, schema):
            tight_calls.append(operation)
            return schema(paragraphs=[{
                'text': '编造答案。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '与原文无关的虚构内容。'}],
            }], uncovered=[])

        fast_retry_sleep.clear()
        turns_tight = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=tight_ungrounded,
                            turn_timeout_seconds=3.0)
        turns_tight.submit(ask('heal-3', '怎么查看演示记录？'))
        assert turns_tight.once() is True
        tight_events = turns_tight.events(SESSION, 'heal-3')
        assert tight_events[-1][1]['error']['code'] == 'SOURCE_VALIDATION_FAILED'
        assert len(tight_calls) == 1
        assert fast_retry_sleep == []

        # 4. Round-2 supplementary search also self-heals on SOURCE_VALIDATION_FAILED.
        r2_calls = []

        class TwoRoundKnowledge(StubKnowledge):
            def __init__(self):
                super().__init__(['v1'], [EVIDENCE])
                self.n = 0

            def search(self, scope, query):
                self.n += 1
                if self.n == 1:
                    return [EVIDENCE]
                return [dict(EVIDENCE, chunk_id='chunk-02', quote='演示记录支持导出功能。')]

        def round2_heal_model(operation, payload, schema):
            r2_calls.append(dict(payload))
            if len(r2_calls) == 1:
                return schema(
                    paragraphs=[{
                        'text': '进入演示记录页即可查看。',
                        'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
                    }],
                    uncovered=['能否导出'],
                    search_query='演示记录 导出',
                )
            if len(r2_calls) == 2:
                return schema(
                    paragraphs=[{
                        'text': '支持导出。',
                        'citations': [{'chunk_id': 'chunk-02', 'quote': '错误编造引用。'}],
                    }],
                    uncovered=[],
                )
            return schema(
                paragraphs=[{
                    'text': '支持导出。',
                    'citations': [{'chunk_id': 'chunk-02', 'quote': '演示记录支持导出功能。'}],
                }],
                uncovered=[],
            )

        fast_retry_sleep.clear()
        turns_r2 = Turns(store, knowledge=TwoRoundKnowledge(), model=round2_heal_model)
        turns_r2.submit(ask('heal-4', '演示记录如何查看，能否导出？'))
        assert turns_r2.once() is True
        r2_done = turns_r2.events(SESSION, 'heal-4')[-1][1]
        assert r2_done['status'] == 'supported'
        assert r2_done['answer'] == '支持导出。[1]'
        assert len(r2_calls) == 3
        assert 'validation_feedback' in r2_calls[2]
    finally:
        store.close()


def test_embeddings_retry_transient_skip_4xx_custom_ca_and_degrade_to_lexical(
    tmp_path, fast_retry_sleep, monkeypatch,
):
    # 1. Verify custom CA precedence: qa_embedding_ca_file > qa_provider_ca_file > default True.
    created_ca_files = []
    client_verifies = []
    fake_ctx = ssl.create_default_context()
    real_httpx_client = httpx.Client

    def spy_ssl_ctx(*, cafile=None):
        created_ca_files.append(cafile)
        return fake_ctx

    class SpyClient(real_httpx_client):
        def __init__(self, *args, **kwargs):
            client_verifies.append(kwargs.get('verify'))
            super().__init__(transport=httpx.MockTransport(lambda req: httpx.Response(200)), trust_env=False)

    monkeypatch.setattr(qa_embedding.ssl, 'create_default_context', spy_ssl_ctx)
    monkeypatch.setattr(qa_embedding.httpx, 'Client', SpyClient)

    emb1, _ = qa_worker._embeddings(_settings(
        qa_embedding_base_url='https://embed.example/v1',
        qa_embedding_name='emb-m',
        qa_embedding_api_key='k',
        qa_provider_ca_file='/ca/provider.pem',
        qa_embedding_ca_file='/ca/embed.pem',
    ))
    emb1.close()
    emb2, _ = qa_worker._embeddings(_settings(
        qa_embedding_base_url='https://embed.example/v1',
        qa_embedding_name='emb-m',
        qa_embedding_api_key='k',
        qa_provider_ca_file='/ca/provider.pem',
    ))
    emb2.close()
    emb3, _ = qa_worker._embeddings(_settings(
        qa_embedding_base_url='https://embed.example/v1',
        qa_embedding_name='emb-m',
        qa_embedding_api_key='k',
    ))
    emb3.close()
    assert created_ca_files == ['/ca/embed.pem', '/ca/provider.pem']
    assert client_verifies == [fake_ctx, fake_ctx, True]

    # 2. Transient 502 + 429 (Retry-After) -> succeeds on 3rd attempt; 401 -> 0 retries; continuous 503 -> lexical fallback.
    monkeypatch.setattr(qa_embedding.ssl, 'create_default_context', ssl.create_default_context)

    def make_embed_with_outcomes(outcomes, *, retries=3):
        seen = []

        def handler(request):
            seen.append(request)
            outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        transport = httpx.MockTransport(handler)

        class MockedClient(real_httpx_client):
            def __init__(self, *args, **kwargs):
                super().__init__(transport=transport, trust_env=False)

        monkeypatch.setattr(qa_embedding.httpx, 'Client', MockedClient)
        cfg = _settings(
            qa_embedding_base_url='https://embed.example/v1',
            qa_embedding_name='emb-m',
            qa_embedding_api_key='k',
            qa_embedding_dimensions=2,
            qa_embedding_retries=retries,
        )
        embed_fn, emb_id = qa_worker._embeddings(cfg)
        return embed_fn, emb_id, seen

    ok_resp = httpx.Response(200, json={
        'object': 'list', 'model': 'emb-m',
        'data': [{'object': 'embedding', 'index': 0, 'embedding': [0.6, 0.8]}],
        'usage': {'prompt_tokens': 1, 'total_tokens': 1},
    })

    # Transient HTTP 502 -> 429 with Retry-After -> 200.
    fast_retry_sleep.clear()
    embed_ok, _, seen_ok = make_embed_with_outcomes([
        httpx.Response(502, json={'error': {'message': 'bad gateway'}}),
        httpx.Response(429, headers={'Retry-After': '0.2'}, json={'error': {'message': 'rate limit'}}),
        ok_resp,
    ])
    try:
        assert embed_ok(['客舱安全']) == [[0.6, 0.8]]
        assert len(seen_ok) == 3
        assert len(fast_retry_sleep) == 2
        assert fast_retry_sleep[1] == pytest.approx(0.2)
    finally:
        embed_ok.close()

    # Transient ConnectError -> succeeds on 2nd attempt.
    fast_retry_sleep.clear()
    embed_conn, _, seen_conn = make_embed_with_outcomes([httpx.ConnectError('reset'), ok_resp])
    try:
        assert embed_conn(['客舱安全']) == [[0.6, 0.8]]
        assert len(seen_conn) == 2
        assert len(fast_retry_sleep) == 1
    finally:
        embed_conn.close()

    # Deterministic 401 and 400 -> 0 retries!
    for status_code in (400, 401):
        fast_retry_sleep.clear()
        embed_4xx, _, seen_4xx = make_embed_with_outcomes([
            httpx.Response(status_code, json={'error': {'message': 'bad request'}}),
        ])
        try:
            with pytest.raises(EmbeddingError):
                embed_4xx(['客舱安全'])
            assert len(seen_4xx) == 1
            assert fast_retry_sleep == []
        finally:
            embed_4xx.close()

    # Exhausted 503 retries (4 calls total) -> Knowledge.search gracefully degrades to lexical hits.
    store = IndexStore(f'sqlite:///{(tmp_path / "emb_degrade.sqlite").as_posix()}', initialize=True)
    provider = StubDocProvider()
    fast_retry_sleep.clear()
    embed_503, emb_id, seen_503 = make_embed_with_outcomes([
        httpx.Response(503, json={'error': {'message': 'down'}}),
    ], retries=3)
    try:
        qa = Knowledge(store, provider=provider, parser=parse, embed=lambda texts: [[1.0, 0.0]] * len(texts), embedding_id=emb_id)
        qa.submit('guide', 'v1', provider.publish('release checklist\noxygen mask'))
        assert qa.once() is True
        scope = qa.snapshot()
        qa.embed = embed_503
        hits = qa.search(scope, 'checklist')
        assert [h['quote'] for h in hits] == ['release checklist']
        assert len(seen_503) == 4
        assert len(fast_retry_sleep) == 3
    finally:
        embed_503.close()
        store.close()


def test_reranker_retry_transient_skip_4xx_custom_ca_and_degrade_to_rrf(
    tmp_path, fast_retry_sleep, monkeypatch,
):
    # 1. Custom CA precedence via _reranker(settings) -> Reranker(..., ca_file=..., max_retries=...).
    created_ca_files = []
    client_verifies = []
    fake_ctx = ssl.create_default_context()
    real_httpx_client = httpx.Client

    def spy_ssl_ctx(*, cafile=None):
        created_ca_files.append(cafile)
        return fake_ctx

    class SpyRerankClient(real_httpx_client):
        def __init__(self, *args, **kwargs):
            client_verifies.append(kwargs.get('verify'))
            super().__init__(transport=httpx.MockTransport(lambda req: httpx.Response(200)), trust_env=False)

    monkeypatch.setattr(qa_rerank.ssl, 'create_default_context', spy_ssl_ctx)
    monkeypatch.setattr(qa_rerank.httpx, 'Client', SpyRerankClient)

    r1 = qa_worker._reranker(_settings(
        qa_rerank_base_url='https://rerank.example/v1',
        qa_rerank_name='rr-m',
        qa_rerank_api_key='rk',
        qa_provider_ca_file='/ca/provider.pem',
        qa_rerank_ca_file='/ca/rerank.pem',
        qa_rerank_retries=2,
    ))
    assert r1.max_retries == 2
    r1.close()
    r2 = qa_worker._reranker(_settings(
        qa_rerank_base_url='https://rerank.example/v1',
        qa_rerank_name='rr-m',
        qa_rerank_api_key='rk',
        qa_provider_ca_file='/ca/provider.pem',
    ))
    assert r2.max_retries == 3
    r2.close()
    assert created_ca_files == ['/ca/rerank.pem', '/ca/provider.pem']
    assert client_verifies == [fake_ctx, fake_ctx]

    monkeypatch.setattr(qa_rerank.ssl, 'create_default_context', ssl.create_default_context)
    monkeypatch.setattr(qa_rerank.httpx, 'Client', real_httpx_client)

    # 2. Transient 503 -> ReadTimeout -> 429 (Retry-After) -> 200 succeeds on 4th attempt (3 retries).
    outcomes = [
        httpx.Response(503),
        httpx.ReadTimeout('slow'),
        httpx.Response(429, headers={'Retry-After': '0.15'}),
        httpx.Response(200, json={'results': [
            {'index': 0, 'relevance_score': 0.2},
            {'index': 1, 'relevance_score': 0.9},
        ]}),
    ]
    seen = []

    def handler(request):
        seen.append(request)
        item = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(item, Exception):
            raise item
        return item

    fast_retry_sleep.clear()
    reranker = Reranker('https://rerank.example/v1', 'rr-m', 'rk', timeout=5,
                        transport=httpx.MockTransport(handler), max_retries=3)
    try:
        assert reranker('q', ['doc1', 'doc2']) == [0.2, 0.9]
        assert len(seen) == 4
        assert len(fast_retry_sleep) == 3
        assert fast_retry_sleep[2] == pytest.approx(0.15)
    finally:
        reranker.close()

    # 3. Deterministic 400 / 401 / 403 / malformed JSON -> 0 retries!
    for resp in (
        httpx.Response(400),
        httpx.Response(401),
        httpx.Response(403),
        httpx.Response(200, content=b'not-json'),
    ):
        seen_bad = []
        fast_retry_sleep.clear()
        bad_rr = Reranker(
            'https://rerank.example/v1', 'rr-m', 'rk', timeout=5,
            transport=httpx.MockTransport(lambda req, _r=resp: (seen_bad.append(req) or _r)),
            max_retries=3,
        )
        try:
            with pytest.raises(RerankError):
                bad_rr('q', ['a', 'b'])
            assert len(seen_bad) == 1
            assert fast_retry_sleep == []
        finally:
            bad_rr.close()

    # 4. Continuous 502 exhausts 3 retries (4 attempts) and Knowledge.search degrades cleanly to RRF order.
    store = IndexStore(f'sqlite:///{(tmp_path / "rr_degrade.sqlite").as_posix()}', initialize=True)
    provider = StubDocProvider()
    seen_502 = []
    fast_retry_sleep.clear()
    down_rr = Reranker(
        'https://rerank.example/v1', 'rr-m', 'rk', timeout=5,
        transport=httpx.MockTransport(lambda req: (seen_502.append(req) or httpx.Response(502))),
        max_retries=3,
    )
    try:
        base_qa = Knowledge(store, provider=provider, parser=parse)
        base_qa.submit('guide', 'v1', provider.publish('checklist alpha\nchecklist beta'))
        assert base_qa.once() is True
        scope = base_qa.snapshot()
        baseline = base_qa.search(scope, 'checklist')

        rr_qa = Knowledge(store, provider=provider, parser=parse, rerank=down_rr)
        assert rr_qa.search(scope, 'checklist') == baseline
        assert len(seen_502) == 4
        assert len(fast_retry_sleep) == 3
    finally:
        down_rr.close()
        store.close()

    # 5. QA turn deadline enforcement: expired budget makes 0 HTTP calls; tight budget clamps timeout and halts retries.
    seen_timeouts = []

    def timeout_capture_handler(request):
        seen_timeouts.append(request.extensions.get('timeout'))
        return httpx.Response(503)

    fast_retry_sleep.clear()
    rr_dl = Reranker(
        'https://rerank.example/v1', 'rr-m', 'rk', timeout=10.0,
        transport=httpx.MockTransport(timeout_capture_handler), max_retries=3,
    )
    try:
        # Expired deadline -> 0 HTTP calls, immediate RerankError.
        with qa_turns._turn_deadline(0.0):
            with pytest.raises(RerankError):
                rr_dl('q', ['a', 'b'])
        assert seen_timeouts == []
        assert fast_retry_sleep == []

        # Remaining 0.3s (<= min_remaining_seconds=0.5) -> 1 call with clamped timeout <= 0.3s, 0 retries.
        monkeypatch.setattr(qa_turns, 'remaining_seconds', lambda: 0.3)
        with pytest.raises(RerankError):
            rr_dl('q', ['a', 'b'])
        assert len(seen_timeouts) == 1
        assert seen_timeouts[0]['read'] == pytest.approx(0.3)
        assert fast_retry_sleep == []
    finally:
        rr_dl.close()

    # Same deadline enforcement on _embeddings(): expired -> 0 HTTP calls; tight -> clamped timeout & 0 retries.
    emb_timeouts = []
    real_client_cls = httpx.Client

    class TimeoutSpyClient(real_client_cls):
        def __init__(self, *args, **kwargs):
            def _h(req):
                emb_timeouts.append(req.extensions.get('timeout'))
                return httpx.Response(503, json={'error': {'message': 'busy'}})
            super().__init__(transport=httpx.MockTransport(_h), trust_env=False)

    monkeypatch.setattr(qa_embedding.httpx, 'Client', TimeoutSpyClient)
    emb_dl, _ = qa_worker._embeddings(_settings(
        qa_embedding_base_url='https://embed.example/v1',
        qa_embedding_name='emb-m',
        qa_embedding_api_key='k',
        qa_embedding_timeout_seconds=15.0,
        qa_embedding_retries=3,
    ))
    try:
        monkeypatch.setattr(qa_worker, 'remaining_seconds', lambda: 0.0)
        fast_retry_sleep.clear()
        with pytest.raises(TimeoutError, match='embedding deadline exceeded'):
            emb_dl(['客舱安全'])
        assert emb_timeouts == []
        assert fast_retry_sleep == []

        monkeypatch.setattr(qa_worker, 'remaining_seconds', lambda: 0.3)
        with pytest.raises(EmbeddingError):
            emb_dl(['客舱安全'])
        assert len(emb_timeouts) == 1
        assert emb_timeouts[0]['read'] == pytest.approx(0.3)
        assert fast_retry_sleep == []
    finally:
        emb_dl.close()


def test_qa_provider_file_short_retries_transient_skips_4xx_and_digest_and_respects_deadline(
    fast_retry_sleep, monkeypatch,
):
    # 1. Transient ConnectError -> 503 -> 200 succeeds on 3rd attempt (2 short retries).
    outcomes = [httpx.ConnectError('blip'), httpx.Response(503), httpx.Response(200, content=b'ok-pdf')]
    seen = []

    def handler(request):
        seen.append(request)
        item = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(item, Exception):
            raise item
        return item

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(_settings(qa_file_timeout_seconds=30.0), client=client)
        assert provider.file('https://files.example/manual.pdf') == b'ok-pdf'
    assert len(seen) == 3
    assert len(fast_retry_sleep) == 2

    # 2. Persistent 503 exhausts 2 short retries (3 attempts total) and still raises ProviderUnavailable.
    seen_503 = []
    fast_retry_sleep.clear()
    with httpx.Client(transport=httpx.MockTransport(lambda req: (seen_503.append(req) or httpx.Response(503)))) as client:
        provider = QaProvider(_settings(qa_file_timeout_seconds=30.0), client=client)
        with pytest.raises(ProviderUnavailable):
            provider.file('https://files.example/manual.pdf')
    assert len(seen_503) == 3
    assert len(fast_retry_sleep) == 2

    # 3. Deterministic 404 / 403 and digest mismatch -> 0 retries!
    for resp, digest in (
        (httpx.Response(404), None),
        (httpx.Response(403), None),
        (httpx.Response(200, content=b'actual'), '0' * 64),
    ):
        seen_det = []
        fast_retry_sleep.clear()
        with httpx.Client(transport=httpx.MockTransport(lambda req, _r=resp: (seen_det.append(req) or _r))) as client:
            provider = QaProvider(_settings(qa_file_timeout_seconds=30.0), client=client)
            with pytest.raises(ProviderError) as exc_info:
                provider.file('https://files.example/manual.pdf', digest=digest)
            assert not isinstance(exc_info.value, ProviderUnavailable)
        assert len(seen_det) == 1
        assert fast_retry_sleep == []

    # 4. Deadline guard: if remaining <= 0.5s after 1st failure, stops immediately without retrying.
    clock = [100.0]
    monkeypatch.setattr(qa_provider, 'monotonic', lambda: clock[0])
    seen_dl = []
    fast_retry_sleep.clear()

    def slow_fail(request):
        seen_dl.append(request)
        clock[0] += 9.8  # leaves 0.2s <= 0.5s min_remaining_seconds
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(slow_fail)) as client:
        provider = QaProvider(_settings(qa_file_timeout_seconds=10.0), client=client)
        with pytest.raises(ProviderUnavailable):
            provider.file('https://files.example/manual.pdf')
    assert len(seen_dl) == 1
    assert fast_retry_sleep == []


def test_knowledge_backfill_one_embedding_cas_cooldown_and_recovery(tmp_path, monkeypatch, caplog):
    dsn = f'sqlite:///{(tmp_path / "backfill.sqlite").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = StubDocProvider()
    clock = [1000.0]
    monkeypatch.setattr(qa_knowledge, 'monotonic', lambda: clock[0])

    try:
        # Index 3 documents in lexical-only mode.
        lexical = Knowledge(store, provider=provider, parser=parse)
        assert lexical.backfill_one_embedding() is False
        for doc_id, body in (
            ('doc-a', 'alpha safety rule'),
            ('doc-b', 'beta safety rule\nbeta second line'),
            ('doc-c', 'gamma safety rule'),
        ):
            lexical.submit(doc_id, 'v1', provider.publish(body))
            assert lexical.once() is True
        assert store.embedding_backlog_count('emb-v1') == 3

        embed_calls = []
        fail_alpha = [True]

        def flaky_embed(texts):
            embed_calls.append(list(texts))
            if fail_alpha[0] and any('alpha' in t for t in texts):
                raise RuntimeError('transient embedding error')
            return [[1.0, 0.0] for _ in texts]

        qa = Knowledge(store, provider=provider, parser=parse, embed=flaky_embed, embedding_id='emb-v1')

        # 1. doc-a fails -> returns False, enters 300s cooldown, logs warning.
        with caplog.at_level(logging.INFO, logger='preflight_ai.modules.qa.knowledge'):
            assert qa.backfill_one_embedding() is False
        assert ('doc-a', 1) in qa._embed_backfill_cooldowns
        assert qa._embed_backfill_cooldowns[('doc-a', 1)] == pytest.approx(1300.0)
        assert any('qa_embedding_backfill_failed' in rec.message for rec in caplog.records)

        # 2. Next call skips doc-a (in cooldown) and embeds doc-b -> returns True!
        caplog.clear()
        with caplog.at_level(logging.INFO, logger='preflight_ai.modules.qa.knowledge'):
            assert qa.backfill_one_embedding() is True
        assert store.embedding_backlog_count('emb-v1') == 2
        assert any('qa_embedding_backfill_done document_id=doc-b version=v1 chunks=2' in rec.message for rec in caplog.records)

        # 3. CAS conflict on doc-c (another worker beats us to set_embeddings) -> returns False cleanly without crashing.
        orig_set = store.set_embeddings

        def racing_set(document_id, version, previous, embedding_id, vectors):
            if document_id == 'doc-c':
                # Simulate another worker committing doc-c before our CAS write.
                assert orig_set(document_id, version, previous, embedding_id, vectors) is True
                return orig_set(document_id, version, previous, embedding_id, vectors)
            return orig_set(document_id, version, previous, embedding_id, vectors)

        monkeypatch.setattr(store, 'set_embeddings', racing_set)
        assert qa.backfill_one_embedding() is False
        assert store.embedding_backlog_count('emb-v1') == 1  # only doc-a remains!
        monkeypatch.setattr(store, 'set_embeddings', orig_set)

        # 4. While doc-a is still in cooldown, backfill_one_embedding returns False with ZERO embed calls.
        before_calls = len(embed_calls)
        assert qa.backfill_one_embedding() is False
        assert len(embed_calls) == before_calls

        # 5. Advance clock past 300s cooldown and let doc-a recover -> returns True, backlog hits 0!
        clock[0] += 301.0
        fail_alpha[0] = False
        assert qa.backfill_one_embedding() is True
        assert ('doc-a', 1) not in qa._embed_backfill_cooldowns
        assert store.embedding_backlog_count('emb-v1') == 0
        assert qa.backfill_one_embedding() is False

        # 6. Multi-batch document interrupted via stop Event stops between batches without entering cooldown.
        big_lines = '\n'.join(f'batch safety chunk line {i}' for i in range(160))
        lexical.submit('doc-big', 'v1', provider.publish(big_lines))
        assert lexical.once() is True
        assert store.embedding_backlog_count('emb-v1') == 1

        stop_ev = Event()
        batch_calls = []

        def interruptible_embed(texts):
            batch_calls.append(len(texts))
            stop_ev.set()
            return [[1.0, 0.0] for _ in texts]

        qa_stop = Knowledge(
            store, provider=provider, parser=parse,
            embed=interruptible_embed, embedding_id='emb-v1', lease_seconds=10,
        )
        assert qa_stop.backfill_one_embedding(stop=stop_ev) is False
        # 160 chunks = 5 batches of 32; stopping after batch 1 must abort before embedding all 5 batches.
        assert len(batch_calls) == 1
        assert ('doc-big', 1) not in qa_stop._embed_backfill_cooldowns
        assert store.embedding_backlog_count('emb-v1') == 1
    finally:
        store.close()


def test_qa_worker_serve_mounts_embed_backfill_thread_and_stops_cleanly(tmp_path):
    # 1. Dispatcher thread check: embed_backfill is mounted ONLY when embed & backfill_one_embedding exist.
    recorded_threads = []
    real_thread = qa_worker.Thread

    class RecordingThread:
        def __init__(self, *, target, args=(), name='', daemon=True):
            recorded_threads.append(name)
            self._target = target
            self._args = args

        def start(self):
            self._target(*self._args)

        def join(self, timeout=None):
            return None

    stop = Event()
    stop.set()
    turns_stub = SimpleNamespace(once=lambda: False)
    with patch.object(qa_worker, 'Thread', RecordingThread):
        # Without embed -> no embed_backfill thread.
        qa_worker.serve(
            stop,
            turns=turns_stub,
            knowledge=SimpleNamespace(once=lambda: False, notify_once=lambda: False, embed=None, backfill_one_embedding=lambda: False),
            poll_seconds=0.1,
            turn_threads=1,
        )
        assert 'qa-embed-backfill' not in recorded_threads

        # Stub without embed attribute -> no embed_backfill thread (backward compatible).
        recorded_threads.clear()
        qa_worker.serve(
            stop,
            turns=turns_stub,
            knowledge=SimpleNamespace(once=lambda: False, notify_once=lambda: False),
            poll_seconds=0.1,
            turn_threads=1,
        )
        assert 'qa-embed-backfill' not in recorded_threads

        # With embed & backfill_one_embedding -> mounts exactly 1 embed_backfill thread alongside 3 single dispatchers.
        recorded_threads.clear()
        qa_worker.serve(
            stop,
            turns=turns_stub,
            knowledge=SimpleNamespace(once=lambda: False, notify_once=lambda: False, embed=lambda t: [[1.0]], backfill_one_embedding=lambda: False),
            poll_seconds=0.1,
            turn_threads=4,
        )
        assert recorded_threads == [
            'qa-turn-dispatch',
            'qa-index-dispatch',
            'qa-callback-dispatch',
            'qa-embed-backfill',
        ]
    assert real_thread is not None

    # 2. Live multi-thread serve() end-to-end: automatically backfills 2 lexical docs & exits promptly on stop.set().
    dsn = f'sqlite:///{(tmp_path / "serve_backfill.sqlite").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = StubDocProvider()
    try:
        lexical = Knowledge(store, provider=provider, parser=parse)
        for doc_id, text in (('d1', 'cabin checklist one'), ('d2', 'cabin checklist two')):
            lexical.submit(doc_id, 'v1', provider.publish(text))
            assert lexical.once() is True
        assert store.embedding_backlog_count('auto-emb') == 2

        knowledge = Knowledge(
            store,
            provider=provider,
            parser=parse,
            embed=lambda texts: [[1.0, 0.0] for _ in texts],
            embedding_id='auto-emb',
        )
        stop_live = Event()
        with ThreadPoolExecutor(max_workers=1) as runner:
            fut = runner.submit(
                qa_worker.serve,
                stop_live,
                turns=SimpleNamespace(once=lambda: False),
                knowledge=knowledge,
                poll_seconds=0.02,
                turn_threads=1,
            )
            try:
                deadline = monotonic() + 5.0
                while store.embedding_backlog_count('auto-emb') > 0 and monotonic() < deadline:
                    sleep(0.02)
                assert store.embedding_backlog_count('auto-emb') == 0
            finally:
                stop_started = monotonic()
                stop_live.set()
                fut.result(timeout=3.0)
                # Must exit immediately even while embed_backfill is sleeping its 30s idle interval!
                assert monotonic() - stop_started < 2.0
    finally:
        store.close()
