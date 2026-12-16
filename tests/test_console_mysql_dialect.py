"""Unit tests for MySQL/OceanBase compatibility across risk_store, allinone, prune_test_history, and db_reader."""

from __future__ import annotations

import re

import pymysql
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.pool import QueuePool
from sqlalchemy.schema import CreateIndex, CreateTable

from preflight_ai.app import allinone
from preflight_ai.platform import risk_store
from preflight_ai.platform.db_compat import char_length_expr, safe_set_mysql_readonly
from preflight_ai.platform.qa_index_store import chunks
from preflight_ai.platform.qa_turn_store import turns as qa_turns
from preflight_ai.platform.risk_store import RiskRunStore, risk_runs
from tools import prune_test_history
from tools.test_console.db_reader import (
    DatabaseReader,
    _build_chunk_search_where,
    _build_qa_edge_turns_query,
    _build_sop_stage_query,
    _qa_turn_done_projection_cols,
    _risk_summary_projection_cols,
    _sop_task_result_projection_cols,
    build_readonly_engine,
)


# ── 1. risk_store MySQL DDL, Isolated Pool & Setup ───────────────────────────


def test_risk_store_mysql_ddl_uses_double_and_explicit_varchar_lengths():
    mysql_dialect = mysql.dialect()
    ddl = str(CreateTable(risk_runs).compile(dialect=mysql_dialect))

    assert re.search(r'created_at\s+DOUBLE\s+NOT\s+NULL', ddl, re.IGNORECASE), ddl
    assert not re.search(r'created_at\s+FLOAT\b', ddl, re.IGNORECASE), ddl
    # Every VARCHAR in MySQL DDL must specify an explicit length (no bare VARCHAR).
    assert not re.search(r'\bVARCHAR\b(?!\s*\()', ddl, re.IGNORECASE), ddl

    # All declared indexes compile cleanly for MySQL without PG/SQLite partial-index clauses.
    for idx in risk_runs.indexes:
        idx_ddl = str(CreateIndex(idx).compile(dialect=mysql_dialect))
        assert 'IF NOT EXISTS' not in idx_ddl.upper()
        assert ' WHERE ' not in idx_ddl.upper()


def test_risk_store_dedicated_pool_for_mysql_and_postgresql_only():
    from importlib.util import find_spec

    mysql_base = create_engine('mysql+pymysql://u:secret@mysql.internal:3306/preflight?charset=utf8mb4')
    pg_base = (
        create_engine('postgresql+psycopg://u:secret@pg.internal:5432/preflight')
        if find_spec('psycopg') is not None
        else None
    )
    sqlite_base = create_engine('sqlite:///:memory:')
    try:
        mysql_store = RiskRunStore(mysql_base, dedicated_pool=True)
        try:
            assert mysql_store._owns_engine is True
            assert mysql_store.engine is not mysql_base
            assert isinstance(mysql_store.engine.pool, QueuePool)
            assert mysql_store.engine.pool.size() == 2
            assert mysql_store.engine.pool._max_overflow == 2
            assert mysql_store.engine.pool._timeout == 5.0
            assert mysql_store.engine.pool._recycle == 1800
            assert mysql_store.engine.pool._pre_ping is True
            assert mysql_store.engine.hide_parameters is True
        finally:
            mysql_store.close()

        if pg_base is not None:
            pg_store = RiskRunStore(pg_base, dedicated_pool=True)
            try:
                assert pg_store._owns_engine is True
                assert pg_store.engine is not pg_base
                assert isinstance(pg_store.engine.pool, QueuePool)
                assert pg_store.engine.pool.size() == 2
                assert pg_store.engine.pool._max_overflow == 2
                assert pg_store.engine.pool._timeout == 5.0
                assert pg_store.engine.hide_parameters is True
            finally:
                pg_store.close()

        shared_mysql = RiskRunStore(mysql_base, dedicated_pool=False)
        assert shared_mysql._owns_engine is False
        assert shared_mysql.engine is mysql_base

        sqlite_store = RiskRunStore(sqlite_base, dedicated_pool=True)
        assert sqlite_store._owns_engine is False
        assert sqlite_store.engine is sqlite_base
    finally:
        mysql_base.dispose()
        if pg_base is not None:
            pg_base.dispose()
        sqlite_base.dispose()


