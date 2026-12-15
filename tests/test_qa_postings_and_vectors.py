"""Tests for v1.2.0 persistent QA inverted index (qa_index_postings) and compact float32 embedding_blob storage."""

from __future__ import annotations

import math
import re

import numpy as np
import pytest
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from preflight_ai.modules.qa.knowledge import _record, _terms
from preflight_ai.platform import qa_index_store, qa_migration, qa_turn_store
from preflight_ai.platform.qa_index_store import (
    IndexStore,
    _build_posting_rows,
    _pack_embedding,
    _prepare_chunk_row,
    _unpack_embedding,
    chunks,
    postings,
)


def _norm_vec(values: list[float]) -> list[float]:
    norm = math.hypot(*values)
    return [v / norm for v in values]


def _make_record(quote: str, *, section: str | None = None, clause: str | None = None,
                 page: int = 1, embedding: list[float] | None = None) -> dict:
    locator: dict = {'format': 'pdf', 'page': page}
    if section:
        locator['section'] = section
    if clause:
        locator['clause'] = clause
    rec = _record({'quote': quote, 'locator': locator}, 'pdf')
    rec['embedding'] = embedding
    return rec


def _sync_and_claim(store: IndexStore, document_id: str, *, version: str = 'v1',
                    file_name: str = 'manual.pdf', file_url: str | None = None,
                    enable_version: str | None = 'v2', operation: str = 'create') -> dict:
    url = file_url or f'https://files.example/{document_id}-{version}.pdf'
    assert store.sync_item({
        'document_id': document_id,
        'operation': operation,
        'version': version,
        'file_name': file_name,
        'file_url': url,
        'category': '安全手册',
    })['result'] == 'ok'
    if enable_version is not None:
        assert store.sync_item({
            'document_id': document_id,
            'operation': 'enable',
            'version': enable_version,
        })['result'] == 'ok'
    claim = store.claim(60)
    assert claim is not None
    return claim


# ── 1. Multi-Dialect DDL Compilation & Runtime Schema Check ──────────────────


def test_postings_and_embedding_blob_ddl_compilation_across_dialects(tmp_path):
    dialects = {
        'mysql': mysql_dialect.dialect(),
        'postgresql': pg_dialect.dialect(),
        'sqlite': sqlite_dialect.dialect(),
    }

    # Primary key ordering and InnoDB/OceanBase utf8mb4 key-length compliance (<= 3072 B).
    pk_cols = [c.name for c in postings.primary_key.columns]
    assert pk_cols == ['qa_posting_id']
    uk_cols = [c.name for c in next(c for c in postings.constraints if c.name == 'UK_AI_QA_POST_KEY').columns]
    assert uk_cols == ['term', 'document_id', 'version', 'position']
    assert postings.c.term.type.length == 64
    assert postings.c.document_id.type.length == 128
    # utf8mb4 max 4 bytes/char + 2 * 4-byte INT = 776 bytes << 3072 bytes InnoDB/OceanBase limit.
    innodb_uk_bytes = (postings.c.term.type.length + postings.c.document_id.type.length) * 4 + 4 + 4
    assert innodb_uk_bytes == 776 <= 3072

    for name, dialect in dialects.items():
        postings_ddl = str(CreateTable(postings).compile(dialect=dialect))
        chunks_ddl = str(CreateTable(chunks).compile(dialect=dialect))
        assert 'icc_ai_qa_posting' in postings_ddl
        assert 'PRIMARY KEY (qa_posting_id)' in postings_ddl
        assert 'UK_AI_QA_POST_KEY' in postings_ddl
        assert 'UNIQUE (term, document_id, version, position)' in postings_ddl
        if name == 'mysql':
            assert not re.search(r'\bVARCHAR\b(?!\s*\()', postings_ddl)
            assert 'embedding_blob MEDIUMBLOB' in chunks_ddl
            for idx in postings.indexes:
                idx_ddl = str(CreateIndex(idx).compile(dialect=dialect))
                assert 'IF NOT EXISTS' not in idx_ddl
                assert ' WHERE ' not in idx_ddl.upper()
                assert 'IDX_AI_QA_POST_DOC_VER' in idx_ddl
        elif name == 'postgresql':
            assert 'embedding_blob BYTEA' in chunks_ddl
        else:
            assert 'embedding_blob BLOB' in chunks_ddl

    # check_runtime_schema must remain 100% happy with icc_ai_qa_posting, postings_ready, and embedding_blob.
    dsn = f'sqlite:///{(tmp_path / "runtime_check.db").as_posix()}'
    turn_store = qa_turn_store.TurnStore(dsn, initialize=True)
    index_store = IndexStore(dsn, initialize=True)
    try:
        qa_migration.check_runtime_schema(index_store.engine, require_initialized=True)
        with index_store.engine.connect() as conn:
            insp = inspect(conn)
            assert insp.has_table('icc_ai_qa_posting')
            assert 'postings_ready' in {c['name'] for c in insp.get_columns('icc_ai_qa_version')}
            assert 'embedding_blob' in {c['name'] for c in insp.get_columns('icc_ai_qa_chunk')}
    finally:
        index_store.close()
        turn_store.close()


