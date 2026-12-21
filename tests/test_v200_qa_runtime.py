"""Comprehensive unit and concurrency tests for v2.0.0 Stage 2C QA Runtime upgrades."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from threading import Barrier, Event, Lock, Thread, current_thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect

from preflight_ai.app import qa_api, qa_services, qa_worker
from preflight_ai.app.qa_api import TurnStreamHub, create_qa_app
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.turns import TurnError, Turns
from preflight_ai.platform import qa_turn_store
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_embedding import EmbeddingClient
from preflight_ai.platform.qa_turn_store import TurnStore, turns as turns_table
from preflight_ai.platform.wakeup import (
    TOPIC_QA_TURN_EVENT,
    TOPIC_QA_WORK,
    WakeupBus,
    allocate_wakeup_env,
    notify_wakeup,
)
from test_qa_turns import EVIDENCE, FAQ, SESSION, Knowledge as StubKnowledge, ask, no_model, snapshot


# ---------------------------------------------------------------------------
# 1. qa_services: zero heavy imports, shared engine, 300s schema cache
# ---------------------------------------------------------------------------

def test_qa_services_and_qa_api_import_zero_heavy_libraries():
    code = (
        "import json, sys\n"
        "import preflight_ai.app.qa_services\n"
        "import preflight_ai.app.qa_api\n"
        "forbidden = [\n"
        "    'fitz', 'pymupdf', 'jieba',\n"
        "    'preflight_ai.platform.qa_docreader',\n"
        "    'preflight_ai.platform.qa_embedding',\n"
        "    'preflight_ai.platform.qa_rerank',\n"
        "    'preflight_ai.app.qa_worker',\n"
        "    'preflight_ai.modules.qa.knowledge',\n"
        "]\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    loaded = json.loads(proc.stdout.strip())
    assert loaded == [], f'heavy modules unexpectedly imported by qa_services/qa_api: {loaded}'


def test_qa_services_api_services_engine_sharing_and_300s_schema_cache(tmp_path):
    db_url = f'sqlite:///{(tmp_path / "svc.db").as_posix()}'
    ext_engine = create_engine(db_url, hide_parameters=True)
    settings = Settings(
        _env_file=None,
        qa_database_url=db_url,
        qa_service_token='svc-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
        qa_retrieval_top_k=7,
    )
    checks = []

    def counting_checker(engine, *, require_initialized=False):
        checks.append((engine is ext_engine, require_initialized))

    turns, sync_svc, close_all = qa_services.create_api_services(
        settings,
        engine=ext_engine,
        schema_checker=counting_checker,
    )
    try:
        assert turns.store.engine is ext_engine
        assert sync_svc.retrieval_top_k == 7
        assert qa_services.SCHEMA_RECHECK_SECONDS == 300.0
        # Calling check_new_work repeatedly within 300s executes the checker only once.
        turns.check_new_work()
        turns.check_new_work()
        turns.check_new_work()
        assert len(checks) == 1
        assert checks[0] == (True, True)
        # Explicit invalidation forces an immediate recheck on next call.
        turns.check_new_work.invalidate()
        turns.check_new_work()
        assert len(checks) == 2
    finally:
        close_all()

    # External engine was NOT disposed by TurnStore.close() because TurnStore didn't own it.
    with ext_engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT 1').scalar() == 1
    ext_engine.dispose()

    # Two TurnStores with the same MySQL DSN and role share ONE pooled engine via shared_server_engine.
    dsn = 'mysql://u:p@127.0.0.1:3306/preflight_shared_v200'
    s1 = TurnStore(dsn, role='api')
    s2 = TurnStore(dsn, role='api')
    try:
        assert s1.engine is s2.engine
        s1.close()
        # Double close must be a safe no-op and not prematurely dispose s2's shared engine.
        s1.close()
    finally:
        s2.close()


# ---------------------------------------------------------------------------
# 2. TurnStore: drop duplicate index, filesort-free claim, FAQ cache, events_batch, UDP wakeup
# ---------------------------------------------------------------------------

def test_turn_store_drops_redundant_index_and_claim_has_no_filesort_expression():
    index_names = {idx.name for idx in turns_table.indexes}
    assert 'ix_qa_turns_queue' not in index_names
    assert 'IDX_AI_QA_TURN_POS' in index_names

    # Verify TurnStore.claim() compiles cleanly on MySQL without `(deadline > now)` expression ordering.
    captured_sql = []
    store = TurnStore('mysql://u:p@127.0.0.1:3306/preflight_claim_test')
    try:
        class FakeConn:
            dialect = mysql_dialect.dialect()

            def scalar(self, stmt, *a, **kw):
                return 1700000000.0

            def execute(self, stmt, *a, **kw):
                captured_sql.append(str(stmt.compile(dialect=mysql_dialect.dialect())))
                return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: None))

        from contextlib import contextmanager

        @contextmanager
        def fake_tx():
            yield FakeConn()

        store._transaction = fake_tx
        assert store.claim(30.0, qa_turns._timeout) is None
    finally:
        store.close()

    assert len(captured_sql) == 1
    sql = captured_sql[0]
    assert 'ORDER BY icc_ai_qa_turn.deadline' in sql
    assert 'deadline >' not in sql
    assert 'icc_ai_qa_turn.lease_until IS NULL OR icc_ai_qa_turn.lease_until <=' in sql
    assert 'FOR UPDATE SKIP LOCKED' in sql


def test_turn_store_inputs_uses_faq_cache_and_events_batch_is_single_narrow_query(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "batch.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        turns = Turns(store, knowledge=StubKnowledge(scope=[['d1', 1, 'a.txt']]), model=no_model)
        turns.refresh_faq(snapshot(FAQ))

        # Submit 5 turns across distinct sessions.
        keys = []
        for i in range(5):
            sid = f'c2dabdf0-42fb-4e77-8edf-31100da5d80{i}'
            rid = f'req-{i}'
            turns.submit(ask(rid, FAQ['question'], session_id=sid))
            keys.append((sid, rid))

        # Claim 2 turns; first inputs() warms cache, second inputs() executes ZERO qa_faq_snapshots queries.
        c1 = store.claim(30.0, qa_turns._timeout)
        c2 = store.claim(30.0, qa_turns._timeout)
        assert c1 is not None and c2 is not None
        faqs1, hist1 = store.inputs(c1, history_limit=4)
        assert faqs1 == [FAQ] and hist1 == []

        sql_log = []

        def spy(conn, cursor, statement, parameters, context, executemany):
            sql_log.append(statement)

        event.listen(store.engine, 'before_cursor_execute', spy)
        try:
            faqs2, hist2 = store.inputs(c2, history_limit=4)
            assert faqs2 == [FAQ] and hist2 == []
            assert not any('icc_ai_qa_faq_snapshot' in s for s in sql_log)

            # Finish turn 0 so batch contains mixed done + pending rows.
            store.finish(c1, qa_turns._faq_answer(c1['request_id'], FAQ))

            sql_log.clear()
            batch = store.events_batch(keys, qa_turns._timeout)
        finally:
            event.remove(store.engine, 'before_cursor_execute', spy)

        assert len(sql_log) == 1  # Single batched SELECT for all 5 keys!
        assert 'inputs' not in sql_log[0].lower()
        assert 'question' not in sql_log[0].lower()
        assert set(batch.keys()) == set(keys)
        assert batch[keys[0]][0] == 'faq_answered'
        assert batch[keys[0]][1][-1][0] == 'done'
        assert batch[keys[1]][0] is None
        assert batch[keys[1]][1] == [('progress', {'stage': 'faq_match'})]

        # Also verify events_batch compiles cleanly for MySQL and PostgreSQL dialects.
        for dialect_mod in (mysql_dialect, pg_dialect):
            stmt = qa_turn_store.select(
                turns_table.c.session_id, turns_table.c.request_id, turns_table.c.status, turns_table.c.events,
            ).where(qa_turn_store.tuple_(turns_table.c.session_id, turns_table.c.request_id).in_(keys[:2]))
            compiled = str(stmt.compile(dialect=dialect_mod.dialect()))
            assert '(icc_ai_qa_turn.session_id, icc_ai_qa_turn.request_id) IN' in compiled
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. qa_worker: single dispatcher + AdaptivePoll + UDP wakeup + EmbeddingClient/Reranker
# ---------------------------------------------------------------------------

def test_qa_worker_single_dispatcher_udp_wakeup_and_adaptive_backoff(tmp_path, monkeypatch):
    ports_env = allocate_wakeup_env({})
    for k, v in ports_env.items():
        monkeypatch.setenv(k, v)

    dsn = f'sqlite:///{(tmp_path / "udp_worker.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    claim_threads: set[str] = set()
    claim_count = [0]
    orig_claim = store.claim

    def tracked_claim(*args, **kwargs):
        claim_threads.add(current_thread().name)
        claim_count[0] += 1
        return orig_claim(*args, **kwargs)

    monkeypatch.setattr(store, 'claim', tracked_claim)

    try:
        turns = Turns(store, knowledge=StubKnowledge(), model=no_model)
        turns.refresh_faq(snapshot(FAQ))
        idle_knowledge = SimpleNamespace(once=lambda: False, notify_once=lambda: False)
        stop = Event()
        # Use a huge poll_seconds=5.0 so ONLY UDP wakeup can process the turn quickly!
        with ThreadPoolExecutor(max_workers=1) as runner:
            fut = runner.submit(
                qa_worker.serve,
                stop,
                turns=turns,
                knowledge=idle_knowledge,
                poll_seconds=5.0,
                turn_threads=4,
            )
            try:
                # Let dispatcher enter idle wait with only 1 initial poll (not 4 threads!).
                sleep(0.15)
                assert len(claim_threads) == 1
                assert claim_count[0] <= 2

                # Submitting a turn emits TOPIC_QA_WORK UDP wakeup and wakes dispatcher in <1s (vs 5.0s poll)!
                t0 = monotonic()
                turns.submit(ask('udp-1', FAQ['question']))
                deadline = t0 + 2.0
                while monotonic() < deadline:
                    ev = turns.events(SESSION, 'udp-1')
                    if ev and ev[-1][0] == 'done':
                        break
                    sleep(0.01)
                elapsed = monotonic() - t0
                ev = turns.events(SESSION, 'udp-1')
                assert ev[-1][0] == 'done'
                assert ev[-1][1]['status'] == 'faq_answered'
                assert elapsed < 1.5
                assert len(claim_threads) == 1  # Still strictly 1 single claim dispatcher!
            finally:
                stop.set()
                fut.result(timeout=3.0)
        turns.close()
    finally:
        store.close()


def test_qa_worker_embeddings_and_reranker_wiring(monkeypatch):
    # Unconfigured embedding returns (None, 'lexical') with zero network calls.
    empty_settings = Settings(_env_file=None)
    assert qa_worker._embeddings(empty_settings) == (None, 'lexical')
    assert qa_worker._reranker(empty_settings) is None

    # Configured embedding creates native EmbeddingClient with dimensions and query_instruction.
    emb_settings = Settings(
        _env_file=None,
        qa_embedding_base_url='https://api.siliconflow.cn/v1',
        qa_embedding_name='Qwen/Qwen3-Embedding-4B',
        qa_embedding_api_key='synthetic-key',
        qa_embedding_dimensions=1024,
        qa_embedding_query_instruction='Retrieve aviation passages',
    )
    client, emb_id = qa_worker._embeddings(emb_settings)
    try:
        assert isinstance(client, EmbeddingClient)
        assert client.dimensions == 1024
        assert client.query_instruction == 'Retrieve aviation passages'
        assert emb_id == 'https://api.siliconflow.cn/v1|Qwen/Qwen3-Embedding-4B|1024'
    finally:
        client.close()

    # Reranker wiring forwards instruction when supported and stays compatible when not yet supported.
    seen_kwargs = []

    class FutureReranker:
        def __init__(self, base_url, model, api_key, *, timeout, ca_file='', max_retries=3, instruction=''):
            seen_kwargs.append(instruction)

    monkeypatch.setattr(qa_worker, 'Reranker', FutureReranker)
    rr_settings = Settings(
        _env_file=None,
        qa_rerank_base_url='https://api.siliconflow.cn/v1',
        qa_rerank_name='Qwen/Qwen3-Reranker-4B',
        qa_rerank_api_key='synthetic-rkey',
        qa_rerank_instruction='Rank aviation manuals',
    )
    qa_worker._reranker(rr_settings)
    assert seen_kwargs == ['Rank aviation manuals']


# ---------------------------------------------------------------------------
# 4. TurnStreamHub: 10 concurrent SSE streams merged into O(1) events_batch + UDP wakeup
# ---------------------------------------------------------------------------

def test_turn_stream_hub_coalesces_10_concurrent_streams_into_single_events_batch():
    async def _run():
        batch_invocations: list[list[tuple[str, str]]] = []
        done_flag = [False]

        class BatchedStubTurns:
            def events_batch(self, keys):
                batch_invocations.append(list(keys))
                if not done_flag[0]:
                    return {k: (None, [('progress', {'stage': 'faq_match'})]) for k in keys}
                return {
                    k: (
                        'faq_answered',
                        [
                            ('progress', {'stage': 'faq_match'}),
                            ('delta', {'text': f'ans-{k[1]}'}),
                            ('done', {'request_id': k[1], 'status': 'faq_answered', 'answer': f'ans-{k[1]}', 'sources': [], 'uncovered': []}),
                        ],
                    )
                    for k in keys
                }

        ports_env = allocate_wakeup_env({})
        bus = WakeupBus(env=ports_env)
        hub = TurnStreamHub(BatchedStubTurns(), poll_seconds=5.0, wakeup_bus=bus)
        try:
            keys = [(f'sess-{i}', f'req-{i}') for i in range(10)]
            slots = [hub.register(k, immediate=False) for k in keys]
            assert hub.active_streams == 10
            # No immediate redundant DB query on non-immediate registration!
            await asyncio.sleep(0.05)
            assert batch_invocations == []

            # Mark turns complete and send a single UDP wakeup -> ALL 10 streams resolve in 1 events_batch call!
            done_flag[0] = True
            assert notify_wakeup(TOPIC_QA_TURN_EVENT, 'batch', env=ports_env) is True
            await asyncio.gather(*(asyncio.wait_for(s.event.wait(), timeout=2.0) for s in slots))

            assert len(batch_invocations) == 1
            assert set(batch_invocations[0]) == set(keys)
            for s in slots:
                assert s.done is True
                assert s.events[-1][0] == 'done'
                hub.unregister(s)
            assert hub.active_streams == 0
        finally:
            hub.close()
            bus.close()

    asyncio.run(_run())


def test_qa_api_fresh_ask_skips_redundant_immediate_query_and_wakes_via_udp(tmp_path, monkeypatch):
    ports_env = allocate_wakeup_env({})
    for k, v in ports_env.items():
        monkeypatch.setenv(k, v)

    dsn = f'sqlite:///{(tmp_path / "sse_udp.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    settings = Settings(
        _env_file=None,
        qa_database_url=dsn,
        qa_enabled=True,
        qa_service_token='qa-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
        qa_poll_seconds=5.0,  # Long poll proves UDP drives <1s delivery!
    )
    batch_calls = []
    orig_batch = store.events_batch

    def spy_batch(keys, timeout_frame=None):
        batch_calls.append(list(keys))
        return orig_batch(keys, timeout_frame)

    monkeypatch.setattr(store, 'events_batch', spy_batch)
    try:
        turns = Turns(store, knowledge=StubKnowledge(), model=no_model)
        turns.refresh_faq(snapshot(FAQ))
        app = create_qa_app(settings, turns, None)

        # Background worker thread finishes the turn 60ms after it appears (emitting TOPIC_QA_TURN_EVENT UDP).
        def background_finish():
            deadline = monotonic() + 3.0
            while monotonic() < deadline:
                if turns.once():
                    return
                sleep(0.01)

        worker = Thread(target=background_finish, daemon=True)
        worker.start()
        t0 = monotonic()
        try:
            with TestClient(app, headers={'Authorization': 'Bearer qa-tok'}) as client:
                resp = client.post('/ask', json=ask('sse-udp-1', FAQ['question']))
        finally:
            worker.join(timeout=2.0)
            app.state.close_qa_listener()
        elapsed = monotonic() - t0
        assert resp.status_code == 200
        assert elapsed < 2.0  # Woken by UDP, did NOT wait 5.0s!
        assert len(batch_calls) <= 2  # No redundant 1ms empty poll storm!
        frames = [block.splitlines() for block in resp.text.strip().split('\n\n')]
        assert [f[0] for f in frames] == ['event: progress', 'event: delta', 'event: done']
        assert json.loads(frames[-1][1].removeprefix('data: '))['answer'] == FAQ['answer']
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. QA FAQ short-circuit + vector positive recall + shared pool + LLM context + Round-2 guard
# ---------------------------------------------------------------------------

def test_faq_short_circuit_blocks_cross_word_bigrams_and_supports_vector_positive_recall(tmp_path):
    # Cross-word 2-gram '么规' from '怎么规定' must NEVER leak into _terms().
    q_terms = qa_turns._terms('舱门风险防控怎么规定？')
    faq_terms = qa_turns._terms('锂电池怎么规定？')
    assert '么规' not in q_terms
    assert '么规' not in faq_terms
    assert (q_terms & faq_terms) == set()

    # Aviation compound terms remain intact after boundary splitting.
    av_terms = qa_turns._terms('应急撤离和备用锂电池额定能量交叉核对有什么要求？')
    assert '应急' in av_terms
    assert '撤离' in av_terms
    assert '额定' in av_terms
    assert '能量' in av_terms
    assert '核对' in av_terms

    store = TurnStore(f'sqlite:///{(tmp_path / "faq_sc.db").as_posix()}', initialize=True)
    try:
        # 1. Lexical-only (>80 FAQ catalog): unrelated question with shared '怎么规定' short-circuits in <5ms without faq_match LLM!
        battery_faq = {
            'faq_id': 'faq-batt', 'version': 'v1', 'question': '锂电池怎么规定？',
            'answer': '锂电池须随身携带。', 'keywords': ['移动电源'],
        }
        extra_faqs = [
            {
                'faq_id': f'faq-pad-{i:03d}', 'version': 'v1',
                'question': f'机载娱乐屏编号{i:03d}怎么规定？',
                'answer': f'按娱乐屏说明{i:03d}执行。',
            }
            for i in range(1, 82)
        ]
        ops = []

        def model_no_faq(operation, payload, schema):
            ops.append(operation)
            assert operation == 'answer'
            return schema(paragraphs=[{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }], uncovered=[])

        turns = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=model_no_faq)
        turns.refresh_faq(snapshot(battery_faq, *extra_faqs, etag='"over80-sc"'))
        turns.submit(ask('no-cross-bigram', '舱门风险防控怎么规定？'))
        t0 = monotonic()
        assert turns.once() is True
        assert (monotonic() - t0) < 1.0
        assert ops == ['answer']  # Skipped faq_match LLM completely when catalog > 80!

        # 2. Vector positive recall + single-flight lock: '充电宝' <-> '移动电源' (0 lexical overlap!)
        powerbank_faq = {
            'faq_id': 'faq-pb', 'version': 'v1', 'question': '移动电源携带数量限制？',
            'answer': '每人最多携带两块。',
        }
        embed_batch_calls = []
        embed_lock = Lock()

        class SingleFlightKnowledge(StubKnowledge):
            embedding_id = 'test-emb'

            def embed(self, texts):
                return self._vectors(texts)

            def _vectors(self, texts):
                with embed_lock:
                    embed_batch_calls.append(list(texts))
                sleep(0.05)  # Give concurrent threads time to collide on cold cache.
                out = []
                for t in texts:
                    if '移动电源' in t or '充电宝' in t:
                        out.append([0.95, 0.31225])
                    else:
                        out.append([0.0, 1.0])
                return out

        vec_knowledge = SingleFlightKnowledge(['v1'], [EVIDENCE])
        turns_vec = Turns(store, knowledge=vec_knowledge, model=no_model)
        # Verify 0 lexical overlap between query and FAQ:
        assert (qa_turns._terms('充电宝能带几个') & qa_turns._terms(powerbank_faq['question'])) == set()

        # Run 4 concurrent _faq_candidates calls on cold cache -> FAQ list is embedded ONLY ONCE (single-flight)!
        start_barrier = Barrier(4)
        results = []

        def worker_call():
            start_barrier.wait()
            cands = turns_vec._faq_candidates(
                {'question': '充电宝能带几个？', 'history': []},
                [powerbank_faq],
                '"etag-pb"',
            )
            results.append(cands)

        threads = [Thread(target=worker_call) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)

        assert all([c['faq_id'] for c in r] == ['faq-pb'] for r in results)
        faq_embed_calls = [call for call in embed_batch_calls if powerbank_faq['question'] in call]
        assert len(faq_embed_calls) == 1  # Single-flight prevented 4x cold-start embedding!
    finally:
        store.close()


def test_turns_shared_spec_pool_no_redundant_db_calls_contextual_llm_and_round2_guard(tmp_path, monkeypatch):
    store = TurnStore(f'sqlite:///{(tmp_path / "opt.db").as_posix()}', initialize=True)
    recorded_q_calls = []
    progress_stages = []
    orig_recorded = store.recorded_question
    orig_progress = store.progress

    def spy_recorded(*args, **kwargs):
        recorded_q_calls.append(args)
        return orig_recorded(*args, **kwargs)

    def spy_progress(claim, stage=None):
        progress_stages.append(stage)
        return orig_progress(claim, stage)

    monkeypatch.setattr(store, 'recorded_question', spy_recorded)
    monkeypatch.setattr(store, 'progress', spy_progress)

    try:
        clause_chunk = {
            'chunk_id': 'doc/v1/1',
            'document_id': 'doc',
            'version': 'v1',
            'file_name': '客舱乘务员手册.docx',
            'preview_url': 'https://files.example/doc.docx',
            'quote': '3.1.5 严禁将资料箱托运。',
            'locator': {'format': 'docx', 'section': '3 运行规则', 'clause': '3.1.5'},
        }
        unrelated_chunk = {
            'chunk_id': 'doc/v1/2',
            'document_id': 'doc',
            'version': 'v1',
            'file_name': '客舱乘务员手册.docx',
            'preview_url': 'https://files.example/doc.docx',
            'quote': '4.2.1 客舱灯光亮度按航段阶段调节。',
            'locator': {'format': 'docx', 'section': '4 服务程序', 'clause': '4.2.1'},
        }

        class Round2GuardKnowledge(StubKnowledge):
            supports_speculative_search = True

            def __init__(self):
                super().__init__(['v1'], [clause_chunk])
                self.queries = []

            def search(self, scope, query):
                self.queries.append(query)
                if '餐补' in query and '资料箱' not in query:
                    # Round-2 supplementary query returns unrelated chunk that does NOT mention '餐补' or '驻外'.
                    return [unrelated_chunk]
                return [clause_chunk]

        draft_payloads = []

        def model(operation, payload, schema):
            if operation == 'faq_match':
                return schema(faq_id=None)
            assert operation == 'answer'
            draft_payloads.append(payload)
            # Echo the contextual header in citation.quote to also verify header stripping in _ground_quote!
            ev = payload['evidence'][0]
            assert ev['quote'].startswith('[文档: 客舱乘务员手册.docx | 章节: 3 运行规则 | 条款: 3.1.5]\n')
            return schema(
                paragraphs=[{
                    'text': '资料箱严禁托运。',
                    'citations': [{'chunk_id': 'doc/v1/1', 'quote': ev['quote']}],
                }],
                uncovered=['驻外期间每日餐补标准'],
                search_query='驻外 餐补 标准',
            )

        knowledge = Round2GuardKnowledge()
        turns = Turns(store, knowledge=knowledge, model=model)
        turns.refresh_faq(snapshot(FAQ))

        # 1. submit() skips redundant recorded_question() pre-query on healthy schema.
        turns.submit(ask('opt-1', '演示手册里的资料箱托运和驻外餐补怎么处理？'))
        assert recorded_q_calls == []
        assert turns.once() is True

        # 2. No stage=None FOR UPDATE progress() calls during turn execution!
        assert None not in progress_stages
        assert progress_stages == ['document_search', 'answer_generation']

        # 3. Round-2 search ran, found only unrelated chunk -> SKIPPED redundant 2nd _draft() LLM call!
        assert len(draft_payloads) == 1
        done = turns.events(SESSION, 'opt-1')[-1][1]
        assert done['status'] == 'partially_supported'
        # API sources[].quote MUST remain raw without `[文档: ...]` prefix!
        assert done['sources'][0]['quote'] == clause_chunk['quote']

        # 4. Shared speculative pool is reused across turns and closed via turns.close().
        pool_after_1 = turns._spec_pool
        assert pool_after_1 is not None
        turns.submit(ask('opt-2', '演示手册里的资料箱托运和驻外餐补怎么处理？'))
        assert turns.once() is True
        assert turns.events(SESSION, 'opt-2')[-1][1]['status'] == 'partially_supported'
        assert turns._spec_pool is pool_after_1
        turns.close()
        assert turns._spec_pool is None

        # 5. Low retrieval score on standalone colloquial question triggers _rewrite().
        rewrite_ops = []

        class LowScoreKnowledge(StubKnowledge):
            def __init__(self):
                super().__init__(['v1'], [])
                self.queries = []

            def search(self, scope, query):
                self.queries.append(query)
                if len(self.queries) == 1:
                    return [dict(unrelated_chunk, score=0.05)]
                return [clause_chunk]

        def rewrite_model(operation, payload, schema):
            rewrite_ops.append(operation)
            if operation == 'faq_match':
                return schema(faq_id=None)
            if operation == 'rewrite':
                return schema(query='资料箱 托运 规定')
            assert operation == 'answer'
            return schema(
                paragraphs=[{
                    'text': '严禁将资料箱托运。',
                    'citations': [{'chunk_id': 'doc/v1/1', 'quote': '严禁将资料箱托运'}],
                }],
                uncovered=[],
            )

        lk = LowScoreKnowledge()
        t_low = Turns(store, knowledge=lk, model=rewrite_model)
        fresh_session = '4132527d-5ae2-4508-9bd2-7604f656a381'
        t_low.submit(ask('opt-low', '大铁箱子能办托运吗？', session_id=fresh_session))
        assert t_low.once() is True
        assert rewrite_ops == ['faq_match', 'rewrite', 'answer']
        assert lk.queries == ['大铁箱子能办托运吗？', '资料箱 托运 规定']
        assert t_low.events(fresh_session, 'opt-low')[-1][1]['status'] == 'supported'
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. _ground_quote(): all 5 false-rejection fixes + anti-hallucination guards
# ---------------------------------------------------------------------------

def test_ground_quote_five_false_rejection_fixes_and_guards():
    # Fix 1: Markdown table header (row 0) + non-adjacent data row (row 4).
    table_chunk = (
        '| 电池类型 | 额定能量 | 携带规定 |\n'
        '| --- | --- | --- |\n'
        '| 备用锂离子电池 | ≤100Wh | 随身携带，严禁托运 |\n'
        '| 备用锂离子电池 | 100Wh-160Wh | 经航空公司批准最多2块 |\n'
        '| 充电宝 | >160Wh | 严禁携带和托运 |'
    )
    grounded_tbl = qa_turns._ground_quote(
        table_chunk,
        '电池类型 额定能量 携带规定：充电宝 >160Wh 严禁携带和托运',
    )
    assert '电池类型' in grounded_tbl and '充电宝' in grounded_tbl and '>160Wh' in grounded_tbl
    # Fabricated number in table must still be rejected!
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(table_chunk, '电池类型 额定能量 携带规定：充电宝 >200Wh 严禁携带')

    # Fix 2: _extract_numbers normalizes 1.0==1, 百分之二十==20%, Chinese ranges 三十至五十分钟->{30,50}, clause 2.1.1.3 intact.
    assert qa_turns._extract_numbers('高度差为 1.0 米，占比百分之二十，耗时三十至五十分钟，见条款 2.1.1.3。') == {
        '1', '20', '30', '50', '2.1.1.3',
    }
    assert qa_turns._extract_numbers('高度差1米，占比20%，耗时30至50分钟，见条款2.1.1.3') == {
        '1', '20', '30', '50', '2.1.1.3',
    }
    range_orig = '航班起飞前三十至五十分钟完成客舱安全检查，耗氧率不超过百分之二十，间距不小于 1.0 米。'
    assert qa_turns._ground_quote(
        range_orig,
        '起飞前30至50分钟完成客舱安全检查，耗氧率不超过20%，间距不小于1米',
    )
    # Wrong range endpoint (60 instead of 50) must still fail!
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(range_orig, '起飞前30至60分钟完成客舱安全检查')

    # Fix 3: _extract_negations synonym groups (PROHIBIT & ABSENT) + benign aviation exemptions.
    for word in ('严禁', '禁止', '不得', '不可', '不应', '不能'):
        assert qa_turns._extract_negations(f'乘务员{word}托运证件箱') == {'PROHIBIT'}
    for word in ('无', '没有', '未'):
        assert qa_turns._extract_negations(f'旅客{word}携带有效证件') == {'ABSENT'}
    assert qa_turns._extract_negations('核实是否发生不安全事件，协助无陪儿童和无人陪伴旅客登机') == set()
    neg_orig = '客舱乘务员不得将飞行证件托运，未携带有效证件人员不可上岗。'
    assert qa_turns._ground_quote(neg_orig, '客舱乘务员不能将飞行证件托运，没有携带有效证件人员不应上岗')

    # Fix 4: Ellipsis `...` and `……` two-end anchored grounding.
    long_orig = (
        '3.2.1 开关舱门前必须严格落实双人制确认与交叉核对，在确认廊桥或客梯车靠接稳妥、'
        '外部无异常障碍且滑梯已解除预位后，方可操作舱门，不得单人擅自操作。'
    )
    assert qa_turns._ground_quote(long_orig, '开关舱门前必须严格落实双人制确认...不得单人擅自操作')
    assert qa_turns._ground_quote(long_orig, '开关舱门前必须严格落实双人制确认……方可操作舱门')
    # Hallucinated negation appended after ellipsis must still be rejected!
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('乘务员应按要求检查救生衣并记录检查结果。', '乘务员应按要求检查救生衣...不得记录')

    # Fix 5: Short factual unit anchors (`30s`, `2kg`, `100Wh`, `50%`).
    unit_orig = '应急撤离指令须在 30s 内执行完毕，手提行李单件限重 2kg，备用锂电池不得超过 100Wh，客座率低于 50%。'
    assert qa_turns._ground_quote(unit_orig, '30s') == '30s'
    assert qa_turns._ground_quote(unit_orig, '2kg') == '2kg'
    assert qa_turns._ground_quote(unit_orig, '100Wh') == '100Wh'
    assert qa_turns._ground_quote(unit_orig, '50%') == '50%'
    # Substring violation (`0s` inside `30s`) and fabricated value (`20kg`) MUST be rejected!
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(unit_orig, '0s')
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(unit_orig, '20kg')
