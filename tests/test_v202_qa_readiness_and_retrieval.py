"""Comprehensive v2.0.2 QA tests covering Q1-Q14 (readiness, OB leasing, GC, SSE resilience, retrieval)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import logging
import sys
from threading import Barrier, Event, Lock
from time import monotonic, sleep

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError

from preflight_ai.app import qa_worker
from preflight_ai.app.qa_api import TurnStreamHub, create_qa_app
from preflight_ai.app.v07_api import create_app
from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge, _record, query_terms_with_weights
from preflight_ai.modules.qa.turns import TurnError, Turns
from preflight_ai.platform import qa_turn_store
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import (
    IndexStore,
    _bm25_rank,
    chunks as chunks_table,
    outbox as outbox_table,
    postings as postings_table,
    versions as versions_table,
)
from preflight_ai.platform.qa_turn_store import (
    TurnStore,
    faq_head,
    faq_snapshots,
    turns as turns_table,
)
from test_qa_turns import EVIDENCE, FAQ, SESSION, Knowledge as StubKnowledge, ask, no_model, snapshot


class _MemProvider:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.notices: list[dict] = []

    def publish_bytes(self, data: bytes, *, name: str = 'manual.txt') -> dict:
        digest = sha256(data).hexdigest()
        url = f'https://files.example.test/{digest}/{name}'
        self.files[url] = data
        return {'file_name': name, 'file_url': url, 'sha256': digest}

    def publish(self, text_body: str, *, name: str = 'manual.txt', encoding: str = 'utf-8') -> dict:
        return self.publish_bytes(text_body.encode(encoding), name=name)

    def file(self, url: str) -> bytes:
        return self.files[url]

    def document_status(self, payload: dict) -> None:
        self.notices.append(payload)


# ── Q1 & Q2: FAQ publish never stuck, --publish-faq CLI, self-heal missing snapshot ──


def test_q1_legacy_snapshot_and_head1_never_blocks_faq_push_or_ensure_ready(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q1.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        # Seed legacy head1 + legacy snapshot + NULL head2 (exact stuck state from v1.0/003 leftovers).
        assert store.replace_faq(0, '"legacy-v1"', [{
            'faq_id': 'old-1', 'version': 'v1', 'question': '旧标准问题？', 'answer': '旧标准答案。',
        }]) is True
        store.begin_faq_sync()  # Inserts head2 with etag=NULL.
        assert store.current_faq() is None

        # With default legacy_cutover=False, pushing FAQ publishes immediately — never stays stuck!
        assert store.sync_item({
            'faq_id': 'faq-new', 'version': 'v1', 'operation': 'create',
            'question': '如何检查海伦灭火瓶？', 'answer': '确认铅封完好且指针位于绿区。',
        })['result'] == 'ok'
        assert store.sync_item({'faq_id': 'faq-new', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        items = store.current_faq()
        assert items is not None and len(items) == 1 and items[0]['faq_id'] == 'faq-new'

        turns = Turns(store, knowledge=StubKnowledge(scope=[['doc-1', 1, 'm.txt']], evidence=[EVIDENCE]), model=no_model)
        turns.submit(ask('q1-ask', '如何检查海伦灭火瓶？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'q1-ask')[-1][1]
        assert done['status'] == 'faq_answered'
        assert done['answer'] == '确认铅封完好且指针位于绿区。'
    finally:
        store.close()

    # Also verify ensure_fresh_faq_ready relaxes when legacy_cutover=False vs preserves cutover when True.
    dsn2 = f'sqlite:///{(tmp_path / "q1_relax.db").as_posix()}'
    cutover_store = TurnStore(dsn2, initialize=True, legacy_cutover=True)
    try:
        assert cutover_store.replace_faq(0, '"legacy-v1"', [{
            'faq_id': 'old-1', 'version': 'v1', 'question': '旧问题？', 'answer': '旧答案。',
        }]) is True
        cutover_store.begin_faq_sync()
        assert cutover_store.ensure_fresh_faq_ready() is False
        assert cutover_store.current_faq() is None
    finally:
        cutover_store.close()

    normal_store = TurnStore(dsn2, legacy_cutover=False)
    try:
        assert normal_store.ensure_fresh_faq_ready() is True
        assert normal_store.current_faq() == []
    finally:
        normal_store.close()


def test_q1_and_q2_self_heal_missing_snapshot_row_and_cli_publish_faq(tmp_path, monkeypatch, capsys):
    dsn = f'sqlite:///{(tmp_path / "q2.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    idx_store = IndexStore(dsn, initialize=True)
    try:
        assert store.sync_item({
            'faq_id': 'f1', 'version': 'v1', 'operation': 'create',
            'question': '如何检查氧气瓶？', 'answer': '压力表不低于1500PSI。',
        })['result'] == 'ok'
        assert store.sync_item({'faq_id': 'f1', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        etag_before = store.faq_head()[0]
        assert etag_before is not None

        # Manually delete snapshot row while head still points to etag_before.
        with store.engine.begin() as conn:
            conn.execute(faq_snapshots.delete().where(faq_snapshots.c.etag == etag_before))
        with store._faq_cache_lock:
            store._faq_cache = None
            store._faq_by_etag.clear()
        assert store.current_faq() is None
        assert store.faq_readiness() == (None, 0)

        # Q2: Calling publish_faq() self-heals the missing snapshot row even though etag == previous_etag!
        store.publish_faq()
        assert store.faq_head()[0] == etag_before
        assert store.current_faq()[0]['faq_id'] == 'f1'
        assert store.faq_readiness() == (etag_before, 1)

        # Delete again and verify CLI `qa_worker --publish-faq` recovers it cleanly.
        with store.engine.begin() as conn:
            conn.execute(faq_snapshots.delete().where(faq_snapshots.c.etag == etag_before))
        monkeypatch.setenv('QA_DATABASE_URL', dsn)
        monkeypatch.setattr(qa_worker, 'configure_logging', lambda *a, **k: None)
        monkeypatch.setattr(sys, 'argv', ['qa_worker', '--publish-faq'])
        qa_worker.main()
        out = json.loads(capsys.readouterr().out.strip())
        assert out == {'etag': etag_before, 'enabled_faq_count': 1}
        assert store.faq_readiness() == (etag_before, 1)
    finally:
        idx_store.close()
        store.close()


# ── Q3: OceanBase batched staging, non-blocking heartbeat, lost-lease logging ──


def test_q3_large_doc_batched_staging_with_short_lease_and_slow_batches_parses_once(tmp_path, monkeypatch):
    dsn = f'sqlite:///{(tmp_path / "q3_stage.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    parse_calls = [0]
    renew_calls = [0]

    def big_parser(name, data):
        parse_calls[0] += 1
        # 1,100 chunks -> 3 staging batches (500 + 500 + 100) with lease renewal between batches.
        return [
            {
                'quote': f'第{i:04d}条 客舱应急设备检查标准与滑梯预位操作细则。',
                'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1},
            }
            for i in range(1100)
        ]

    orig_renew_cas = store._renew_stage_lease_cas

    def slow_renew_cas(claim, lease_seconds):
        renew_calls[0] += 1
        sleep(0.35)  # Simulate slow OB staging across multiple batches exceeding initial 3s lease if not renewed.
        return orig_renew_cas(claim, lease_seconds)

    monkeypatch.setattr(store, '_renew_stage_lease_cas', slow_renew_cas)
    try:
        qa = Knowledge(store, provider=provider, parser=big_parser, lease_seconds=3.0)
        qa.submit('big-doc', 'v1', provider.publish('large synthetic manual', name='big.txt'))
        assert qa.once() is True
        assert parse_calls[0] == 1  # Parsed ONCE, never endlessly re-indexed!
        assert renew_calls[0] >= 3  # Renewed across batches and/or heartbeat!
        with store.engine.connect() as conn:
            status = conn.scalar(select(versions_table.c.status).where(versions_table.c.document_id == 'big-doc'))
            cnt = conn.scalar(select(func.count()).select_from(chunks_table).where(chunks_table.c.document_id == 'big-doc'))
        assert status == 'completed'
        assert cnt == 1100
    finally:
        store.close()


def test_q3_heartbeat_survives_more_than_5_transient_errors_and_logs_lost_lease(tmp_path, caplog):
    # 1. Heartbeat must NEVER permanently exit after 5 transient DB errors while job is still running.
    attempts = [0]
    recovered = Event()

    class _VeryFlakyStore:
        def renew(self, claim, lease_seconds):
            attempts[0] += 1
            if attempts[0] <= 7:
                raise OperationalError('UPDATE', {}, Exception('ob_query_timeout'))
            recovered.set()
            return True

    qa_flaky = Knowledge(_VeryFlakyStore(), provider=None, parser=None, lease_seconds=0.12)
    with caplog.at_level(logging.WARNING, logger=qa_knowledge.log.name):
        with qa_flaky._heartbeat({'document_id': 'd1', 'version': 1, 'lease': 'tok'}):
            assert recovered.wait(timeout=4.0), f'heartbeat stopped after only {attempts[0]} attempts'
    assert attempts[0] >= 8

    # 2. Lost lease on finish() logs qa_index_finish_lost_lease and increments counter; retry replaces partial rows cleanly.
    dsn = f'sqlite:///{(tmp_path / "q3_lost.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(
            store,
            provider=provider,
            parser=lambda name, data: [{'quote': f'chunk {i}', 'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1}} for i in range(5)],
            lease_seconds=30,
        )
        qa.submit('doc-lost', 'v1', provider.publish('content', name='a.txt'))
        claim1 = store.claim(30)
        assert claim1 is not None
        # Seed partial staged rows from claim1, then let lease expire right before worker 1 calls store.finish().
        assert store._stage_chunks(claim1, 'doc-lost', 1, [_record({'quote': 'stale partial', 'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1}}, 'txt')]) is True
        claim2_holder: list[dict] = []
        orig_finish = store.finish

        def steal_lease_on_first_finish(claim, **kwargs):
            if claim['lease'] == claim1['lease'] and not claim2_holder:
                with store.engine.begin() as conn:
                    conn.execute(versions_table.update().where(versions_table.c.document_id == 'doc-lost').values(lease_until=0.0))
                stolen = store.claim(30)
                assert stolen is not None and stolen['lease'] != claim1['lease']
                claim2_holder.append(stolen)
            return orig_finish(claim, **kwargs)

        store.finish = steal_lease_on_first_finish  # type: ignore[method-assign]

        # Worker 1 reaches store.finish() after losing lease -> logs warning and increments finish_lost_lease_count!
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=qa_knowledge.log.name):
            assert qa._index(claim1) is False
        assert qa.finish_lost_lease_count == 1
        assert any('qa_index_finish_lost_lease' in r.message for r in caplog.records)

        # Worker 2 finishes cleanly and replaces stale partial rows without PK conflict!
        assert len(claim2_holder) == 1
        qa._index(claim2_holder[0])
        with store.engine.connect() as conn:
            rows = conn.execute(select(chunks_table.c.quote).where(chunks_table.c.document_id == 'doc-lost')).scalars().all()
        assert len(rows) == 5 and 'stale partial' not in rows
    finally:
        store.close()


# ── Q4: Readiness endpoint, diagnostics detail, FAQ-only mode, console proxy ──


def test_q4_readiness_endpoint_diagnostics_and_faq_only_mode(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q4.db").as_posix()}'
    settings = Settings(
        _env_file=None,
        database_url=dsn,
        qa_database_url=dsn,
        service_token='sop-tok',
        qa_enabled=True,
        qa_service_token='qa-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
    )
    turn_store = TurnStore(dsn, initialize=True)
    index_store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    knowledge = Knowledge(index_store, provider=provider, parser=DocReader(''))
    def _faq_miss_model(operation, payload, schema):
        if operation == 'faq_match':
            return schema(faq_id=None)
        return no_model(operation, payload, schema)

    turns = Turns(turn_store, knowledge=knowledge, model=_faq_miss_model)
    app = create_app(settings, qa=(turns, knowledge))
    qa_headers = {'Authorization': 'Bearer qa-tok'}
    try:
        with TestClient(app) as client:
            # Auth enforced on /api/v1/qa/readiness
            assert client.get('/api/v1/qa/readiness').status_code == 401
            assert client.get('/api/v1/qa/readiness', headers={'Authorization': 'Bearer prov-tok'}).status_code == 403

            # 1. Missing FAQ snapshot
            r1 = client.get('/api/v1/qa/readiness', headers=qa_headers)
            assert r1.status_code == 200
            assert r1.json() == {
                'ready': False,
                'faq_etag': None,
                'enabled_faq_count': 0,
                'active_doc_count': 0,
                'processing_doc_count': 0,
                'failed_doc_count': 0,
                'detail': 'faq_snapshot_missing',
            }
            turns.submit(ask('r-miss-faq', '任何问题？'))
            assert turns.once() is True
            done1 = turns.events(SESSION, 'r-miss-faq')[-1][1]
            assert done1['error']['code'] == 'KNOWLEDGE_NOT_READY'
            assert done1['error']['detail'] == 'faq_snapshot_missing'

            # 2. Empty FAQ snapshot, 0 docs -> no_active_documents
            turn_store.complete_faq_sync()
            r2 = client.get('/api/v1/qa/readiness', headers=qa_headers).json()
            assert r2['ready'] is False and r2['detail'] == 'no_active_documents'
            turns.submit(ask('r-no-doc', '任何问题？'))
            assert turns.once() is True
            done2 = turns.events(SESSION, 'r-no-doc')[-1][1]
            assert done2['error']['code'] == 'KNOWLEDGE_NOT_READY'
            assert done2['error']['detail'] == 'no_active_documents'

            # 3. FAQ-only mode (enabled FAQ > 0, 0 active docs, 0 processing docs) -> ready=True, detail='faq_only'
            assert client.post('/api/v1/qa/sync/faqs', headers=qa_headers, json={'items': [
                {'faq_id': 'f1', 'version': 'v1', 'operation': 'create', 'question': '航前何时签到？', 'answer': '起飞前90分钟。'},
                {'faq_id': 'f1', 'version': 'v2', 'operation': 'enable'},
            ]}).status_code == 200
            r3 = client.get('/api/v1/qa/readiness', headers=qa_headers).json()
            assert r3['ready'] is True and r3['detail'] == 'faq_only' and r3['enabled_faq_count'] == 1
            # Unmatched question in FAQ-only mode returns unsupported cleanly (NOT KNOWLEDGE_NOT_READY)!
            turns.submit(ask('r-faq-only-miss', '完全无关的陌生问题？'))
            assert turns.once() is True
            done3 = turns.events(SESSION, 'r-faq-only-miss')[-1][1]
            assert done3['status'] == 'unsupported'
            assert 'error' not in done3

            # 4. Document uploaded & pending/processing (0 active docs) -> documents_processing
            doc_body = provider.publish('客舱安全检查要求：核对灭火瓶压力表。', name='m.txt')
            assert client.post('/api/v1/qa/sync/documents', headers=qa_headers, json={'items': [
                {'document_id': 'doc-1', 'version': 'v1', 'operation': 'create',
                 'file_name': 'm.txt', 'file_url': 'https://files.example/m.txt', 'category': '手册'},
                {'document_id': 'doc-1', 'version': 'v2', 'operation': 'enable'},
            ]}).status_code == 200
            provider.files['https://files.example/m.txt'] = doc_body_bytes = '客舱安全检查要求：核对灭火瓶压力表。'.encode('utf-8')
            assert doc_body_bytes and doc_body
            r4 = client.get('/api/v1/qa/readiness', headers=qa_headers).json()
            assert r4['ready'] is False and r4['detail'] == 'documents_processing' and r4['processing_doc_count'] == 1
            turns.submit(ask('r-doc-proc', '灭火瓶压力表怎么检查？'))
            assert turns.once() is True
            done4 = turns.events(SESSION, 'r-doc-proc')[-1][1]
            assert done4['error']['code'] == 'KNOWLEDGE_NOT_READY'
            assert done4['error']['detail'] == 'documents_processing'

            # 5. Document completes -> ready=True, detail='ready', active_doc_count=1
            assert knowledge.once() is True
            r5 = client.get('/api/v1/qa/readiness', headers=qa_headers).json()
            assert r5['ready'] is True and r5['detail'] == 'ready' and r5['active_doc_count'] == 1

            # 6. Disabling the only document leaves non-deleted disabled doc (not pure FAQ-only) -> no_active_documents
            assert client.post('/api/v1/qa/sync/documents', headers=qa_headers, json={'items': [
                {'document_id': 'doc-1', 'version': 'v3', 'operation': 'disable'},
            ]}).status_code == 200
            r6 = client.get('/api/v1/qa/readiness', headers=qa_headers).json()
            assert r6['ready'] is False and r6['detail'] == 'no_active_documents' and r6['active_doc_count'] == 0
            turns.submit(ask('r-doc-disabled', '灭火瓶压力表怎么检查？'))
            assert turns.once() is True
            done6 = turns.events(SESSION, 'r-doc-disabled')[-1][1]
            assert done6['error']['code'] == 'KNOWLEDGE_NOT_READY'
            assert done6['error']['detail'] == 'no_active_documents'
    finally:
        turns.close()
        index_store.close()
        turn_store.close()


# ── Q5: SSE polling tolerates 2 transient DB errors, emits error on 3rd ──


def test_q5_sse_hub_tolerates_transient_db_errors_and_fails_on_third(tmp_path):
    async def _run():
        # Case A: 2 consecutive transient DB errors followed by recovery -> stream succeeds cleanly!
        calls = [0]

        class _FlakyRecoverTurns:
            def events_batch(self, keys):
                calls[0] += 1
                if calls[0] <= 2:
                    raise OperationalError('SELECT', {}, Exception('transient network blip'))
                return {
                    k: ('supported', [('progress', {'stage': 'faq_match'}), ('done', {'request_id': k[1], 'status': 'supported'})])
                    for k in keys
                }

        hub = TurnStreamHub(_FlakyRecoverTurns(), poll_seconds=0.02)
        try:
            slot = hub.register((SESSION, 'req-recover'), immediate=True)
            await asyncio.wait_for(slot.event.wait(), timeout=3.0)
            assert slot.error is None
            assert slot.done is True
            assert calls[0] == 3
            hub.unregister(slot)
        finally:
            hub.close()

        # Case B: 3 consecutive failures -> terminal error surfaced to SSE slot.
        fail_calls = [0]

        class _AlwaysFailTurns:
            def events_batch(self, keys):
                fail_calls[0] += 1
                raise OperationalError('SELECT', {}, Exception('db down'))

        hub2 = TurnStreamHub(_AlwaysFailTurns(), poll_seconds=0.02)
        try:
            slot2 = hub2.register((SESSION, 'req-fail'), immediate=True)
            await asyncio.wait_for(slot2.event.wait(), timeout=3.0)
            assert slot2.error is not None
            assert fail_calls[0] >= 3
            hub2.unregister(slot2)
        finally:
            hub2.close()

    asyncio.run(_run())


# ── Q6: Periodic GC cleans old non-active/non-latest completed versions ──


def test_q6_gc_old_versions_cleans_only_expired_non_active_non_latest(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(IndexStore, '_now', lambda self, conn: clock[0])
    dsn = f'sqlite:///{(tmp_path / "q6_gc.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=DocReader(''))
        # v1 completed at t=1000
        qa.submit('doc-gc', 'v1', provider.publish('第一版客舱手册内容。', name='m.txt'))
        assert qa.once() is True
        assert qa.notify_once() is True

        # v2 completed at t=1010 (replaces v1; active=2, latest=2)
        clock[0] = 1010.0
        qa.submit('doc-gc', 'v2', provider.publish('第二版客舱手册内容。', name='m.txt'))
        assert qa.once() is True
        assert qa.notify_once() is True

        # At t=1050 (only 40s since v2 replaced v1, < min_age=120s): v1 must NOT be collected yet!
        clock[0] = 1050.0
        assert store.gc_old_versions(min_age_seconds=120.0) == 0

        # At t=1200 (>120s after both v1 and v2): v1 IS collected (postings, chunks, outbox, version), v2 stays!
        clock[0] = 1200.0
        assert store.gc_old_versions(min_age_seconds=120.0) == 1
        with store.engine.connect() as conn:
            vers = conn.execute(select(versions_table.c.version).where(versions_table.c.document_id == 'doc-gc')).scalars().all()
            v1_chunks = conn.scalar(select(func.count()).select_from(chunks_table).where(chunks_table.c.document_id == 'doc-gc', chunks_table.c.version == 1))
            v1_postings = conn.scalar(select(func.count()).select_from(postings_table).where(postings_table.c.document_id == 'doc-gc', postings_table.c.version == 1))
            v1_outbox = conn.scalar(select(func.count()).select_from(outbox_table).where(outbox_table.c.document_id == 'doc-gc', outbox_table.c.version == 1))
            v2_chunks = conn.scalar(select(func.count()).select_from(chunks_table).where(chunks_table.c.document_id == 'doc-gc', chunks_table.c.version == 2))
        assert vers == [2]
        assert (v1_chunks, v1_postings, v1_outbox) == (0, 0, 0)
        assert v2_chunks >= 1
    finally:
        store.close()


# ── Q7: Snapshot retention (unfinished turns + latest 5) & >8 MiB warning ──


def test_q7_faq_snapshot_gc_unlinks_finished_turns_and_warns_above_8mib(tmp_path, monkeypatch, caplog):
    dsn = f'sqlite:///{(tmp_path / "q7.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        turns = Turns(store, knowledge=StubKnowledge(scope=[['d', 1, 'm.txt']], evidence=[EVIDENCE]), model=no_model)
        assert store.sync_item({'faq_id': 'f1', 'version': 'v1', 'operation': 'create', 'question': '问题一？', 'answer': '答案1'})['result'] == 'ok'
        assert store.sync_item({'faq_id': 'f1', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        etag_finished = store.faq_head()[0]

        # Run a completed turn referencing etag_finished.
        turns.submit(ask('fin-1', '问题一？'))
        assert turns.once() is True

        # Update once more and leave an UNFINISHED turn referencing etag_running.
        assert store.sync_item({'faq_id': 'f1', 'version': 'v3', 'operation': 'update', 'question': '问题一？', 'answer': '答案3'})['result'] == 'ok'
        etag_running = store.faq_head()[0]
        turns.submit(ask('run-1', '问题一？'))

        # Publish 6 more distinct snapshots -> etag_finished (only referenced by finished turn!) is evicted,
        # while etag_running (unfinished turn!) + latest 5 snapshots are retained!
        recent = []
        for ver in range(4, 10):
            assert store.sync_item({'faq_id': 'f1', 'version': f'v{ver}', 'operation': 'update', 'question': '问题一？', 'answer': f'答案{ver}'})['result'] == 'ok'
            recent.append(store.faq_head()[0])
        with store.engine.connect() as conn:
            stored_etags = set(conn.scalars(select(faq_snapshots.c.etag)).all())
            fin_etag_after = conn.scalar(select(turns_table.c.faq_etag).where(turns_table.c.request_id == 'fin-1'))
        assert etag_finished not in stored_etags
        assert fin_etag_after is None  # Finished turn unlinked cleanly!
        assert etag_running in stored_etags
        assert set(recent[-5:]) <= stored_etags

        # Verify large snapshot warning (> threshold).
        monkeypatch.setattr(qa_turn_store, '_FAQ_SNAPSHOT_WARN_BYTES', 128)
        with caplog.at_level(logging.WARNING, logger=qa_turn_store.log.name):
            assert store.sync_item({
                'faq_id': 'f1', 'version': 'v10', 'operation': 'update',
                'question': '问题一？', 'answer': '超大答案' * 60,
            })['result'] == 'ok'
        assert any('qa_faq_snapshot_size_exceeded' in r.message for r in caplog.records)
    finally:
        store.close()


# ── Q8 & Q13 & Q14: Unified L1/L2, title weight 0.3, quality tie-break, >64-char n-grams, bigrams, synonyms ──


def test_q8_title_separation_quality_tie_break_and_l1_l2_equivalence(tmp_path):
    # 1. Equal-score tie-break prefers chunk length closest to 600 chars over doc_id/position order.
    short_chunk = {
        'document_id': 'a-doc', 'version': 1, 'position': 0,
        'quote': '灭火瓶检查。',
        'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1, 'clause': '3.1'},
        'body': {'file_name': 'a.txt', 'file_url': 'https://files.test/a'},
        'terms': ' 3.1 ',
    }
    ideal_chunk = {
        'document_id': 'z-doc', 'version': 1, 'position': 9,
        'quote': '灭火瓶检查标准说明。' + ('客舱安全核对记录明细内容。' * 45),  # ~595 chars (closest to 600!)
        'locator': {'format': 'txt', 'start_line': 10, 'end_line': 10, 'clause': '3.1'},
        'body': {'file_name': 'z.txt', 'file_url': 'https://files.test/z'},
        'terms': ' 3.1 ',
    }
    ranked = _bm25_rank([short_chunk, ideal_chunk], 10, 6000, [], clause_refs=('3.1',))
    assert ranked[0]['document_id'] == 'z-doc'

    # 2. Filename tokens stay out of body postings and cannot outrank real body hits.
    store = IndexStore(f'sqlite:///{(tmp_path / "q8.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=DocReader(''))
        # Decoy manual whose filename IS '锂电池处置手册.txt', but body talks about lighting!
        qa.submit('decoy', 'v1', provider.publish('客舱阅读灯亮度按航段阶段调节控制。', name='锂电池处置手册.txt'))
        # Real manual with generic filename, body discusses 锂电池处置!
        qa.submit('real', 'v1', provider.publish('客舱内发生锂电池冒烟失火时，立即使用海伦灭火瓶并持续浇水冷却。', name='通用附录.txt'))
        assert qa.once() and qa.once()

        with store.engine.connect() as conn:
            decoy_body_postings = set(conn.scalars(
                select(postings_table.c.term).where(postings_table.c.document_id == 'decoy')
            ).all())
        assert '锂电池' not in decoy_body_postings
        assert 'hdr:锂电池' in decoy_body_postings

        hits = qa.search(qa.snapshot(), '锂电池失火怎么处置？')
        assert hits and hits[0]['document_id'] == 'real'
    finally:
        store.close()


def test_q13_overlong_query_token_stays_on_inverted_index_without_full_scan(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "q13.db").as_posix()}', initialize=True)
    try:
        assert store.sync_item({
            'document_id': 'doc-long', 'operation': 'create', 'version': 'v1',
            'file_name': 'long.txt', 'file_url': 'https://files.test/long.txt', 'category': '手册',
        })['result'] == 'ok'
        assert store.sync_item({'document_id': 'doc-long', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        claim = store.claim(60)
        long_token = 'code_' + ('9876543210abcdef' * 5)  # 85 chars (> 64!)
        rec = {
            'quote': f'特殊超长设备编码 {long_token} 对应应急处置规范。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'terms': f' 特殊 超长 设备 编码 {long_token} ',
            'embedding': None,
        }
        assert store.finish(claim, records=[rec], actual_format='txt') is True

        # Cold cache: query with >64-char token must query qa_index_postings and NOT full-scan qa_index_chunks!
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        sql_seen: list[str] = []

        def cap(conn, cursor, statement, parameters, context, executemany):
            sql_seen.append(statement.lower())

        event.listen(store.engine, 'before_cursor_execute', cap)
        try:
            hits = store.lexical([('doc-long', 1)], [long_token], 5, query_text=long_token)
        finally:
            event.remove(store.engine, 'before_cursor_execute', cap)
        assert len(hits) == 1 and long_token in hits[0]['quote']
        assert any('from icc_ai_qa_posting' in s for s in sql_seen)
        # Chunk fetch must be narrow PK lookup (IN (...)), not full version scan!
        chunk_sqls = [s for s in sql_seen if 'from icc_ai_qa_chunk' in s]
        assert chunk_sqls and all('position' in s for s in chunk_sqls)
    finally:
        store.close()


def test_q14_custom_synonyms_and_bigram_oov_fallback(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "q14.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(
            store,
            provider=provider,
            parser=DocReader(''),
            synonyms={'黑匣子': ['飞行数据记录器']},
        )
        qa.submit('m1', 'v1', provider.publish(
            '飞行数据记录器安装在机身尾部抗冲击舱内，事故后严禁擅自拆封。\n'
            '特殊术语测试：客舱内话机防潮密封圈每季度核检一次。',
            name='手册.txt',
        ))
        assert qa.once() is True
        scope = qa.snapshot()

        # Custom configured synonym recalls formal term!
        syn_hits = qa.search(scope, '黑匣子装在哪里？')
        assert syn_hits and '飞行数据记录器' in syn_hits[0]['quote']

        # Built-in synonym expansion works via query_terms_with_weights.
        words, weights, _ = query_terms_with_weights('充电宝和灭火器以及酒测规定')
        assert '移动电源' in words and '灭火瓶' in words and '酒精测试' in words
        assert any(w.startswith('bg:') and weights[w] == 0.35 for w in words)
    finally:
        store.close()


# ── Q9: Sorted faq_id locking inside sync_batch preserves receipt order ──


def test_q9_sync_batch_locks_faq_ids_in_sorted_order_and_preserves_receipt_order(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q9.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        applied_order: list[tuple[str, str]] = []

        def apply_fn(conn, item):
            applied_order.append((item['faq_id'], item['version']))
            return qa_turn_store.sync_faq_item(conn, item, publish=False)

        batch = [
            {'faq_id': 'faq-z', 'version': 'v1', 'operation': 'create', 'question': 'Z问题？', 'answer': 'Z答'},
            {'faq_id': 'faq-a', 'version': 'v1', 'operation': 'create', 'question': 'A问题？', 'answer': 'A答'},
            {'faq_id': 'faq-z', 'version': 'v2', 'operation': 'enable'},
            {'faq_id': 'faq-m', 'version': 'v1', 'operation': 'create', 'question': 'M问题？', 'answer': 'M答'},
            {'faq_id': 'faq-a', 'version': 'v2', 'operation': 'enable'},
        ]
        receipts = store.sync_batch(batch, apply_fn)
        # Distinct faq_ids locked in sorted order (a -> m -> z) while preserving v1 before v2 per id!
        assert applied_order == [
            ('faq-a', 'v1'), ('faq-a', 'v2'),
            ('faq-m', 'v1'),
            ('faq-z', 'v1'), ('faq-z', 'v2'),
        ]
        # Returned receipts preserve EXACT caller request order!
        assert [(r['faq_id'], r['version'], r['result']) for r in receipts] == [
            ('faq-z', 'v1', 'ok'),
            ('faq-a', 'v1', 'ok'),
            ('faq-z', 'v2', 'ok'),
            ('faq-m', 'v1', 'ok'),
            ('faq-a', 'v2', 'ok'),
        ]
    finally:
        store.close()


# ── Q10: Exception in _rewrite on empty initial search returns unsupported ──


def test_q10_rewrite_exception_on_empty_initial_search_returns_unsupported(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q10.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        store.complete_faq_sync()

        def failing_rewrite_model(operation, payload, schema):
            assert operation == 'rewrite'
            raise RuntimeError('upstream gateway timeout during rewrite')

        turns = Turns(
            store,
            knowledge=StubKnowledge(scope=[['doc-1', 1, 'm.txt']], evidence=[]),
            model=failing_rewrite_model,
            model_retries=0,
        )
        turns.submit(ask('q10-empty', '完全查不到文档的问题？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'q10-empty')[-1][1]
        assert done['status'] == 'unsupported'
        assert done['answer'] == '不好意思，无法回复您的问题'
        assert 'error' not in done
    finally:
        store.close()


# ── Q11: GB18030 fallback for .txt and .md ──


def test_q11_gb18030_txt_and_md_files_parse_and_index_cleanly(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q11.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=DocReader(''))
        gb_txt = '第1章 客舱安全\n1.1 乘务员航前须核对海伦灭火瓶铅封及压力表。\n'.encode('gb18030')
        gb_md = '# 应急处置\n## 2.1 氧气瓶检查\n便携式氧气瓶压力表须不低于1500PSI。\n'.encode('gb18030')
        qa.submit('gb-txt', 'v1', provider.publish_bytes(gb_txt, name='legacy_gbk.txt'))
        qa.submit('gb-md', 'v1', provider.publish_bytes(gb_md, name='legacy_gbk.md'))
        assert qa.once() is True
        assert qa.once() is True
        hits_txt = qa.search(qa.snapshot(), '海伦灭火瓶铅封')
        hits_md = qa.search(qa.snapshot(), '氧气瓶1500PSI')
        assert hits_txt and '海伦灭火瓶' in hits_txt[0]['quote']
        assert hits_md and '1500PSI' in hits_md[0]['quote']
    finally:
        store.close()


# ── Q12: Precompute FAQ embeddings on snapshot publish (only when embed enabled) ──


def test_q12_precompute_faq_embeddings_on_publish_when_enabled_only(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "q12.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    embed_calls: list[list[str]] = []
    precomputed = Event()
    lock = Lock()

    class _EmbedKnowledge(StubKnowledge):
        embedding_id = 'test-emb-v1'

        def embed(self, texts):
            return self._vectors(texts)

        def _vectors(self, texts):
            with lock:
                embed_calls.append(list(texts))
            out = [[0.9, 0.43589] for _ in texts]
            if any('移动电源' in t for t in texts):
                precomputed.set()
            return out

    turns = None
    try:
        turns = Turns(store, knowledge=_EmbedKnowledge(scope=[['d', 1, 'm.txt']], evidence=[EVIDENCE]), model=no_model)
        assert store.sync_item({
            'faq_id': 'f-pb', 'version': 'v1', 'operation': 'create',
            'question': '移动电源携带限制是什么？', 'answer': '不超过100Wh无需批准。',
        })['result'] == 'ok'
        assert store.sync_item({'faq_id': 'f-pb', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        # Background precomputation triggered automatically on FAQ publish!
        assert precomputed.wait(timeout=3.0)
        etag = store.faq_head()[0]
        with turns._faq_vec_lock:
            assert turns._faq_vec_cache is not None and turns._faq_vec_cache[0] == etag

        # Subsequent user turn uses precomputed FAQ embeddings without re-embedding the FAQ list!
        before_faq_batch_calls = sum(1 for c in embed_calls if '移动电源携带限制是什么？' in c)
        cands = turns._faq_candidates({'question': '充电宝能带吗？', 'history': []}, store.current_faq(), etag)
        after_faq_batch_calls = sum(1 for c in embed_calls if '移动电源携带限制是什么？' in c)
        assert [c['faq_id'] for c in cands] == ['f-pb']
        assert before_faq_batch_calls == after_faq_batch_calls == 1

        # When embed is None (lexical-only), precompute does nothing and returns False.
        lex_turns = Turns(store, knowledge=StubKnowledge(), model=no_model)
        assert lex_turns.precompute_faq_embeddings(block=True) is False
    finally:
        if turns is not None:
            turns.close()
        store.close()


def test_q4_console_proxy_qa_readiness(tmp_path):
    import httpx
    from tools.test_console.server import ConsoleConfig, create_app as create_console_app

    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get('authorization')))
        return httpx.Response(
            200,
            json={
                'ready': True,
                'faq_etag': 'push:abc',
                'enabled_faq_count': 3,
                'active_doc_count': 2,
                'processing_doc_count': 0,
                'failed_doc_count': 0,
                'detail': 'ready',
            },
        )

    cfg = ConsoleConfig(
        api_base_url='http://127.0.0.1:18117',
        sop_token='sop-tok',
        qa_token='qa-only-tok',
        access_password='',
        file_host_origin='http://test-console:18118',
        upload_dir=str(tmp_path / 'uploads'),
    )
    app = create_console_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        resp = client.get('/api/qa/readiness')
        assert resp.status_code == 200
        body = resp.json()
        assert body['status_code'] == 200
        assert body['response_body']['ready'] is True
        assert body['response_body']['detail'] == 'ready'
        assert body['response_body']['active_doc_count'] == 2
        assert seen == [('GET', 'http://127.0.0.1:18117/api/v1/qa/readiness', 'Bearer qa-only-tok')]


# ── Fix Round 1 Regressions (QA-P0-1, QA-P0-2, QA-P1-2/3, QA-P2-1/2, QA-P3-1/7) ─


def test_qa_p0_1_stage_chunks_and_batched_delete_cas_fence_prevents_overwrite(tmp_path, monkeypatch):
    dsn = f'sqlite:///{(tmp_path / "p0_1.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    try:
        assert store.sync_item({
            'document_id': 'doc-race', 'operation': 'create', 'version': 'v1',
            'file_name': 'race.txt', 'file_url': 'https://files.test/race.txt', 'category': '手册',
        })['result'] == 'ok'
        assert store.sync_item({'document_id': 'doc-race', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'

        claim_a = store.claim(30)
        assert claim_a is not None
        recs_a = [
            _record({'quote': f'旧 Worker A 切片 {i} 无向量。', 'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1}}, 'txt')
            for i in range(250)
        ]
        recs_b = [
            _record({'quote': f'新 Worker B 生效切片 {i} 带向量。', 'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1}}, 'txt')
            | {'embedding': [0.6, 0.8]}
            for i in range(15)
        ]

        # Record SQL statements inside _stage_chunks to verify strict lock order: versions CAS UPDATE -> postings -> chunks.
        sql_events: list[str] = []

        def on_sql(conn, cursor, statement, parameters, context, executemany):
            sql_events.append(statement.strip().upper())

        # Simulate Worker B stealing lease & finishing v1 WITH embeddings between Worker A's batch 1 and batch 2!
        orig_tx = store._transaction
        tx_seen = [0]
        worker_b_finished = [False]
        from contextlib import contextmanager as _cm

        @_cm
        def race_before_batch_2():
            tx_seen[0] += 1
            # tx 1 = step 1 initial check, tx 2 = batch 1 (chunks 0..99), tx 3 = batch 2 -> Worker B takes over & finishes v1!
            if tx_seen[0] == 3 and not worker_b_finished[0]:
                worker_b_finished[0] = True
                monkeypatch.setattr(store, '_transaction', orig_tx)
                with store.engine.begin() as c:
                    c.execute(
                        versions_table.update()
                        .where(versions_table.c.document_id == 'doc-race', versions_table.c.version == 1)
                        .values(lease_until=0.0)
                    )
                claim_b = store.claim(30)
                assert claim_b is not None and claim_b['lease'] != claim_a['lease']
                assert store.finish(claim_b, records=recs_b, embedding_id='emb-v1', dimensions=2, actual_format='txt') is True
            with orig_tx() as conn:
                yield conn

        monkeypatch.setattr(store, '_transaction', race_before_batch_2)
        event.listen(store.engine, 'before_cursor_execute', on_sql)
        try:
            ok_a = store._stage_chunks(claim_a, 'doc-race', 1, recs_a, lease_seconds=30.0, batch_size=100)
        finally:
            event.remove(store.engine, 'before_cursor_execute', on_sql)
            monkeypatch.setattr(store, '_transaction', orig_tx)
        assert ok_a is False
        assert worker_b_finished[0] is True

        # Verify strict lock order in batch 1: UPDATE icc_ai_qa_version precedes DELETE icc_ai_qa_posting -> DELETE icc_ai_qa_chunk.
        first_postings_del = next(i for i, s in enumerate(sql_events) if s.startswith('DELETE FROM ICC_AI_QA_POSTING'))
        first_chunks_del = next(i for i, s in enumerate(sql_events) if s.startswith('DELETE FROM ICC_AI_QA_CHUNK'))
        prior_ver_updates = [
            i for i, s in enumerate(sql_events[:first_postings_del])
            if s.startswith('UPDATE ICC_AI_QA_VERSION') and 'LEASE_UNTIL' in s
        ]
        assert prior_ver_updates, 'CAS UPDATE on icc_ai_qa_version did not precede batch deletes!'
        assert first_postings_del < first_chunks_del

        # Stale Worker A now retries _stage_chunks AND _delete_version_rows_batched with its dead lease -> MUST return False & touch ZERO rows!
        assert store._stage_chunks(claim_a, 'doc-race', 1, recs_a, lease_seconds=30.0, batch_size=100) is False
        assert store._delete_version_rows_batched('doc-race', 1, has_postings=True, batch_size=5, claim=claim_a, lease_seconds=30.0) is False

        with store.engine.connect() as conn:
            quotes = conn.scalars(select(chunks_table.c.quote).where(chunks_table.c.document_id == 'doc-race')).all()
            posting_cnt = conn.scalar(select(func.count()).select_from(postings_table).where(postings_table.c.document_id == 'doc-race'))
            ver_row = conn.execute(select(versions_table.c.status, versions_table.c.embedding_id).where(versions_table.c.document_id == 'doc-race')).one()
        assert len(quotes) == 15
        assert all('Worker B' in q for q in quotes)
        assert posting_cnt > 0
        assert ver_row == ('completed', 'emb-v1')

        # Also test mid-flight takeover inside _delete_version_rows_batched(claim=...) on a fresh doc v1!
        assert store.sync_item({
            'document_id': 'doc-del-race', 'operation': 'create', 'version': 'v1',
            'file_name': 'delrace.txt', 'file_url': 'https://files.test/delrace.txt', 'category': '手册',
        })['result'] == 'ok'
        assert store.sync_item({'document_id': 'doc-del-race', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        claim_da = store.claim(30)
        assert claim_da is not None
        assert store._stage_chunks(claim_da, 'doc-del-race', 1, recs_a[:12], lease_seconds=30.0, batch_size=100) is True

        del_tx_seen = [0]
        del_taken = [False]

        @_cm
        def race_before_second_delete_batch():
            del_tx_seen[0] += 1
            if del_tx_seen[0] == 2 and not del_taken[0]:
                del_taken[0] = True
                monkeypatch.setattr(store, '_transaction', orig_tx)
                with store.engine.begin() as c:
                    c.execute(
                        versions_table.update()
                        .where(versions_table.c.document_id == 'doc-del-race', versions_table.c.version == 1)
                        .values(lease_until=0.0)
                    )
                claim_db = store.claim(30)
                assert claim_db is not None and claim_db['lease'] != claim_da['lease']
                assert store.finish(claim_db, records=recs_b, embedding_id='emb-v2', dimensions=2, actual_format='txt') is True
            with orig_tx() as conn:
                yield conn

        monkeypatch.setattr(store, '_transaction', race_before_second_delete_batch)
        try:
            ok_del = store._delete_version_rows_batched(
                'doc-del-race', 1, has_postings=True, batch_size=5, claim=claim_da, lease_seconds=30.0,
            )
        finally:
            monkeypatch.setattr(store, '_transaction', orig_tx)
        assert ok_del is False and del_taken[0] is True
        with store.engine.connect() as conn:
            del_quotes = conn.scalars(select(chunks_table.c.quote).where(chunks_table.c.document_id == 'doc-del-race')).all()
        assert len(del_quotes) == 15 and all('Worker B' in q for q in del_quotes)
    finally:
        store.close()


def test_qa_p0_2_gc_two_phase_deleting_preserves_disabled_fallback_pinned_turns_and_grace(tmp_path, monkeypatch):
    from preflight_ai.platform.qa_index_store import documents as documents_table

    clock = [1000.0]
    monkeypatch.setattr(IndexStore, '_now', lambda self, conn: clock[0])
    dsn = f'sqlite:///{(tmp_path / "p0_2_gc.db").as_posix()}'
    idx_store = IndexStore(dsn, initialize=True)
    turn_store = TurnStore(dsn, initialize=True)
    provider = _MemProvider()
    try:
        turn_store.complete_faq_sync()
        qa = Knowledge(idx_store, provider=provider, parser=DocReader(''))

        # (1) Non-deleted disabled doc with v1=completed, v2=failed MUST NEVER GC its highest completed version (v1)!
        f1 = provider.publish('海伦灭火瓶铅封检查标准。', name='m1.txt')
        assert idx_store.sync_item({'document_id': 'doc-dis', 'operation': 'create', 'version': 'v1', 'file_name': 'm1.txt', 'file_url': f1['file_url'], 'category': '手册'})['result'] == 'ok'
        assert idx_store.sync_item({'document_id': 'doc-dis', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        assert qa.once() is True
        while qa.notify_once():
            pass
        # Upload v2 that fails parsing, then disable doc.
        f2 = provider.publish_bytes(b'', name='m1_bad.txt')
        assert idx_store.sync_item({'document_id': 'doc-dis', 'operation': 'update', 'version': 'v3', 'file_name': 'm1_bad.txt', 'file_url': f2['file_url'], 'category': '手册'})['result'] == 'ok'
        claim_v3 = idx_store.claim(30)
        assert idx_store.finish(claim_v3, error={'code': 'PARSE_FAILED', 'message': 'empty'}) is True
        while qa.notify_once():
            pass
        assert idx_store.sync_item({'document_id': 'doc-dis', 'operation': 'disable', 'version': 'v4'})['result'] == 'ok'

        clock[0] = 5000.0
        assert idx_store.gc_old_versions(min_age_seconds=120.0) == 0
        # Re-enabling later cleanly restores v1 with intact chunks!
        assert idx_store.sync_item({'document_id': 'doc-dis', 'operation': 'enable', 'version': 'v5'})['result'] == 'ok'
        assert qa.search(qa.snapshot(), '海伦灭火瓶铅封')

        # (2) Slow v2 activation grace period uses updated_at (completion time), NOT queued_at!
        clock[0] = 6000.0
        qa.submit('doc-slow', 'v1', provider.publish('第一版氧气瓶检查规范。', name='s.txt'))
        assert qa.once() is True
        while qa.notify_once():
            pass
        clock[0] = 6010.0  # v2 queued at t=6010
        qa.submit('doc-slow', 'v2', provider.publish('第二版氧气瓶检查规范。', name='s.txt'))
        clock[0] = 6500.0  # v2 finishes 490s later at t=6500!
        assert qa.once() is True
        while qa.notify_once():
            pass
        clock[0] = 6510.0  # Only 10s after v2 completed -> MUST NOT GC v1 yet!
        assert idx_store.gc_old_versions(min_age_seconds=300.0) == 0

        # (3) Active unfinished turn pinning v1 via qa_index_snapshots protects v1 even PAST grace period!
        clock[0] = 7000.0  # Now 500s past v2 completion
        turns = Turns(turn_store, knowledge=qa, model=no_model)
        # Inject an unfinished turn pinning ('doc-slow', 1) via snapshot table.
        turn_store.submit(SESSION, 'req-pin-v1', '氧气瓶检查？', {'scope': [['doc-slow', 1, 's.txt']]}, 120, qa_turns._timeout)
        pinned = turn_store.active_pinned_versions()
        assert ('doc-slow', 1) in pinned
        assert idx_store.gc_old_versions(min_age_seconds=300.0, exclude_versions=pinned) == 0
        # Complete the turn -> pinned set clears -> GC now cleans v1!
        claim_t = turn_store.claim(30, qa_turns._timeout)
        turn_store.finish(claim_t, [('done', {'request_id': 'req-pin-v1', 'status': 'unsupported', 'answer': '无'})])
        assert ('doc-slow', 1) not in turn_store.active_pinned_versions()

        # (4) Two-phase 'deleting' state: simulate crash mid-delete -> status='deleting' is invisible to search/enable & resumed on next GC!
        orig_del = idx_store._delete_version_rows_batched

        def crash_during_delete(*a, **kw):
            raise RuntimeError('simulated worker crash mid-GC')

        monkeypatch.setattr(idx_store, '_delete_version_rows_batched', crash_during_delete)
        with pytest.raises(RuntimeError, match='simulated worker crash'):
            idx_store.gc_old_versions(min_age_seconds=300.0, exclude_versions=turn_store.active_pinned_versions())
        monkeypatch.setattr(idx_store, '_delete_version_rows_batched', orig_del)

        with idx_store.engine.connect() as conn:
            st = conn.scalar(select(versions_table.c.status).where(versions_table.c.document_id == 'doc-slow', versions_table.c.version == 1))
            assert st == 'deleting'
            # _eligible_versions MUST never select 'deleting' versions!
            assert idx_store._eligible_versions(conn, [('doc-slow', 1)]) == []
        # Next GC pass resumes and finishes deleting ('doc-slow', 1) even with huge min_age_seconds!
        assert idx_store.gc_old_versions(min_age_seconds=999999.0) == 1
        with idx_store.engine.connect() as conn:
            assert conn.scalar(select(versions_table.c.version).where(versions_table.c.document_id == 'doc-slow', versions_table.c.version == 1)) is None

        # (5) Deleted doc ALSO respects grace period (updated_at set at delete time).
        clock[0] = 8000.0
        f_del1 = provider.publish('待删文档第一版内容。', name='del.txt')
        assert idx_store.sync_item({'document_id': 'doc-del', 'operation': 'create', 'version': 'v1', 'file_name': 'del.txt', 'file_url': f_del1['file_url'], 'category': '手册'})['result'] == 'ok'
        assert idx_store.sync_item({'document_id': 'doc-del', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        assert qa.once() is True
        while qa.notify_once():
            pass
        clock[0] = 8010.0
        f_del2 = provider.publish('待删文档第二版内容。', name='del2.txt')
        assert idx_store.sync_item({'document_id': 'doc-del', 'operation': 'update', 'version': 'v3', 'file_name': 'del2.txt', 'file_url': f_del2['file_url'], 'category': '手册'})['result'] == 'ok'
        clock[0] = 8500.0  # Delete executed at t=8500 while v3 was still pending
        assert idx_store.sync_item({'document_id': 'doc-del', 'operation': 'delete', 'version': 'v4'})['result'] == 'ok'
        clock[0] = 8505.0  # Only 5s after delete -> MUST NOT GC v1 yet!
        assert idx_store.gc_old_versions(min_age_seconds=300.0) == 0
        clock[0] = 8850.0  # 350s after delete -> v1 IS cleaned!
        assert idx_store.gc_old_versions(min_age_seconds=300.0) == 1
        with idx_store.engine.connect() as conn:
            assert conn.scalar(select(documents_table.c.deleted).where(documents_table.c.document_id == 'doc-del')) is True
            assert conn.scalar(select(versions_table.c.version).where(versions_table.c.document_id == 'doc-del', versions_table.c.version == 1)) is None

        # (6) qa_worker.serve wires turn_store.active_pinned_versions() into index_store.gc_old_versions(exclude_versions=...).
        seen_gc_kwargs: list[dict] = []
        gc_called = Event()

        class _SpyIdxStore:
            engine = None

            def gc_old_versions(self, *, min_age_seconds, exclude_versions=()):
                seen_gc_kwargs.append({'min_age_seconds': min_age_seconds, 'exclude_versions': set(exclude_versions)})
                gc_called.set()
                return 0

        class _SpyTurnStore:
            engine = None

            def active_pinned_versions(self):
                return {('doc-pinned', 7)}

        class _SpyTurns:
            turn_timeout_seconds = 120
            store = _SpyTurnStore()

            def once(self):
                return False

        class _SpyKnowledge:
            embed = None
            store = _SpyIdxStore()

            def once(self):
                return False

            def notify_once(self):
                return False

        stop_w = Event()
        from threading import Thread as _Thread
        t_w = _Thread(target=qa_worker.serve, args=(stop_w,), kwargs={'turns': _SpyTurns(), 'knowledge': _SpyKnowledge(), 'poll_seconds': 0.02}, daemon=True)
        t_w.start()
        try:
            assert gc_called.wait(timeout=3.0)
        finally:
            stop_w.set()
            t_w.join(timeout=3.0)
        assert seen_gc_kwargs and seen_gc_kwargs[0]['exclude_versions'] == {('doc-pinned', 7)}
    finally:
        idx_store.close()
        turn_store.close()


def test_qa_p1_2_sse_hub_tolerates_turn_error_503_through_real_turns_events_batch(tmp_path, monkeypatch):
    dsn = f'sqlite:///{(tmp_path / "p1_2_sse.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        store.complete_faq_sync()
        real_turns = Turns(store, knowledge=StubKnowledge(scope=[['d', 1, 'm.txt']], evidence=[EVIDENCE]), model=no_model)
        real_turns.submit(ask('sse-real-1', '测试瞬断恢复？'))
        claim = store.claim(30, qa_turns._timeout)
        store.finish(claim, [('done', {'request_id': 'sse-real-1', 'status': 'supported', 'answer': '恢复成功'})])

        orig_events_batch = store.events_batch
        calls = [0]

        def flaky_store_events_batch(keys, timeout_frame=None):
            calls[0] += 1
            if calls[0] <= 2:
                # Real Turns.events_batch catches SQLAlchemyError and converts it to TurnError(503, 'SERVICE_UNAVAILABLE')!
                raise OperationalError('SELECT', {}, Exception('ob transient disconnect'))
            return orig_events_batch(keys, timeout_frame)

        monkeypatch.setattr(store, 'events_batch', flaky_store_events_batch)

        async def _run():
            # Case A: 2 transient errors -> TurnError(503, SERVICE_UNAVAILABLE) -> hub retries and succeeds on 3rd!
            hub = TurnStreamHub(real_turns, poll_seconds=0.02)
            try:
                slot = hub.register((SESSION, 'sse-real-1'), immediate=True)
                await asyncio.wait_for(slot.event.wait(), timeout=3.0)
                assert slot.error is None
                assert slot.done is True
                assert calls[0] == 3
                hub.unregister(slot)
            finally:
                hub.close()

            # Case B: Non-transient TurnError (e.g. 422 INVALID_REQUEST) fails immediately on 1st attempt!
            nt_calls = [0]

            class _NonTransientTurns:
                def events_batch(self, keys):
                    nt_calls[0] += 1
                    raise TurnError(422, 'INVALID_REQUEST', 'bad')

            hub_nt = TurnStreamHub(_NonTransientTurns(), poll_seconds=0.02)
            try:
                slot_nt = hub_nt.register((SESSION, 'sse-nt'), immediate=True)
                await asyncio.wait_for(slot_nt.event.wait(), timeout=3.0)
                assert isinstance(slot_nt.error, TurnError) and slot_nt.error.status == 422
                assert nt_calls[0] == 1
                hub_nt.unregister(slot_nt)
            finally:
                hub_nt.close()

        asyncio.run(_run())
    finally:
        store.close()


def test_qa_p1_3_smaller_batches_batched_backfill_and_bounded_lex_cache(tmp_path, monkeypatch):
    from preflight_ai.platform import qa_index_store as qis

    assert qis._STAGE_COMMIT_BATCH == 100
    assert qis._GC_DELETE_BATCH == 100
    assert qis._LEX_CACHE_MAX_CHUNKS <= 15_000
    assert qis._LEX_CACHE_MAX_POSTINGS <= 6_000_000

    # Verify ensure_schema() postings backfill commits in bounded 100-chunk transactions!
    dsn = f'sqlite:///{(tmp_path / "p1_3_bf.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    try:
        assert store.sync_item({
            'document_id': 'doc-bf', 'operation': 'create', 'version': 'v1',
            'file_name': 'bf.txt', 'file_url': 'https://files.test/bf.txt', 'category': '手册',
        })['result'] == 'ok'
        assert store.sync_item({'document_id': 'doc-bf', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        claim = store.claim(60)
        recs = [
            _record({'quote': f'第{i:03d}条 客舱安全核对条目 uniquetok{i}。', 'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1}}, 'txt')
            for i in range(250)
        ]
        assert store.finish(claim, records=recs, actual_format='txt') is True

        # Wipe postings and reset postings_ready=FALSE to trigger upgrade backfill.
        with store.engine.begin() as conn:
            conn.execute(postings_table.delete())
            conn.execute(text("UPDATE icc_ai_qa_version SET postings_ready = FALSE WHERE document_id = 'doc-bf'"))

        orig_tx = store._transaction
        tx_counter = [0]

        from contextlib import contextmanager as _cm

        @_cm
        def counting_tx():
            tx_counter[0] += 1
            with orig_tx() as conn:
                yield conn

        monkeypatch.setattr(store, '_transaction', counting_tx)
        store.ensure_schema()
        monkeypatch.setattr(store, '_transaction', orig_tx)

        # 1 DDL tx + 1 list-missing tx + 3 batched backfill txs (100 + 100 + 50) = 5 txs!
        assert tx_counter[0] >= 5
        with store.engine.connect() as conn:
            ready = conn.scalar(text("SELECT postings_ready FROM icc_ai_qa_version WHERE document_id = 'doc-bf'"))
            assert bool(ready) is True
        # Cold L2 search finds chunks from batch 1, batch 2, and batch 3!
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
            store._lex_cache_postings = 0
        for target in ('uniquetok0', 'uniquetok150', 'uniquetok249'):
            hits = store.lexical([('doc-bf', 1)], [target], 3, query_text=target)
            assert hits and target in hits[0]['quote']

        # Verify L1 lexical cache evicts when posting_count exceeds _LEX_CACHE_MAX_POSTINGS.
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 50)
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
            store._lex_cache_postings = 0
        assert store._put_lexical_cache(('d1', 1), {'count': 1, 'posting_count': 30, 'total_chars': 10, 'rows': (), 'postings': {}}) is True
        assert store._put_lexical_cache(('d2', 1), {'count': 1, 'posting_count': 30, 'total_chars': 10, 'rows': (), 'postings': {}}) is True
        with store._cache_lock:
            assert list(store._lex_cache.keys()) == [('d2', 1)]
            assert store._lex_cache_postings == 30
        assert store._put_lexical_cache(('d3', 1), {'count': 1, 'posting_count': 60, 'total_chars': 10, 'rows': (), 'postings': {}}) is False
    finally:
        store.close()


def test_qa_p2_1_and_p3_1_ascii_synonym_boundaries_custom_parent_and_empty_dict(tmp_path):
    # QA-P2-1(a): ASCII abbreviations must NOT trigger inside unrelated English words.
    w_sb, _, _ = query_terms_with_weights('seatbelt check')
    assert '应急定位发射机' not in w_sb
    w_max, _, _ = query_terms_with_weights('maximum weight')
    assert '无陪儿童' not in w_max and '无人陪伴儿童' not in w_max
    w_eq, _, _ = query_terms_with_weights('equipped kit')
    assert '便携式电子设备' not in w_eq

    # Real standalone abbreviations DO trigger cleanly.
    w_ok, _, _ = query_terms_with_weights('什么是ELT、UM旅客和PED设备规定')
    assert '应急定位发射机' in w_ok
    assert '无陪儿童' in w_ok
    assert '便携式电子设备' in w_ok

    # QA-P2-1(b): Custom synonym key split by jieba keeps parent = key (NOT ordered_primary[0]) so matching first primary never zeroes synonym!
    words, weights, parents = query_terms_with_weights(
        '客舱乘务员遇客舱暗火怎么办',
        synonyms={'客舱暗火': ['隐蔽火源']},
    )
    assert '隐蔽火源' in words
    assert parents['隐蔽火源'] == '客舱暗火'

    # End-to-end scoring check: chunk with both '客舱乘务员' and '隐蔽火源' outranks chunk with only '客舱乘务员'!
    store = IndexStore(f'sqlite:///{(tmp_path / "p2_1.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=DocReader(''), synonyms={'客舱暗火': ['隐蔽火源']})
        qa.submit('m-decoy', 'v1', provider.publish('客舱乘务员航前应核对个人证照与制服规范。', name='decoy.txt'))
        qa.submit('m-real', 'v1', provider.publish('客舱乘务员发现隐蔽火源时，立即定位并持续使用海伦灭火瓶扑救。', name='real.txt'))
        assert qa.once() is True and qa.once() is True
        hits = qa.search(qa.snapshot(), '客舱乘务员遇客舱暗火怎么办')
        assert hits and hits[0]['document_id'] == 'm-real'
    finally:
        store.close()

    # QA-P3-1: empty dict synonyms={} preserves built-in DEFAULT_QA_SYNONYMS instead of wiping them!
    w_empty, _, _ = query_terms_with_weights('充电宝携带规定', synonyms={})
    assert '移动电源' in w_empty


def test_qa_p2_2_sync_item_create_and_ensure_fresh_faq_ready_self_heal(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "p2_2.db").as_posix()}'
    store = TurnStore(dsn, initialize=True, legacy_cutover=False)
    try:
        # 1. Single sync_item(create, publish=True) on fresh DB must NOT leave head2(etag=NULL)!
        assert store.sync_item({
            'faq_id': 'f-create', 'version': 'v1', 'operation': 'create',
            'question': '初始未启用问题？', 'answer': '初始答案。',
        })['result'] == 'ok'
        etag1, rev1 = store.faq_head()
        assert etag1 is not None and rev1 >= 1
        assert store.current_faq() == []
        assert store.faq_readiness() == (etag1, 0)

        # 2. Same for update on a disabled FAQ when head2.etag is NULL (e.g. after begin_faq_sync on legacy DB).
        with store.engine.begin() as conn:
            conn.execute(faq_head.update().where(faq_head.c.head_slot == 2).values(etag=None))
        assert store.sync_item({
            'faq_id': 'f-create', 'version': 'v2', 'operation': 'update',
            'question': '修订未启用问题？', 'answer': '修订答案。',
        })['result'] == 'ok'
        assert store.faq_head()[0] is not None

        # 3. ensure_fresh_faq_ready self-heals when active_etag is non-NULL but its qa_faq_snapshots row was deleted!
        assert store.sync_item({'faq_id': 'f-create', 'version': 'v3', 'operation': 'enable'})['result'] == 'ok'
        active_etag = store.faq_head()[0]
        assert active_etag is not None
        assert store.ensure_fresh_faq_ready() is False  # Already healthy -> no-op
        with store.engine.begin() as conn:
            conn.execute(faq_snapshots.delete().where(faq_snapshots.c.etag == active_etag))
        with store._faq_cache_lock:
            store._faq_cache = None
            store._faq_by_etag.clear()
        assert store.faq_readiness() == (None, 0)
        assert store.ensure_fresh_faq_ready() is True  # Self-healed missing snapshot row!
        assert store.faq_readiness() == (active_etag, 1)
    finally:
        store.close()


def test_qa_p3_7_prewarm_backoff_shutdown_doc_sync_sort_readiness_and_none_pinned(tmp_path, monkeypatch):
    # (a) qa-faq-embed-prewarm backs off on embedding failure AND does not block serve() shutdown!
    monkeypatch.setattr(qa_worker, '_FAQ_EMBED_PREWARM_INTERVAL_SECONDS', 0.05)
    prewarm_times: list[float] = []
    prewarm_blocked = Event()
    prewarm_release = Event()

    class _FailThenBlockTurns:
        turn_timeout_seconds = 120
        store = None

        def once(self):
            return False

        def precompute_faq_embeddings(self, *, block=False, raise_on_error=False):
            prewarm_times.append(monotonic())
            if len(prewarm_times) <= 2:
                if raise_on_error:
                    raise RuntimeError('embedding service 503')
                return False
            prewarm_blocked.set()
            prewarm_release.wait(timeout=10.0)
            return True

    class _DummyEmbedKnowledge:
        embed = object()
        store = None

        def once(self):
            return False

        def notify_once(self):
            return False

    stop = Event()
    from threading import Thread as _Thread
    worker_thread = _Thread(
        target=qa_worker.serve,
        args=(stop,),
        kwargs={'turns': _FailThenBlockTurns(), 'knowledge': _DummyEmbedKnowledge(), 'poll_seconds': 0.02},
        daemon=True,
    )
    worker_thread.start()
    try:
        assert prewarm_blocked.wait(timeout=3.0)
        assert len(prewarm_times) >= 3
        # Verify backoff grew between attempt 1->2 (~0.05s) and attempt 2->3 (~0.10s).
        assert (prewarm_times[2] - prewarm_times[1]) > (prewarm_times[1] - prewarm_times[0]) * 1.2
        t_stop = monotonic()
        stop.set()
        worker_thread.join(timeout=4.0)
        assert not worker_thread.is_alive()
        # Even though prewarm is blocked for 10s, serve() exits within ~2s bounded join!
        assert (monotonic() - t_stop) < 3.5
    finally:
        stop.set()
        prewarm_release.set()
        worker_thread.join(timeout=2.0)

    # (b) IndexStore.sync_batch locks distinct document_ids in sorted order and preserves caller receipt order!
    dsn = f'sqlite:///{(tmp_path / "p3_7_sync.db").as_posix()}'
    idx_store = IndexStore(dsn, initialize=True)
    try:
        applied: list[tuple[str, str]] = []

        def apply_doc(conn, item):
            applied.append((item['document_id'], item['version']))
            return idx_store.sync_item_in_tx(conn, item)

        doc_batch = [
            {'document_id': 'doc-z', 'version': 'v1', 'operation': 'create', 'file_name': 'z.txt', 'file_url': 'https://files.test/z.txt', 'category': '手册'},
            {'document_id': 'doc-a', 'version': 'v1', 'operation': 'create', 'file_name': 'a.txt', 'file_url': 'https://files.test/a.txt', 'category': '手册'},
            {'document_id': 'doc-z', 'version': 'v2', 'operation': 'enable'},
            {'document_id': 'doc-m', 'version': 'v1', 'operation': 'create', 'file_name': 'm.txt', 'file_url': 'https://files.test/m.txt', 'category': '手册'},
            {'document_id': 'doc-a', 'version': 'v2', 'operation': 'enable'},
        ]
        receipts = idx_store.sync_batch(doc_batch, apply_doc)
        assert applied == [
            ('doc-a', 'v1'), ('doc-a', 'v2'),
            ('doc-m', 'v1'),
            ('doc-z', 'v1'), ('doc-z', 'v2'),
        ]
        assert [(r['document_id'], r['version'], r['result']) for r in receipts] == [
            ('doc-z', 'v1', 'ok'),
            ('doc-a', 'v1', 'ok'),
            ('doc-z', 'v2', 'ok'),
            ('doc-m', 'v1', 'ok'),
            ('doc-a', 'v2', 'ok'),
        ]
    finally:
        idx_store.close()

    # (c) qa_api.py fallback /readiness checks total_doc_count == 0 before reporting faq_only!
    from types import SimpleNamespace as _NS
    settings = Settings(
        _env_file=None,
        service_token='sop-tok',
        qa_enabled=True,
        qa_service_token='qa-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
    )
    stub_turns = _NS(store=_NS(faq_readiness=lambda: ('push:1', 2), engine=None))
    stub_knowledge_disabled = _NS(readiness_stats=lambda: {'active_doc_count': 0, 'processing_doc_count': 0, 'failed_doc_count': 0, 'total_doc_count': 1})
    app_disabled = create_qa_app(settings, stub_turns, stub_knowledge_disabled)
    with TestClient(app_disabled) as client:
        r = client.get('/readiness', headers={'Authorization': 'Bearer qa-tok'}).json()
        assert r['ready'] is False and r['detail'] == 'no_active_documents'

    stub_knowledge_zero = _NS(readiness_stats=lambda: {'active_doc_count': 0, 'processing_doc_count': 0, 'failed_doc_count': 0, 'total_doc_count': 0})
    app_faq_only = create_qa_app(settings, stub_turns, stub_knowledge_zero)
    with TestClient(app_faq_only) as client:
        r2 = client.get('/readiness', headers={'Authorization': 'Bearer qa-tok'}).json()
        assert r2['ready'] is True and r2['detail'] == 'faq_only'

    # (d) Turns._process with claim['inputs'] = None raises _TurnFailure('KNOWLEDGE_NOT_READY') instead of TypeError!
    turn_store = TurnStore(f'sqlite:///{(tmp_path / "p3_7_pin.db").as_posix()}', initialize=True)
    try:
        turn_store.complete_faq_sync()
        t_svc = Turns(turn_store, knowledge=StubKnowledge(scope=None, evidence=[]), model=no_model)
        claim_none_inputs = {
            'session_id': SESSION,
            'request_id': 'req-none-pin',
            'question': '完全未命中的问题？',
            'inputs': None,
            'events': [['progress', {'stage': 'document_search'}]],
            'faq_etag': turn_store.faq_head()[0],
            'position': 1,
        }
        with pytest.raises(qa_turns._TurnFailure) as err:
            t_svc._process(claim_none_inputs)
        assert err.value.code == 'KNOWLEDGE_NOT_READY'
    finally:
        turn_store.close()


# ── Review Round 2 regressions (QA-R2-P1-1, QA-R2-P3-2) ──────────────────────


def _seed_4_docs_3_chunks_each(store: IndexStore) -> list[tuple[str, int]]:
    scope: list[tuple[str, int]] = []
    for i in range(1, 5):
        doc_id = f'thrash-doc-{i}'
        res = store.sync_item({
            'document_id': doc_id, 'version': 'v1', 'operation': 'create',
            'file_name': f'manual_{i}.txt', 'file_url': f'https://files.example.test/{doc_id}',
            'category': 'manual', 'sequence': i,
        })
        assert res['result'] == 'ok'
        claim = store.claim(120)
        assert claim is not None
        recs = [
            _record(
                {'quote': f'手册{i}第{j}条：客舱锂电池起火应急处置与灭火瓶检查规范。', 'locator': {'format': 'txt', 'start_line': j, 'end_line': j, 'section': f'{i}.{j}'}},
                'txt',
                file_name=f'manual_{i}.txt',
            )
            for j in range(1, 4)
        ]
        assert store.finish(claim, records=recs, actual_format='txt') is True
        scope.append((doc_id, 1))
    return scope


def test_qa_r2_p1_1_no_l1_thrashing_across_all_4_oversized_scenarios(tmp_path, monkeypatch):
    """QA-R2-P1-1: Oversized chunks/postings gracefully stay on L2 with ZERO thrashing across all 4 scenarios."""
    from preflight_ai.platform import qa_index_store as qis

    q_words = ['锂电池', '灭火瓶', '应急']

    def _clear_l1(store: IndexStore) -> None:
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
            store._lex_cache_postings = 0
            store._lex_oversized.clear()
            store._lex_ver_postings.clear()

    def _wrap_warm_counter(store: IndexStore) -> list[tuple[str, int]]:
        warm_calls: list[tuple[str, int]] = []
        orig = store._warm_one_lexical_version

        def counted(key, **kw):
            warm_calls.append(key)
            return orig(key, **kw)

        monkeypatch.setattr(store, '_warm_one_lexical_version', counted)
        return warm_calls

    # Scenario 1: Single doc exceeds MAX_POSTINGS (MAX_CHUNKS=100, MAX_POSTINGS=20)
    store1 = IndexStore(f'sqlite:///{(tmp_path / "s1.db").as_posix()}', initialize=True)
    try:
        scope = _seed_4_docs_3_chunks_each(store1)
        _clear_l1(store1)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 20)
        calls = _wrap_warm_counter(store1)

        # Query 1 discovers oversized version once; Queries 2 and 3 MUST trigger 0 warmup loads!
        assert store1.lexical(scope, q_words, 5)
        assert store1.wait_lexical_warmup(5.0)
        after_q1 = len(calls)
        assert after_q1 == 1
        assert len(store1._lex_cache) == 0
        assert len(store1._lex_oversized) >= 1

        for _ in range(2):
            assert store1.lexical(scope, q_words, 5)
            assert store1.wait_lexical_warmup(5.0)
        assert len(calls) == after_q1, f'Scenario 1 thrashed: calls={calls}'

        # Invalidation & close clear _lex_oversized and _lex_ver_postings.
        first_key = calls[0]
        store1._invalidate_version_cache(*first_key)
        assert first_key not in store1._lex_oversized
        assert first_key not in store1._lex_ver_postings
    finally:
        store1.close()
    assert not store1._lex_oversized and not store1._lex_ver_postings

    # Scenario 2: Multi-doc total postings exceeds limit, chunks do NOT (MAX_CHUNKS=100, MAX_POSTINGS=70)
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
    store2 = IndexStore(f'sqlite:///{(tmp_path / "s2.db").as_posix()}', initialize=True)
    try:
        scope = _seed_4_docs_3_chunks_each(store2)
        with store2._cache_lock:
            per_doc = [int(store2._lex_cache[k]['posting_count']) for k in scope]
        # Set MAX_POSTINGS so 2 docs fit, 3 docs overflow!
        two_doc_cap = per_doc[0] + per_doc[1] + 2
        assert two_doc_cap < sum(per_doc[:3])
        _clear_l1(store2)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', two_doc_cap)
        calls = _wrap_warm_counter(store2)

        assert store2.lexical(scope, q_words, 5)
        assert store2.wait_lexical_warmup(5.0)
        after_q1 = len(calls)
        assert after_q1 <= 3  # Stops immediately once 3rd doc pushes scope sum over cap (4th doc untouched!)
        assert len(store2._lex_cache) == 2

        # Queries 2, 3, 4 MUST trigger ZERO additional warmup loads!
        for _ in range(3):
            assert store2.lexical(scope, q_words, 5)
            assert store2.wait_lexical_warmup(5.0)
        assert len(calls) == after_q1, f'Scenario 2 thrashed: calls={calls}'

        # Sub-scope of the 2 cached docs STILL gets an L1 hit without touching L2!
        cached_subscope = list(store2._lex_cache.keys())
        assert len(cached_subscope) == 2
        assert store2.lexical(cached_subscope, q_words, 5)
        assert len(calls) == after_q1
    finally:
        store2.close()

    # Scenario 3: Multi-doc total chunks exceeds limit (MAX_CHUNKS=6, MAX_POSTINGS=10000)
    store3 = IndexStore(f'sqlite:///{(tmp_path / "s3.db").as_posix()}', initialize=True)
    try:
        scope = _seed_4_docs_3_chunks_each(store3)
        _clear_l1(store3)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 6)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
        calls = _wrap_warm_counter(store3)

        for _ in range(4):
            assert store3.lexical(scope, q_words, 5)
            assert store3.wait_lexical_warmup(5.0)
        assert len(calls) == 0, f'Scenario 3 thrashed: calls={calls}'
        assert len(store3._lex_cache) == 0
    finally:
        store3.close()

    # Scenario 4: Startup warm_active_lexical_cache() stops cleanly without evicting warmed docs
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
    store4 = IndexStore(f'sqlite:///{(tmp_path / "s4.db").as_posix()}', initialize=True)
    try:
        scope = _seed_4_docs_3_chunks_each(store4)
        for doc_id, _ in scope:
            assert store4.sync_item({'document_id': doc_id, 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        with store4._cache_lock:
            per_doc = [int(store4._lex_cache[k]['posting_count']) for k in scope]
        two_doc_cap = per_doc[0] + per_doc[1] + 2
        _clear_l1(store4)

        # 4a) Chunks over limit -> returns 0 immediately without touching DB
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 6)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
        calls_a = _wrap_warm_counter(store4)
        assert store4.warm_active_lexical_cache() == 0
        assert len(calls_a) == 0

        # 4b) Postings over limit -> warms 2 docs, stops on 3rd without evicting 1st/2nd, never loads 4th!
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', two_doc_cap)
        calls_b = _wrap_warm_counter(store4)
        warmed = store4.warm_active_lexical_cache()
        assert warmed == 2
        assert len(store4._lex_cache) == 2
        assert len(calls_b) == 3  # d1, d2 cached; d3 probed & rejected without eviction; d4 skipped!
        # Second call returns 0 immediately (known total postings already exceeds cap).
        assert store4.warm_active_lexical_cache() == 0
        assert len(calls_b) == 3
    finally:
        store4.close()


def test_qa_r2_p3_2_caps_lazy_recheck_and_gc_deadlock_1213_retry(tmp_path, monkeypatch):
    """QA-R2-P3-2: _caps() lazily picks up updated_at added later; Phase 2 GC retries MySQL/OB deadlock 1213."""
    from preflight_ai.platform import qa_index_store as qis

    # (a) Lazy re-check when updated_at was previously cached False (e.g. api started before migrate/worker)
    dsn = f'sqlite:///{(tmp_path / "caps_recheck.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    try:
        monkeypatch.setattr(qis, '_SCHEMA_CAPS_RECHECK_SECONDS', 0.0)
        with store._schema_caps_lock:
            store._schema_caps = {
                'stats': True,
                'pgvector': False,
                'postings': True,
                'embedding_blob': True,
                'updated_at': False,
            }
            store._schema_caps_checked_at = 0.0
        with store.engine.connect() as conn:
            refreshed = store._caps(conn)
        assert refreshed['updated_at'] is True

        # (b) Transient MySQL/OB deadlock 1213 during Phase 2 GC batch delete retries cleanly and succeeds!
        scope = _seed_4_docs_3_chunks_each(store)
        doc_id, ver = scope[0]
        attempts = [0]
        orig_tx = store._transaction

        class _DeadlockOnce:
            def __init__(self):
                self._cm = orig_tx()

            def __enter__(self):
                attempts[0] += 1
                if attempts[0] <= 2:
                    raise OperationalError(
                        'DELETE FROM icc_ai_qa_posting',
                        {},
                        Exception(1213, 'Deadlock found when trying to get lock; try restarting transaction'),
                    )
                return self._cm.__enter__()

            def __exit__(self, exc_type, exc, tb):
                return self._cm.__exit__(exc_type, exc, tb)

        monkeypatch.setattr(qis, 'sleep', lambda _s: None)
        monkeypatch.setattr(store, '_transaction', lambda: _DeadlockOnce())
        assert store._delete_version_rows_batched(doc_id, ver, has_postings=True, batch_size=2) is True
        assert attempts[0] >= 4  # 2 deadlocks retried + actual batch deletes succeeded
        with store.engine.connect() as conn:
            rem_chunks = conn.scalar(
                select(func.count()).select_from(chunks_table).where(
                    chunks_table.c.document_id == doc_id, chunks_table.c.version == ver,
                )
            )
            rem_postings = conn.scalar(
                select(func.count()).select_from(postings_table).where(
                    postings_table.c.document_id == doc_id, postings_table.c.version == ver,
                )
            )
        assert rem_chunks == 0 and rem_postings == 0
    finally:
        store.close()


# ── Review Round 3 regression (R3-P3-2) ──────────────────────────────────────


def test_r3_p3_2_warm_active_lexical_cache_ignores_stale_inactive_entries_in_budget(tmp_path, monkeypatch):
    """R3-P3-2: Stale inactive cached versions must not prematurely break warm_active_lexical_cache()."""
    from preflight_ai.platform import qa_index_store as qis

    def _clear_l1(store: IndexStore) -> None:
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
            store._lex_cache_postings = 0
            store._lex_oversized.clear()
            store._lex_ver_postings.clear()

    def _seed_2_active_docs(store: IndexStore) -> list[tuple[str, int]]:
        scope: list[tuple[str, int]] = []
        for idx in range(2):
            doc_id = f'r3-active-{idx}'
            assert store.sync_item({
                'document_id': doc_id, 'operation': 'create', 'version': 'v1',
                'file_name': f'{doc_id}.txt', 'file_url': f'https://files.test/{doc_id}.txt', 'category': '手册',
            })['result'] == 'ok'
            assert store.sync_item({'document_id': doc_id, 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
            claim = store.claim(60)
            assert claim is not None
            recs = [
                {
                    'quote': f'文档{idx}第{j}段 锂电池海伦灭火瓶应急处置细则。',
                    'locator': {'format': 'txt', 'start_line': j + 1, 'end_line': j + 1},
                    'terms': f' 锂电池 灭火瓶 应急 处置 细则 d{idx}t{j}a d{idx}t{j}b ',
                    'embedding': None,
                }
                for j in range(3)
            ]
            assert store.finish(claim, records=recs, actual_format='txt') is True
            scope.append((doc_id, 1))
        return scope

    # Case 1: Stale inactive entry pushes global _lex_cache_postings to MAX_POSTINGS after warming doc 0.
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
    store1 = IndexStore(f'sqlite:///{(tmp_path / "r3_postings.db").as_posix()}', initialize=True)
    try:
        active_scope = _seed_2_active_docs(store1)
        with store1._cache_lock:
            p0 = int(store1._lex_cache[active_scope[0]]['posting_count'])
            p1 = int(store1._lex_cache[active_scope[1]]['posting_count'])
        cap_postings = p0 + p1 + 2
        stale_postings = cap_postings - p0  # stale + p0 == cap_postings (would break old check!)
        assert stale_postings > 0

        _clear_l1(store1)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', cap_postings)
        with store1._cache_lock:
            store1._lex_cache[('stale-inactive', 1)] = {'count': 1, 'posting_count': stale_postings}
            store1._lex_cache_chunks = 1
            store1._lex_cache_postings = stale_postings

        warmed = store1.warm_active_lexical_cache()
        assert warmed == 2
        with store1._cache_lock:
            assert set(active_scope) <= set(store1._lex_cache.keys())
            assert ('stale-inactive', 1) not in store1._lex_cache
            assert store1._lex_cache_postings == p0 + p1
    finally:
        store1.close()

    # Case 2: Stale inactive entry pushes global _lex_cache_chunks to MAX_CHUNKS after warming doc 0.
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', 100)
    monkeypatch.setattr(qis, '_LEX_CACHE_MAX_POSTINGS', 10_000)
    store2 = IndexStore(f'sqlite:///{(tmp_path / "r3_chunks.db").as_posix()}', initialize=True)
    try:
        active_scope = _seed_2_active_docs(store2)
        cap_chunks = 6  # 3 chunks * 2 active docs
        _clear_l1(store2)
        monkeypatch.setattr(qis, '_LEX_CACHE_MAX_CHUNKS', cap_chunks)
        with store2._cache_lock:
            store2._lex_cache[('stale-chunks', 1)] = {'count': 3, 'posting_count': 1}
            store2._lex_cache_chunks = 3
            store2._lex_cache_postings = 1

        warmed = store2.warm_active_lexical_cache()
        assert warmed == 2
        with store2._cache_lock:
            assert set(active_scope) <= set(store2._lex_cache.keys())
            assert ('stale-chunks', 1) not in store2._lex_cache
            assert store2._lex_cache_chunks == 6
    finally:
        store2.close()