# ── 2. Ingest Postings Build & Immediate _lex_cache Pre-Warming ──────────────


def test_build_posting_rows_filters_and_computes_tf_and_in_section():
    overlong = 'a' * 65
    exact64 = 'b' * 64
    records = [
        {
            'quote': '锂电池失火时使用海伦灭火瓶，并对锂电池持续降温，遵循 MEL-25 要求。',
            'locator': {'section': '第3章 锂电池应急处置 MEL-25', 'clause': '3.3.1.5'},
            'terms': f' 锂电池 锂电池 灭火瓶 mel-25 3.3.1.5 {overlong} {exact64}   ',
        },
    ]
    rows = _build_posting_rows('doc-1', 1, records)
    by_term = {r['term']: r for r in rows}

    assert overlong not in by_term
    assert exact64 in by_term
    assert by_term['锂电池']['tf'] == 2
    assert by_term['锂电池']['in_section'] is True
    assert by_term['灭火瓶']['tf'] == 1
    assert by_term['灭火瓶']['in_section'] is False
    assert by_term['mel-25']['tf'] == 1
    assert by_term['mel-25']['in_section'] is True
    # Clause token not appearing in quote still gets minimum tf=1.
    assert by_term['3.3.1.5']['tf'] == 1
    assert by_term['3.3.1.5']['in_section'] is False


def test_ingest_builds_postings_across_batches_and_prewarms_lex_cache(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "ingest.db").as_posix()}', initialize=True)
    try:
        claim = _sync_and_claim(store, 'doc-big')
        # Generate > 1000 posting rows to verify multi-batch _POSTING_INSERT_BATCH insertion.
        records = [
            _make_record(
                f'第{i}条 客舱乘务员须核对灭火瓶压力表与氧气瓶压力值，编号 item{i:04d}。',
                section='应急设备检查',
                page=i + 1,
            )
            for i in range(120)
        ]
        assert store.finish(claim, records=records, actual_format='pdf') is True

        with store.engine.connect() as conn:
            posting_count = conn.scalar(select(func.count()).select_from(postings))
            ready_val = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id = 'doc-big' AND version = 1"
            ))
        assert posting_count > 1000
        assert bool(ready_val) is True
        assert ('doc-big', 1) in store._lex_cache

        # First lexical query after finish() must hit pre-warmed L1 _lex_cache with ZERO chunk/posting SQL!
        executed = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            executed.append(statement.lower())

        event.listen(store.engine, 'before_cursor_execute', capture)
        try:
            hits = store.lexical([('doc-big', 1)], ['灭火瓶', 'item0042'], 5, query_text='灭火瓶 item0042')
        finally:
            event.remove(store.engine, 'before_cursor_execute', capture)

        assert hits and hits[0]['position'] == 42
        assert all('icc_ai_qa_chunk' not in sql and 'icc_ai_qa_posting' not in sql for sql in executed)
    finally:
        store.close()


# ── 3. L1 vs L2 Cold-Restart Exact Ranking Equivalence ───────────────────────


