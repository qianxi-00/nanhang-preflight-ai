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
    turns = Turns(turn_store, knowledge=knowledge, model=no_model)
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
        assert any('from qa_index_postings' in s for s in sql_seen)
        # Chunk fetch must be narrow PK lookup (IN (...)), not full version scan!
        chunk_sqls = [s for s in sql_seen if 'from qa_index_chunks' in s]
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