def test_risk_store_setup_uses_schema_lock_and_ensure_index(tmp_path, monkeypatch):
    db_file = tmp_path / 'risk_setup.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    calls: list[tuple] = []

    orig_lock = risk_store.schema_lock
    orig_ensure = risk_store.ensure_index

    def tracked_lock(conn, lock_name, pg_lock_id, **kw):
        calls.append(('schema_lock', lock_name, pg_lock_id))
        return orig_lock(conn, lock_name, pg_lock_id, **kw)

    def tracked_ensure(conn, table_name, index_name, columns_sql, **kw):
        calls.append(('ensure_index', table_name, index_name, columns_sql))
        return orig_ensure(conn, table_name, index_name, columns_sql, **kw)

    monkeypatch.setattr(risk_store, 'schema_lock', tracked_lock)
    monkeypatch.setattr(risk_store, 'ensure_index', tracked_ensure)

    store = RiskRunStore(engine)
    try:
        store.setup()
        assert calls == [
            ('schema_lock', 'preflight_risk_schema', 1176505609),
            ('ensure_index', 'icc_ai_risk_run', 'IDX_AI_RISK_RULE_TIME', 'rule_id, created_at'),
        ]
    finally:
        engine.dispose()


# ── 2. allinone.wait_for_database URL Normalization ──────────────────────────


def test_allinone_wait_for_database_normalizes_mysql_oceanbase_and_postgres_urls(monkeypatch):
    seen_calls: list[tuple[str, dict]] = []
    executed: list[str] = []
    disposed = {'count': 0}

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, stmt):
            executed.append(str(stmt))

    class FakeEngine:
        def connect(self):
            return FakeConn()

        def dispose(self):
            disposed['count'] += 1

    def fake_create_engine(url, **kwargs):
        seen_calls.append((str(url), kwargs))
        return FakeEngine()

    import sqlalchemy

    monkeypatch.setattr(sqlalchemy, 'create_engine', fake_create_engine)

    allinone.wait_for_database('mysql://user%40tenant%23cluster:pw@ob.internal:2881/preflight')
    allinone.wait_for_database('postgres://u:pw@pg.internal:5432/preflight')

    assert [u for u, _ in seen_calls] == [
        'mysql+pymysql://user%40tenant%23cluster:pw@ob.internal:2881/preflight?charset=utf8mb4',
        'postgresql+psycopg://u:pw@pg.internal:5432/preflight',
    ]
    assert seen_calls[0][1] == {
        'pool_pre_ping': True,
        'hide_parameters': True,
        'pool_size': 1,
        'max_overflow': 0,
        'pool_timeout': 15,
        'pool_recycle': 1800,
        'isolation_level': 'READ COMMITTED',
        'connect_args': {
            'connect_timeout': 5,
            'read_timeout': 30,
            'write_timeout': 30,
            'charset': 'utf8mb4',
            'init_command': "SET time_zone = '+08:00'",
        },
    }
    assert seen_calls[1][1] == {
        'pool_pre_ping': True,
        'hide_parameters': True,
        'pool_size': 1,
        'max_overflow': 0,
        'pool_timeout': 15,
    }
    assert executed == ['SELECT 1', 'SELECT 1']
    assert disposed['count'] == 2


# ── 3. prune_test_history URL Normalization & Engine Kwargs ──────────────────