def test_l2_postings_cold_search_matches_l1_exact_ranking_and_avoids_full_scan(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "l1_l2.db").as_posix()}', initialize=True)
    try:
        claim1 = _sync_and_claim(store, 'manual-a', file_name='客舱手册A.pdf')
        records_a = [
            _make_record(
                '3.3.1.5 便携式电子设备锂电池失火时，乘务员应立即使用海伦灭火瓶灭火，并用水持续冷却防止复燃。',
                section='3.3 锂电池失火应急处置',
                clause='3.3.1.5',
                page=12,
            ),
            _make_record(
                '3.3.1.5.1 若锂电池冒烟但未见明火，应切断电源并监控温度变化，必要时使用灭火瓶。',
                section='3.3 锂电池失火应急处置',
                clause='3.3.1.5.1',
                page=13,
            ),
            _make_record(
                '普通客舱巡视每三十分钟一次，关注旅客安全带系好情况。',
                section='2.1 客舱巡视',
                clause='2.1.1',
                page=5,
            ),
            # Exact tie-break pair (identical quote/terms/locator at adjacent positions)
            _make_record(
                '客舱释压氧气面罩自动脱落后应立即就近佩戴并固定。',
                section='4.2 客舱释压',
                clause='4.2.1',
                page=20,
            ),
            _make_record(
                '客舱释压氧气面罩自动脱落后应立即就近佩戴并固定。',
                section='4.2 客舱释压',
                clause='4.2.1',
                page=21,
            ),
        ]
        assert store.finish(claim1, records=records_a, actual_format='pdf') is True

        claim2 = _sync_and_claim(store, 'manual-b', file_name='客舱手册B.pdf')
        records_b = [
            _make_record(
                '锂电池携带限制：额定能量超过100Wh但不超过160Wh的备用锂电池须经航空公司批准。',
                section='5.1 危险品旅客携带',
                clause='5.1.2',
                page=30,
            ),
            _make_record(
                '应急处置通用原则：第一时间报告机长并做好客舱旅客安抚工作。',
                section='1.2 应急处置',
                clause='1.2.1',
                page=2,
            ),
            _make_record(
                '客舱释压氧气面罩自动脱落后应立即就近佩戴并固定。',
                section='4.2 客舱释压',
                clause='4.2.1',
                page=22,
            ),
        ]
        assert store.finish(claim2, records=records_b, actual_format='pdf') is True

        scope = [('manual-a', 1), ('manual-b', 1)]
        test_queries = [
            '3.3.1.5 锂电池失火应急处置',
            '锂电池 160Wh 携带限制',
            '锂电池失火 灭火瓶 冷却',
            '客舱释压 氧气面罩',
            '不存在的词汇xyz',
        ]

        for query in test_queries:
            words = list(dict.fromkeys(_terms(query, query=True)))
            # Warm L1 result (pre-warmed from finish()).
            assert ('manual-a', 1) in store._lex_cache and ('manual-b', 1) in store._lex_cache
            l1_hits = store.lexical(scope, words, 10, query_text=query)

            # Simulate cold restart by clearing _lex_cache.
            with store._cache_lock:
                store._lex_cache.clear()
                store._lex_cache_chunks = 0

            sql_log = []

            def capture(conn, cursor, statement, parameters, context, executemany):
                sql_log.append(statement.lower())

            event.listen(store.engine, 'before_cursor_execute', capture)
            try:
                l2_hits = store.lexical(scope, words, 10, query_text=query)
            finally:
                event.remove(store.engine, 'before_cursor_execute', capture)

            assert l2_hits == l1_hits, f'L1/L2 mismatch for query {query!r}'
            # L2 must have queried icc_ai_qa_posting.
            assert any('from icc_ai_qa_posting' in sql for sql in sql_log)
            chunk_sqls = [sql for sql in sql_log if 'from icc_ai_qa_chunk' in sql]
            if l2_hits:
                assert len(chunk_sqls) >= 1
                # Cold L2 hit schedules async background L1 warm-up so subsequent queries make 0 chunk/posting queries.
                assert store.wait_lexical_warmup(timeout=5.0) is True
                assert ('manual-a', 1) in store._lex_cache and ('manual-b', 1) in store._lex_cache
                warm_sql = []

                def capture_warm(conn, cursor, statement, parameters, context, executemany):
                    warm_sql.append(statement.lower())

                event.listen(store.engine, 'before_cursor_execute', capture_warm)
                try:
                    warm_hits = store.lexical(scope, words, 10, query_text=query)
                finally:
                    event.remove(store.engine, 'before_cursor_execute', capture_warm)
                assert warm_hits == l2_hits
                assert all('icc_ai_qa_chunk' not in s and 'icc_ai_qa_posting' not in s for s in warm_sql)
            else:
                assert chunk_sqls == []
                store._get_lexical_versions(scope)

        # Clause 3.3.1.5 exact hit must outrank child 3.3.1.5.1.
        clause_hits = store.lexical(scope, ['3.3.1.5', '锂电池'], 5, query_text='3.3.1.5 锂电池')
        assert [h['locator']['clause'] for h in clause_hits[:2]] == ['3.3.1.5', '3.3.1.5.1']
    finally:
        store.close()


def test_l2_postings_prunes_large_candidate_sets_and_batches_pk_fetch(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "l2_large.db").as_posix()}', initialize=True)
    try:
        claim = _sync_and_claim(store, 'doc-many')
        records = []
        for i in range(620):
            if i == 555:
                records.append(_make_record(
                    '安全检查 锂电池 锂电池 锂电池 应急处置 核心条款',
                    section='锂电池 应急处置',
                    page=i + 1,
                ))
            else:
                records.append(_make_record(f'第{i}条 普通安全检查记录', section='日常检查', page=i + 1))
        assert store.finish(claim, records=records, actual_format='pdf') is True

        scope = [('doc-many', 1)]
        l1_hits = store.lexical(scope, ['安全检查', '锂电池'], 5, query_text='安全检查 锂电池')
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        l2_hits = store.lexical(scope, ['安全检查', '锂电池'], 5, query_text='安全检查 锂电池')
        assert l2_hits == l1_hits
        assert l2_hits[0]['position'] == 555
    finally:
        store.close()


def test_l2_fallback_when_overlong_term_or_unready_version(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "fallback.db").as_posix()}', initialize=True)
    try:
        claim = _sync_and_claim(store, 'doc-fb')
        long_tok = 'x' * 70
        rec = {
            'quote': f'包含超长标识符 {long_tok} 的测试文本。',
            'locator': {'format': 'pdf', 'page': 1},
            'terms': f' 测试 {long_tok} ',
            'embedding': None,
        }
        assert store.finish(claim, records=[rec], actual_format='pdf') is True

        # Cold cache + >64-char query word must fall back cleanly and still find the chunk.
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        hits = store.lexical([('doc-fb', 1)], [long_tok], 5, query_text=long_tok)
        assert len(hits) == 1 and long_tok in hits[0]['quote']

        # Cold cache + postings_ready = 0 must also fall back cleanly.
        with store.engine.begin() as conn:
            conn.execute(text("UPDATE icc_ai_qa_version SET postings_ready = FALSE WHERE document_id = 'doc-fb'"))
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        hits2 = store.lexical([('doc-fb', 1)], ['测试'], 5, query_text='测试')
        assert len(hits2) == 1
    finally:
        store.close()


# ── 4. Zero-Orphan Cleanup on Supersede / Delete / Failure ───────────────────