def test_prune_test_history_url_normalization_and_cli_engine_kwargs(tmp_path, monkeypatch):
    assert (
        prune_test_history._normalize_db_url('mysql://user%40tenant%23cluster:pw@ob:2881/preflight')
        == 'mysql+pymysql://user%40tenant%23cluster:pw@ob:2881/preflight?charset=utf8mb4'
    )
    assert (
        prune_test_history._normalize_db_url('mysql+pymysql://u:p@127.0.0.1:3306/db')
        == 'mysql+pymysql://u:p@127.0.0.1:3306/db?charset=utf8mb4'
    )
    assert prune_test_history._normalize_db_url('postgres://u:p@pg:5432/db') == 'postgresql+psycopg://u:p@pg:5432/db'
    assert (
        prune_test_history._normalize_db_url('postgresql://u:p@pg:5432/db')
        == 'postgresql+psycopg://u:p@pg:5432/db'
    )
    assert prune_test_history._normalize_db_url('sqlite:///tmp/test.db') == 'sqlite:///tmp/test.db'

    # CLI against SQLite works cleanly without server pool_size kwargs
    db_file = tmp_path / 'cli_prune.sqlite'
    rc = prune_test_history.main(['--database-url', f'sqlite:///{db_file.as_posix()}', '--risk-keep', '5'])
    assert rc == 0

    # CLI against MySQL forwards server_engine_kwargs (pool_recycle, connect_args with charset)
    captured: dict = {}

    class StubEngine:
        def dispose(self):
            captured['disposed'] = True

    def fake_create_engine(url, **kwargs):
        captured['url'] = url
        captured['kwargs'] = kwargs
        return StubEngine()

    monkeypatch.setattr(prune_test_history, 'create_engine', fake_create_engine)
    monkeypatch.setattr(prune_test_history, 'prune_history', lambda *_a, **_kw: {'apply': False})

    rc_mysql = prune_test_history.main(['--database-url', 'mysql://u:pw@mysql:3306/preflight', '--sop-keep', '3'])
    assert rc_mysql == 0
    assert captured['url'] == 'mysql+pymysql://u:pw@mysql:3306/preflight?charset=utf8mb4'
    assert captured['kwargs']['pool_recycle'] == 1800
    assert captured['kwargs']['pool_pre_ping'] is True
    assert captured['kwargs']['hide_parameters'] is True
    assert captured['kwargs']['connect_args'] == {
        'connect_timeout': 10,
        'read_timeout': 30,
        'write_timeout': 30,
        'charset': 'utf8mb4',
        'init_command': "SET time_zone = '+08:00'",
    }
    assert captured['disposed'] is True


# ── 4. db_reader MySQL/OceanBase Read-Only Engine ────────────────────────────


def test_build_readonly_engine_mysql_and_oceanbase_config_and_readonly_listener(monkeypatch):
    ob_url = 'mysql://app%40tenant_prod%23obcluster:secret@ob.internal:2881/preflight'
    engine = build_readonly_engine(ob_url)
    try:
        assert engine.dialect.name == 'mysql'
        assert engine.dialect.driver == 'pymysql'
        assert engine.url.username == 'app@tenant_prod#obcluster'
        assert engine.url.host == 'ob.internal'
        assert engine.url.port == 2881
        assert engine.url.query.get('charset') == 'utf8mb4'
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.size() == 3
        assert engine.pool._max_overflow == 3
        assert engine.pool._recycle == 1800
        assert engine.pool._timeout == 10.0
        assert engine.pool._pre_ping is True
        assert engine.hide_parameters is True
        assert event.contains(engine, 'connect', safe_set_mysql_readonly)

        # Verify actual DBAPI connect kwargs & session read-only execution on connect
        executed_sql: list[str] = []
        connect_kwargs: dict = {}

        class FakeCursor:
            description = (('col', None, None, None, None, None, None),)
            rowcount = 1

            def __init__(self):
                self._last = ''
                self._fetched = False

            def execute(self, sql, *_args, **_kwargs):
                self._last = str(sql)
                self._fetched = False
                executed_sql.append(self._last)

            def fetchone(self):
                if self._fetched:
                    return None
                self._fetched = True
                upper = self._last.upper()
                if 'VERSION()' in upper:
                    return ('8.0.39-OceanBase',)
                if 'SQL_MODE' in upper:
                    return ('STRICT_TRANS_TABLES',)
                if 'LOWER_CASE_TABLE_NAMES' in upper:
                    return (0,)
                if 'TRANSACTION_ISOLATION' in upper or 'TX_ISOLATION' in upper:
                    return ('READ-COMMITTED',)
                if 'DATABASE()' in upper:
                    return ('preflight',)
                return (1,)

            def fetchall(self):
                row = self.fetchone()
                return [] if row is None else [row]

            def close(self):
                pass

        class FakeDBAPIConn:
            def cursor(self):
                return FakeCursor()

            def character_set_name(self):
                return 'utf8mb4'

            def autocommit(self, _val):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        def fake_pymysql_connect(*_args, **kwargs):
            connect_kwargs.update(kwargs)
            return FakeDBAPIConn()

        monkeypatch.setattr(pymysql, 'connect', fake_pymysql_connect)
        raw_conn = engine.raw_connection()
        try:
            assert connect_kwargs['user'] == 'app@tenant_prod#obcluster'
            assert connect_kwargs['host'] == 'ob.internal'
            assert connect_kwargs['port'] == 2881
            assert connect_kwargs['charset'] == 'utf8mb4'
            assert connect_kwargs['connect_timeout'] == 5
            assert 'SET SESSION TRANSACTION READ ONLY' in executed_sql
        finally:
            raw_conn.close()
    finally:
        engine.dispose()

    reader = DatabaseReader('mysql://u:pw@127.0.0.1:3306/preflight')
    try:
        assert reader._dialect == 'mysql'
        assert reader._is_sqlite is False
    finally:
        reader.close()

    with pytest.raises(ValueError, match='invalid database URL'):
        build_readonly_engine('mysql://u:pw@host:notaport/db')


# ── 5. db_reader Three-Dialect SQL Projections & Search Compilation ──────────


def test_db_reader_char_length_and_chunk_search_sql_across_three_dialects():
    mysql_d = mysql.dialect()
    pg_d = postgresql.dialect()
    sqlite_d = sqlite.dialect()

    # Character length expression: CHAR_LENGTH on MySQL, LENGTH on PG/SQLite
    mysql_len_sql = str(select(char_length_expr('mysql', chunks.c.quote)).compile(dialect=mysql_d))
    pg_len_sql = str(select(char_length_expr('postgresql', chunks.c.quote)).compile(dialect=pg_d))
    sqlite_len_sql = str(select(char_length_expr('sqlite', chunks.c.quote)).compile(dialect=sqlite_d))
    assert 'char_length(' in mysql_len_sql.lower()
    assert 'length(' in pg_len_sql.lower() and 'char_length(' not in pg_len_sql.lower()
    assert 'length(' in sqlite_len_sql.lower() and 'char_length(' not in sqlite_len_sql.lower()

    # Chunk keyword search WHERE clause across all 3 dialects (uses ESCAPE '/' to stay immune to NO_BACKSLASH_ESCAPES)
    mysql_where = _build_chunk_search_where('doc-1', 'v2', 2, 'doc-1/v2/2%_x', dialect='mysql')
    mysql_compiled = select(chunks.c.position).where(mysql_where).compile(dialect=mysql_d)
    mysql_sql = str(
        select(chunks.c.position).where(mysql_where).compile(dialect=mysql_d, compile_kwargs={'literal_binds': True})
    )
    assert "concat('doc-1/v2/', CAST(icc_ai_qa_chunk.position + 1 AS CHAR(32)))" in mysql_sql
    assert 'CAST(icc_ai_qa_chunk.locator AS CHAR)' in mysql_sql
    assert 'AS VARCHAR' not in mysql_sql.upper()
    assert "'doc-1/v2/' +" not in mysql_sql
    assert "ESCAPE '/'" in mysql_sql
    assert '%doc-1//v2//2/%/_x%' in mysql_compiled.params.values()

    pg_where = _build_chunk_search_where('doc-1', 'v2', 2, '3.2.1', dialect='postgresql')
    pg_sql = str(
        select(chunks.c.position).where(pg_where).compile(dialect=pg_d, compile_kwargs={'literal_binds': True})
    )
    assert "concat('doc-1/v2/', CAST(icc_ai_qa_chunk.position + 1 AS VARCHAR(32)))" in pg_sql
    assert 'CAST(icc_ai_qa_chunk.locator AS TEXT)' in pg_sql
    assert "ESCAPE '/'" in pg_sql

    sqlite_where = _build_chunk_search_where('doc-1', 'v2', 2, 'doc-1/v2/2%_x', dialect='sqlite')
    sqlite_sql = str(
        select(chunks.c.position).where(sqlite_where).compile(dialect=sqlite_d, compile_kwargs={'literal_binds': True})
    )
    assert "'doc-1/v2/' || CAST(icc_ai_qa_chunk.position + 1 AS VARCHAR)" in sqlite_sql
    assert 'CAST(icc_ai_qa_chunk.locator AS TEXT)' in sqlite_sql
    assert 'concat(' not in sqlite_sql.lower()
    assert "ESCAPE '/'" in sqlite_sql
    assert "'%doc-1//v2//2/%/_x%'" in sqlite_sql