def test_supersede_delete_and_failure_leave_zero_orphan_postings(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "orphans.db").as_posix()}', initialize=True)
    try:
        def counts(doc_id: str, ver: int) -> tuple[int, int]:
            with store.engine.connect() as conn:
                c_cnt = conn.scalar(
                    select(func.count()).select_from(chunks).where(chunks.c.document_id == doc_id, chunks.c.version == ver)
                )
                p_cnt = conn.scalar(
                    select(func.count()).select_from(postings).where(postings.c.document_id == doc_id, postings.c.version == ver)
                )
            return int(c_cnt), int(p_cnt)

        # Case A: staged chunks + postings superseded by a newer URL update.
        claim1 = _sync_and_claim(store, 'doc-sup', version='v1', enable_version=None)
        rec = [_make_record('旧版本锂电池规程内容', section='旧章节')]
        assert store._stage_chunks(claim1, 'doc-sup', 1, rec) is True
        c1, p1 = counts('doc-sup', 1)
        assert c1 == 1 and p1 > 0

        assert store.sync_item({
            'document_id': 'doc-sup',
            'operation': 'update',
            'version': 'v2',
            'file_name': 'new.pdf',
            'file_url': 'https://files.example/doc-sup-v2.pdf',
            'category': '安全手册',
        })['result'] == 'ok'
        assert counts('doc-sup', 1) == (0, 0)

        # Case B: staged chunks + postings terminated by finish(error=...).
        claim2 = store.claim(60)
        assert claim2 is not None and claim2['version'] == 2
        assert store._stage_chunks(claim2, 'doc-sup', 2, rec) is True
        assert counts('doc-sup', 2)[1] > 0
        assert store.finish(claim2, error={'code': 'INDEX_FAILED', 'message': '模拟失败'}) is True
        assert counts('doc-sup', 2) == (0, 0)

        # Case C: staged chunks + postings superseded by delete operation.
        claim3 = _sync_and_claim(store, 'doc-del', version='v1', enable_version=None)
        assert store._stage_chunks(claim3, 'doc-del', 1, rec) is True
        assert counts('doc-del', 1)[1] > 0
        assert store.sync_item({'document_id': 'doc-del', 'operation': 'delete', 'version': 'v2'})['result'] == 'ok'
        assert counts('doc-del', 1) == (0, 0)

        # Case D: legacy submit/disable mid-flight -> finish() sees legacy_disabled and cleans postings + chunks.
        status, _ = store.submit('doc-leg', 1, {'file_name': 'a.pdf', 'file_url': 'https://files.example/a.pdf'})
        assert status == 'processing'
        claim4 = store.claim(60)
        assert claim4 is not None and claim4['document_id'] == 'doc-leg'
        assert store._stage_chunks(claim4, 'doc-leg', 1, rec) is True
        assert counts('doc-leg', 1)[1] > 0
        # Simulate disabled_through advancing while version still holds lease -> finish() hits legacy_disabled branch.
        with store.engine.begin() as conn:
            conn.execute(text("UPDATE icc_ai_qa_document SET disabled_through = 1 WHERE document_id = 'doc-leg'"))
        assert store.finish(claim4, records=rec, actual_format='pdf') is False
        assert counts('doc-leg', 1) == (0, 0)
    finally:
        store.close()


# ── 5. Legacy Database Smooth Migration & Postings Backfill ──────────────────