def test_db_reader_mysql_json_projections_compile_and_avoid_oceanbase_incompatible_syntax():
    mysql_d = mysql.dialect()

    # 1. SOP stage result projection
    sop_stmt = _build_sop_stage_query(['mtg-1'], dialect='mysql')
    sop_cols = set(sop_stmt.selected_columns.keys())
    assert {'has_result_obj', 'cov_covered', 'cov_total', 'fallback_result', 'rn'}.issubset(sop_cols)
    sop_sql = str(sop_stmt.compile(dialect=mysql_d, compile_kwargs={'literal_binds': True}))
    assert "JSON_TYPE(icc_ai_sop_task.result) = 'OBJECT'" in sop_sql
    assert 'JSON_LENGTH(icc_ai_sop_task.result) > 0' in sop_sql
    assert "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(icc_ai_sop_task.result, '$.final_sop_coverage.covered_rule_count')), 'null')" in sop_sql
    assert "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(icc_ai_sop_task.result, '$.total_rule_count')), 'null')" in sop_sql
    assert '::jsonb' not in sop_sql.lower()
    assert '$[last]' not in sop_sql

    # 2. QA turn done projection (OceanBase-safe: uses CONCAT('$[', JSON_LENGTH(...) - 1, ']') instead of $[last])
    qa_stmt, done_sources_col = _build_qa_edge_turns_query(['sid-1'], dialect='mysql')
    qa_cols = set(qa_stmt.selected_columns.keys())
    assert {'session_id', 'question', 'status', 'done_status', 'rn_asc', 'rn_desc'}.issubset(qa_cols)
    qa_sql = str(qa_stmt.compile(dialect=mysql_d, compile_kwargs={'literal_binds': True}))
    assert "JSON_TYPE(icc_ai_qa_turn.events) = 'ARRAY'" in qa_sql
    assert "CONCAT('$[', JSON_LENGTH(icc_ai_qa_turn.events) - 1, '][0]')" in qa_sql
    assert "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(icc_ai_qa_turn.events, CONCAT('$[', JSON_LENGTH(icc_ai_qa_turn.events) - 1, '][1].status'))), 'null')" in qa_sql
    assert '$[last]' not in qa_sql
    assert '::jsonb' not in qa_sql.lower()

    src_stmt = select(qa_turns.c.session_id, func.coalesce(func.sum(done_sources_col), 0).label('source_count'))
    src_sql = str(src_stmt.compile(dialect=mysql_d, compile_kwargs={'literal_binds': True}))
    assert "JSON_TYPE(JSON_EXTRACT(icc_ai_qa_turn.events, CONCAT('$[', JSON_LENGTH(icc_ai_qa_turn.events) - 1, '][1].sources'))) = 'ARRAY'" in src_sql
    assert "JSON_LENGTH(JSON_EXTRACT(icc_ai_qa_turn.events, CONCAT('$[', JSON_LENGTH(icc_ai_qa_turn.events) - 1, '][1].sources')))" in src_sql
    assert '$[last]' not in src_sql
    assert '::jsonb' not in src_sql.lower()

    # 3. Risk summary projection
    risk_cols = _risk_summary_projection_cols('mysql')
    risk_stmt = select(risk_runs.c.run_id, *risk_cols)
    assert {'combination_logic', 'factor_count', 'point_count', 'reference_count'}.issubset(
        set(risk_stmt.selected_columns.keys())
    )
    risk_sql = str(risk_stmt.compile(dialect=mysql_d, compile_kwargs={'literal_binds': True}))
    assert "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(icc_ai_risk_run.request_payload, '$.rule.combination_logic')), 'null')" in risk_sql
    assert "JSON_TYPE(JSON_EXTRACT(icc_ai_risk_run.request_payload, '$.factors')) = 'ARRAY'" in risk_sql
    assert "JSON_TYPE(JSON_EXTRACT(icc_ai_risk_run.response_payload, '$.briefing_points')) = 'ARRAY'" in risk_sql
    assert "JSON_TYPE(JSON_EXTRACT(icc_ai_risk_run.response_payload, '$.references')) = 'ARRAY'" in risk_sql
    assert '$[last]' not in risk_sql
    assert '::jsonb' not in risk_sql.lower()