def test_legacy_db_ensure_schema_creates_and_backfills_postings_idempotently(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "legacy_v110.db").as_posix()}'
    legacy_engine = create_engine(dsn)
    try:
        with legacy_engine.begin() as conn:
            conn.exec_driver_sql('''
                CREATE TABLE icc_ai_qa_document (
                    qa_doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id VARCHAR(128) NOT NULL UNIQUE,
                    latest_version INTEGER NOT NULL,
                    disabled_through INTEGER NOT NULL,
                    active_version INTEGER,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    deleted BOOLEAN NOT NULL DEFAULT 0
                )
            ''')
            conn.exec_driver_sql('''
                CREATE TABLE icc_ai_qa_version (
                    qa_version_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id VARCHAR(128) NOT NULL,
                    version INTEGER NOT NULL,
                    body JSON NOT NULL,
                    display_name TEXT,
                    category TEXT,
                    actual_format VARCHAR(8),
                    status VARCHAR(16) NOT NULL,
                    error JSON,
                    queued_at FLOAT NOT NULL,
                    lease VARCHAR(32),
                    lease_until FLOAT,
                    embedding_id VARCHAR(512),
                    dimensions INTEGER,
                    UNIQUE (document_id, version)
                )
            ''')
            conn.exec_driver_sql('''
                CREATE TABLE icc_ai_qa_chunk (
                    qa_chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id VARCHAR(128) NOT NULL,
                    version INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    quote TEXT NOT NULL,
                    locator JSON NOT NULL,
                    terms TEXT NOT NULL,
                    embedding JSON,
                    UNIQUE (document_id, version, position)
                )
            ''')
            conn.exec_driver_sql('''
                CREATE TABLE icc_ai_qa_outbox (
                    qa_outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id VARCHAR(128) NOT NULL,
                    version INTEGER NOT NULL,
                    status VARCHAR(16) NOT NULL,
                    payload JSON NOT NULL,
                    ready_at FLOAT,
                    attempts INTEGER NOT NULL,
                    lease VARCHAR(32),
                    lease_until FLOAT,
                    UNIQUE (document_id, version, status)
                )
            ''')
            conn.exec_driver_sql(
                "INSERT INTO icc_ai_qa_document "
                "(document_id, latest_version, disabled_through, active_version, enabled, deleted) "
                "VALUES ('legacy-doc', 2, 0, 1, 1, 0)"
            )
            conn.exec_driver_sql(
                "INSERT INTO icc_ai_qa_version "
                "(document_id, version, body, display_name, category, actual_format, status, error, "
                "queued_at, lease, lease_until, embedding_id, dimensions) VALUES "
                "('legacy-doc', 1, '{\"file_name\":\"old.pdf\",\"file_url\":\"https://files.example/old.pdf\"}', "
                "'old.pdf', '手册', 'pdf', 'completed', NULL, 100.0, NULL, NULL, 'legacy-emb', 4)"
            )
            conn.exec_driver_sql(
                "INSERT INTO icc_ai_qa_version "
                "(document_id, version, body, display_name, category, actual_format, status, error, "
                "queued_at, lease, lease_until, embedding_id, dimensions) VALUES "
                "('legacy-doc', 2, '{\"file_name\":\"bad.pdf\",\"file_url\":\"https://files.example/bad.pdf\"}', "
                "'bad.pdf', '手册', 'pdf', 'failed', NULL, 200.0, NULL, NULL, NULL, NULL)"
            )
            conn.exec_driver_sql(
                "INSERT INTO icc_ai_qa_chunk "
                "(document_id, version, position, quote, locator, terms, embedding) VALUES "
                "('legacy-doc', 1, 0, '旧库锂电池应急处置规程', "
                "'{\"format\":\"pdf\",\"page\":1,\"section\":\"锂电池\"}', "
                "' 锂电池 应急 处置 规程 ', '[0.8, 0.6, 0.0, 0.0]')"
            )
    finally:
        legacy_engine.dispose()

    # Before ensure_schema(), IndexStore(initialize=False) still reads legacy chunks & JSON vectors cleanly.
    store = IndexStore(dsn, initialize=False)
    try:
        pre_lex = store.lexical([('legacy-doc', 1)], ['锂电池', '规程'], 5, query_text='锂电池 规程')
        pre_vec = store.vector_search([('legacy-doc', 1)], 'legacy-emb', [0.8, 0.6, 0.0, 0.0], 5)
        assert len(pre_lex) == 1 and pre_lex[0]['quote'] == '旧库锂电池应急处置规程'
        assert len(pre_vec) == 1 and pre_vec[0]['quote'] == '旧库锂电池应急处置规程'

        # Now run ensure_schema() to upgrade schema and auto-backfill postings!
        store.ensure_schema()
        with store.engine.connect() as conn:
            insp = inspect(conn)
            assert insp.has_table('icc_ai_qa_posting')
            assert 'postings_ready' in {c['name'] for c in insp.get_columns('icc_ai_qa_version')}
            assert 'embedding_blob' in {c['name'] for c in insp.get_columns('icc_ai_qa_chunk')}
            ready_v1 = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id='legacy-doc' AND version=1"
            ))
            ready_v2 = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id='legacy-doc' AND version=2"
            ))
            p_v1 = conn.scalar(
                select(func.count()).select_from(postings)
                .where(postings.c.document_id == 'legacy-doc', postings.c.version == 1)
            )
            p_v2 = conn.scalar(
                select(func.count()).select_from(postings)
                .where(postings.c.document_id == 'legacy-doc', postings.c.version == 2)
            )
        assert bool(ready_v1) is True
        assert not bool(ready_v2)
        assert p_v1 == 4  # 锂电池, 应急, 处置, 规程
        assert p_v2 == 0

        # Idempotent second call must succeed without error or duplicate rows.
        store.ensure_schema()
        with store.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(postings)) == 4

        # Cold L2 postings search on migrated legacy doc matches pre-migration result.
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        post_lex = store.lexical([('legacy-doc', 1)], ['锂电池', '规程'], 5, query_text='锂电池 规程')
        assert post_lex == pre_lex

        # Legacy JSON vector (embedding_blob IS NULL) still works via vector_search & vectors()!
        with store._cache_lock:
            store._vec_cache.clear()
            store._vec_cache_floats = 0
        post_vec = store.vector_search([('legacy-doc', 1)], 'legacy-emb', [0.8, 0.6, 0.0, 0.0], 5)
        assert post_vec == pre_vec
        with store.vectors([('legacy-doc', 1)], 'legacy-emb', 4) as streamed:
            items = list(streamed)
        assert len(items) == 1
        assert items[0]['embedding'] == pytest.approx([0.8, 0.6, 0.0, 0.0], abs=1e-6)
    finally:
        store.close()