def test_db_reader_projection_helpers_remain_backward_compatible_with_bool_is_sqlite():
    mysql_d = mysql.dialect()
    pg_d = postgresql.dialect()
    sqlite_d = sqlite.dialect()

    # Bool False -> MySQL JSON (v2.0.0 default server dialect)
    my_sop = str(select(*_sop_task_result_projection_cols(False)).compile(dialect=mysql_d))
    assert 'JSON_TYPE' in my_sop
    my_qa_status, _ = _qa_turn_done_projection_cols(False)
    assert 'JSON_LENGTH' in str(select(my_qa_status).compile(dialect=mysql_d))
    my_risk = str(select(*_risk_summary_projection_cols(False)).compile(dialect=mysql_d))
    assert 'JSON_TYPE' in my_risk

    # Explicit 'postgresql' -> PostgreSQL JSONB
    pg_sop = str(select(*_sop_task_result_projection_cols('postgresql')).compile(dialect=pg_d))
    assert 'jsonb_typeof' in pg_sop
    pg_qa_status, _ = _qa_turn_done_projection_cols('postgresql')
    assert 'jsonb_array_length' in str(select(pg_qa_status).compile(dialect=pg_d))
    pg_risk = str(select(*_risk_summary_projection_cols('postgresql')).compile(dialect=pg_d))
    assert 'jsonb_typeof' in pg_risk

    # Bool True -> SQLite json_extract
    sq_sop = str(select(*_sop_task_result_projection_cols(True)).compile(dialect=sqlite_d))
    assert 'json_extract' in sq_sop.lower()
    sq_qa_status, _ = _qa_turn_done_projection_cols(True)
    assert '$[#-1][0]' in str(select(sq_qa_status).compile(dialect=sqlite_d, compile_kwargs={'literal_binds': True}))
    sq_risk = str(select(*_risk_summary_projection_cols(True)).compile(dialect=sqlite_d))
    assert 'json_extract' in sq_risk.lower()


def test_db_reader_list_faqs_snapshot_fallback_reads_items_column(tmp_path):
    """Regression: faq_snapshots.c['items'] must not resolve to ColumnCollection.items method."""
    from preflight_ai.platform.qa_turn_store import TurnStore, faq_head, faq_snapshots

    db_file = tmp_path / 'faq_snapshot_fallback.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    store = TurnStore(dsn)
    try:
        store.initialize()
        store.publish_faq()
    finally:
        store.close()

    reader = DatabaseReader(dsn)
    try:
        empty_res = reader.list_faqs()
        assert empty_res['connected'] is True
        assert empty_res['total'] == 0
        assert empty_res['items'] == []

        with create_engine(dsn).begin() as conn:
            conn.execute(
                faq_snapshots.insert().values(
                    etag='push:test-snap',
                    items=[
                        {
                            'faq_id': 'faq-snap-1',
                            'version': 'v1',
                            'question': '航前检查要求',
                            'answer': '按手册执行。',
                            'category': '测试',
                            'keywords': ['航前'],
                        }
                    ],
                )
            )
            conn.execute(
                faq_head.update().where(faq_head.c.head_slot == 2).values(etag='push:test-snap', revision=2)
            )

        res = reader.list_faqs()
        assert res['connected'] is True
        assert res['total'] == 1
        assert res['items'][0]['faq_id'] == 'faq-snap-1'
        assert res['items'][0]['question'] == '航前检查要求'
    finally:
        reader.close()