# ── 6. Compact Float32 embedding_blob Storage & numpy/stdlib Dual-Track Read ─


def test_pack_unpack_embedding_numpy_and_stdlib(monkeypatch):
    vec = _norm_vec([0.25, -0.5, 0.75, 1.0, 0.125, -0.875])
    blob_np = _pack_embedding(vec)
    assert isinstance(blob_np, bytes)
    assert len(blob_np) == len(vec) * 4

    unpacked_np = _unpack_embedding(blob_np, len(vec))
    assert isinstance(unpacked_np, np.ndarray)
    assert unpacked_np.dtype == np.dtype('<f4')
    assert unpacked_np.tolist() == pytest.approx(vec, abs=1e-6)
    # memoryview (e.g. PostgreSQL BYTEA via psycopg) unpacks cleanly.
    assert _unpack_embedding(memoryview(blob_np), len(vec)).tolist() == pytest.approx(vec, abs=1e-6)
    # Bad inputs return None safely.
    assert _pack_embedding(None) is None
    assert _pack_embedding([]) is None
    assert _unpack_embedding(None, 6) is None
    assert _unpack_embedding(blob_np, 4) is None

    # Stdlib struct fallback produces identical bytes and values when np is None.
    monkeypatch.setattr(qa_index_store, 'np', None)
    blob_stdlib = _pack_embedding(vec)
    assert blob_stdlib == blob_np
    unpacked_stdlib = _unpack_embedding(blob_stdlib, len(vec))
    assert isinstance(unpacked_stdlib, list)
    assert unpacked_stdlib == pytest.approx(vec, abs=1e-6)

    # _prepare_chunk_row respects keep_json flag (False on MySQL/SQLite, True on PG+pgvector).
    row_no_json = _prepare_chunk_row('d', 1, 0, {'quote': 'q', 'locator': {}, 'terms': ' q ', 'embedding': vec},
                                     has_blob=True, keep_json=False)
    assert row_no_json['embedding'] is None
    assert row_no_json['embedding_blob'] == blob_np
    row_pgvec = _prepare_chunk_row('d', 1, 0, {'quote': 'q', 'locator': {}, 'terms': ' q ', 'embedding': vec},
                                   has_blob=True, keep_json=True)
    assert row_pgvec['embedding'] == vec
    assert row_pgvec['embedding_blob'] == blob_np


def test_embedding_blob_compact_write_vector_search_vectors_set_embeddings_and_legacy_fallback(tmp_path, monkeypatch):
    store = IndexStore(f'sqlite:///{(tmp_path / "vectors.db").as_posix()}', initialize=True)
    try:
        dims = 16
        v0 = _norm_vec([1.0 if i == 0 else 0.01 * i for i in range(dims)])
        v1 = _norm_vec([1.0 if i == 1 else 0.01 * i for i in range(dims)])
        v2 = _norm_vec([1.0 if i == 2 else 0.01 * i for i in range(dims)])

        claim = _sync_and_claim(store, 'vec-doc')
        records = [
            _make_record('片段零 锂电池灭火处置', page=1, embedding=v0),
            _make_record('片段一 客舱释压氧气面罩', page=2, embedding=v1),
            _make_record('片段二 舱门滑梯预位检查', page=3, embedding=v2),
        ]
        assert store.finish(claim, records=records, embedding_id='emb-v1', dimensions=dims, actual_format='pdf') is True

        # Non-PG stores compact float32 bytes (dims * 4) in embedding_blob and leaves JSON embedding SQL NULL.
        with store.engine.connect() as conn:
            raw_rows = conn.execute(
                select(chunks.c.position, chunks.c.embedding, chunks.c.embedding_blob)
                .where(chunks.c.document_id == 'vec-doc', chunks.c.version == 1)
                .order_by(chunks.c.position)
            ).all()
            sql_null_flags = conn.execute(text(
                "SELECT (embedding IS NULL) FROM icc_ai_qa_chunk WHERE document_id = 'vec-doc' AND version = 1"
            )).scalars().all()
        assert len(raw_rows) == 3
        assert all(int(flag) == 1 for flag in sql_null_flags)
        for _, json_emb, blob_emb in raw_rows:
            assert json_emb is None
            assert isinstance(blob_emb, bytes) and len(blob_emb) == dims * 4

        scope = [('vec-doc', 1)]
        # Cold numpy vector_search via np.frombuffer fast path.
        hits_np = store.vector_search(scope, 'emb-v1', v1, 3)
        assert [h['position'] for h in hits_np] == [1, 2, 0] or hits_np[0]['position'] == 1

        # vectors() yields standard list[float] transparently from embedding_blob.
        with store.vectors(scope, 'emb-v1', dims) as streamed:
            streamed_list = list(streamed)
        assert len(streamed_list) == 3
        assert isinstance(streamed_list[0]['embedding'], list)
        assert streamed_list[1]['embedding'] == pytest.approx(v1, abs=1e-6)

        # Stdlib fallback (np=None) matches numpy results identically on embedding_blob rows.
        with monkeypatch.context() as mp:
            mp.setattr(qa_index_store, 'np', None)
            hits_stdlib = store.vector_search(scope, 'emb-v1', v1, 3)
            assert hits_stdlib == hits_np
            with store.vectors(scope, 'emb-v1', dims) as streamed_std:
                std_list = list(streamed_std)
            assert std_list[1]['embedding'] == pytest.approx(v1, abs=1e-6)

        # set_embeddings() writes new dims to embedding_blob, clears JSON, and invalidates _vec_cache.
        new_dims = 8
        nv0 = _norm_vec([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        nv1 = _norm_vec([0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        nv2 = _norm_vec([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        assert store.set_embeddings('vec-doc', 1, 'emb-v1', 'emb-v2', [(0, nv0), (1, nv1), (2, nv2)]) is True
        with store.engine.connect() as conn:
            updated = conn.execute(
                select(chunks.c.embedding, chunks.c.embedding_blob)
                .where(chunks.c.document_id == 'vec-doc', chunks.c.version == 1)
            ).all()
        assert all(emb is None and isinstance(blob, bytes) and len(blob) == new_dims * 4 for emb, blob in updated)
        hits_v2 = store.vector_search(scope, 'emb-v2', nv2, 2)
        assert hits_v2[0]['position'] == 2

        # Mixed version: row 1 reverted to legacy JSON-only (embedding_blob=NULL) while rows 0 & 2 keep blobs.
        with store.engine.begin() as conn:
            conn.execute(
                chunks.update()
                .where(chunks.c.document_id == 'vec-doc', chunks.c.version == 1, chunks.c.position == 1)
                .values(embedding=nv1, embedding_blob=None)
            )
        store._invalidate_version_cache('vec-doc', 1)
        mixed_hits = store.vector_search(scope, 'emb-v2', nv1, 3)
        assert mixed_hits[0]['position'] == 1
        with store.vectors(scope, 'emb-v2', new_dims) as mixed_stream:
            by_pos = {r['position']: r['embedding'] for r in mixed_stream}
        assert set(by_pos) == {0, 1, 2}
        assert by_pos[1] == pytest.approx(nv1, abs=1e-6)
    finally:
        store.close()
