"""Unit tests verifying MySQL/OceanBase dialect compilation and behavior across QA storage and worker modules."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import importlib.util
import re
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateIndex, CreateTable

from preflight_ai.app import qa_worker
from preflight_ai.platform import qa_index_store, qa_sync_ledger, qa_turn_store
from preflight_ai.platform.db_compat import dialect_flags, normalize_database_url
from preflight_ai.platform.qa_index_store import IndexStore, active_scope_query, chunks
from preflight_ai.platform.qa_turn_store import (
    TurnStore,
    _apply_faq,
    _ensure_push_head,
    _publish_faq,
    faq_snapshots,
    turns,
)


def _compile_mysql(stmt) -> str:
    return str(stmt.compile(dialect=mysql_dialect.dialect()))


def _all_qa_tables():
    seen = {}
    for mod in (qa_sync_ledger, qa_turn_store, qa_index_store):
        for name, table in mod.metadata.tables.items():
            seen.setdefault(name, table)
    return seen


def test_all_qa_tables_compile_valid_mysql_ddl():
    dialect = mysql_dialect.dialect()
    tables = _all_qa_tables()
    expected_tables = {
        'qa_sync_heads',
        'qa_sync_receipts',
        'qa_faq_snapshots',
        'qa_faq_head',
        'qa_faq_current',
        'qa_sessions',
        'qa_index_snapshots',
        'qa_turns',
        'qa_index_documents',
        'qa_index_versions',
        'qa_index_chunks',
        'qa_index_outbox',
    }
    assert expected_tables <= set(tables)

    ddls = {}
    for name, table in tables.items():
        ddl = str(CreateTable(table).compile(dialect=dialect))
        ddls[name] = ddl
        # MySQL/OceanBase rejects unsized VARCHAR and loses epoch precision on 32-bit FLOAT.
        assert not re.search(r'\bVARCHAR\b(?!\s*\()', ddl), f'unsized VARCHAR in {name}:\n{ddl}'
        assert not re.search(r'\bFLOAT\b', ddl), f'32-bit FLOAT in {name}:\n{ddl}'
        for idx in table.indexes:
            idx_ddl = str(CreateIndex(idx).compile(dialect=dialect))
            assert 'IF NOT EXISTS' not in idx_ddl
            assert ' WHERE ' not in idx_ddl.upper()

    assert 'etag VARCHAR(128) NOT NULL' in ddls['qa_faq_snapshots']
    assert 'etag VARCHAR(128)' in ddls['qa_faq_head']
    assert 'faq_etag VARCHAR(128)' in ddls['qa_turns']
    assert 'created_at DOUBLE NOT NULL' in ddls['qa_turns']
    assert 'deadline DOUBLE NOT NULL' in ddls['qa_turns']
    assert 'lease_until DOUBLE' in ddls['qa_turns']

    assert 'embedding_id VARCHAR(512)' in ddls['qa_index_versions']
    assert 'queued_at DOUBLE NOT NULL' in ddls['qa_index_versions']
    assert 'lease_until DOUBLE' in ddls['qa_index_versions']
    assert 'quote MEDIUMTEXT NOT NULL' in ddls['qa_index_chunks']
    assert 'terms MEDIUMTEXT NOT NULL' in ddls['qa_index_chunks']
    assert 'term VARCHAR(64) COLLATE utf8mb4_bin NOT NULL' in ddls['qa_index_postings']
    assert 'ready_at DOUBLE' in ddls['qa_index_outbox']
    assert 'lease_until DOUBLE' in ddls['qa_index_outbox']
    # Redundant prefix indexes removed in v2.0.0.
    assert 'ix_qa_index_versions_queue' not in {idx.name for idx in qa_index_store.versions.indexes}
    assert 'ix_qa_index_outbox_ready' not in {idx.name for idx in qa_index_store.outbox.indexes}


def test_store_url_normalization_and_dialect_flags():
    ob_url = 'mysql://user%40tenant%23cluster:p%40ss@127.0.0.1:2881/preflight'
    pg_url = 'postgres://user:pass@127.0.0.1:5432/preflight'
    sq_url = 'sqlite:///:memory:'
    has_psycopg = importlib.util.find_spec('psycopg') is not None

    for cls in (TurnStore, IndexStore):
        my_store = cls(ob_url)
        sq_store = cls(sq_url)
        pg_store = cls(pg_url) if has_psycopg else None
        try:
            assert (my_store.postgres, my_store.mysql, my_store.sqlite, my_store.server_db) == (False, True, False, True)
            assert my_store.engine.url.drivername == 'mysql+pymysql'
            assert my_store.engine.url.username == 'user@tenant#cluster'
            assert my_store.engine.url.query['charset'] == 'utf8mb4'

            if pg_store is not None:
                assert (pg_store.postgres, pg_store.mysql, pg_store.sqlite, pg_store.server_db) == (True, False, False, True)
                assert pg_store.engine.url.drivername == 'postgresql+psycopg'
            else:
                norm_pg = make_url(normalize_database_url(pg_url))
                assert norm_pg.drivername == 'postgresql+psycopg'
                assert dialect_flags(norm_pg) == (True, False, False)

            assert (sq_store.postgres, sq_store.mysql, sq_store.sqlite, sq_store.server_db) == (False, False, True, False)
        finally:
            my_store.close()
            if pg_store is not None:
                pg_store.close()
            sq_store.close()


def test_mysql_transaction_never_executes_begin_immediate():
    for cls in (TurnStore, IndexStore):
        store = cls('mysql://u:p@127.0.0.1:3306/preflight')
        try:
            fake_conn = MagicMock()
            fake_conn.dialect = mysql_dialect.dialect()

            @contextmanager
            def fake_begin():
                yield fake_conn

            store.engine = SimpleNamespace(begin=fake_begin, dispose=lambda: None, dialect=mysql_dialect.dialect())
            with store._transaction() as conn:
                assert conn is fake_conn
            fake_conn.exec_driver_sql.assert_not_called()
        finally:
            store.close()


def test_sync_ledger_apply_item_mysql_uses_insert_ignore():
    executed = []

    class FakeResult:
        def __init__(self, row=None):
            self._row = row

        def mappings(self):
            return self

        def one_or_none(self):
            return self._row

    fake_conn = SimpleNamespace(dialect=mysql_dialect.dialect())

    def execute(stmt, *args, **kwargs):
        sql = _compile_mysql(stmt)
        executed.append(sql)
        if sql.startswith('SELECT qa_sync_heads.'):
            return FakeResult({'kind': 'faq', 'resource_id': 'f1', 'version': 0, 'operation': None})
        return FakeResult()

    fake_conn.execute = execute
    fake_conn.scalar = MagicMock(return_value=None)

    applied = []
    item = {'faq_id': 'f1', 'version': 'v1', 'operation': 'create', 'question': 'q', 'answer': 'a'}
    res = qa_sync_ledger.apply_item(fake_conn, item, 'faq', lambda c, it, prev: applied.append(it))
    assert res == {'faq_id': 'f1', 'version': 'v1', 'result': 'ok'}
    assert len(applied) == 1
    assert executed[0].startswith('INSERT IGNORE INTO qa_sync_heads')
    assert 'ON CONFLICT' not in executed[0]
    assert 'FOR UPDATE' in executed[1]


def test_apply_faq_update_has_no_returning_on_mysql():
    executed = []

    class FakeResult:
        def __init__(self, scalar_val=None):
            self._val = scalar_val

        def scalar_one(self):
            return self._val

    class FakeConn:
        dialect = mysql_dialect.dialect()

        def __init__(self, enabled_value):
            self.enabled_value = enabled_value

        def execute(self, stmt, *args, **kwargs):
            sql = _compile_mysql(stmt)
            executed.append(sql)
            if sql.startswith('SELECT qa_faq_head.etag'):
                return FakeResult('push:prev')
            if sql.startswith('SELECT qa_faq_current.enabled'):
                return FakeResult(self.enabled_value)
            return FakeResult()

        def scalars(self, stmt):
            executed.append(_compile_mysql(stmt))
            return SimpleNamespace(all=lambda: [{'faq_id': 'f1', 'question': 'q2', 'answer': 'a2'}])

        @contextmanager
        def begin_nested(self):
            yield

    item = {'faq_id': 'f1', 'version': 'v2', 'operation': 'update', 'question': 'q2', 'answer': 'a2'}
    _apply_faq(FakeConn(enabled_value=True), item, None, publish=True)

    assert any(sql.startswith('INSERT IGNORE INTO qa_faq_head') for sql in executed)
    assert any(sql.startswith('UPDATE qa_faq_current SET content=') for sql in executed)
    assert any(sql.startswith('SELECT qa_faq_current.enabled') for sql in executed)
    assert any(sql.startswith('INSERT IGNORE INTO qa_faq_snapshots') for sql in executed)
    assert all('RETURNING' not in sql.upper() for sql in executed)
    assert all('ON CONFLICT' not in sql.upper() for sql in executed)


def test_turn_store_mysql_sql_helpers_submit_initialize_and_events():
    # Verify _ensure_push_head and _publish_faq emit INSERT IGNORE on MySQL
    seen_sql = []
    fake_conn = SimpleNamespace(
        dialect=mysql_dialect.dialect(),
        execute=lambda stmt, *a, **kw: seen_sql.append(_compile_mysql(stmt)),
        scalars=lambda stmt: SimpleNamespace(all=lambda: []),
        begin_nested=lambda: contextmanager(lambda: (yield))(),
    )
    _ensure_push_head(fake_conn)
    _publish_faq(fake_conn, None)
    assert seen_sql[0].startswith('INSERT IGNORE INTO qa_faq_head')
    assert any(s.startswith('INSERT IGNORE INTO qa_faq_snapshots') for s in seen_sql)
    assert all('ON CONFLICT' not in s.upper() for s in seen_sql)

    # Verify TurnStore._store_inputs, _ensure_schema_in_tx, submit(), and events() on MySQL
    store = TurnStore('mysql://u:p@127.0.0.1:3306/preflight')
    try:
        store._has_index_snapshots = True
        stored_sql = []
        tx_conn = SimpleNamespace(
            dialect=mysql_dialect.dialect(),
            execute=lambda stmt, *a, **kw: stored_sql.append(
                _compile_mysql(stmt) if hasattr(stmt, 'compile') else str(stmt)
            ),
        )
        pinned = store._store_inputs(tx_conn, {'scope': [['d1', 1, 'a.pdf']]})
        assert 'snapshot_id' in pinned
        assert stored_sql[0].startswith('INSERT IGNORE INTO qa_index_snapshots')

        # Verify _ensure_schema_in_tx creates MySQL-safe indexes (no IF NOT EXISTS, no WHERE)
        idx_sql = []
        idx_conn = SimpleNamespace(
            dialect=mysql_dialect.dialect(),
            execute=lambda stmt, *a, **kw: idx_sql.append(str(stmt)),
        )
        insp = MagicMock()
        insp.get_indexes.return_value = []
        with patch('preflight_ai.platform.db_compat.inspect', return_value=insp):
            store._ensure_schema_in_tx(idx_conn)
        assert idx_sql == [
            'CREATE INDEX ix_qa_turns_active_queue ON qa_turns (status, deadline, lease_until, created_at)',
            'CREATE INDEX ix_qa_turns_created_session ON qa_turns (created_at, session_id)',
        ]

        # Verify initialize() runs schema_lock + metadata.create_all + MySQL indexes + INSERT IGNORE faq_head
        init_sql = []
        init_scalars = []
        create_all_called = []

        class InitConn:
            dialect = mysql_dialect.dialect()

            def scalar(self, stmt, params=None):
                init_scalars.append((str(stmt), params))
                return 1

            def execute(self, stmt, *a, **kw):
                init_sql.append(_compile_mysql(stmt) if hasattr(stmt, 'compile') else str(stmt))

        init_conn = InitConn()

        @contextmanager
        def fake_init_tx():
            yield init_conn

        store._transaction = fake_init_tx
        with (
            patch.object(qa_turn_store.metadata, 'create_all', side_effect=lambda c: create_all_called.append(c)),
            patch('preflight_ai.platform.db_compat.inspect', return_value=insp),
        ):
            store.initialize()
        assert create_all_called == [init_conn]
        assert any('GET_LOCK' in s for s, _ in init_scalars)
        assert any('RELEASE_LOCK' in s for s, _ in init_scalars)
        assert init_sql[-1].startswith('INSERT IGNORE INTO qa_faq_head')
        assert all('ON CONFLICT' not in s.upper() for s in init_sql)
        assert all('IF NOT EXISTS' not in s for s in init_sql)

        # Verify submit() uses INSERT IGNORE for qa_sessions and LOCK IN SHARE MODE (not KEY SHARE)
        submit_sql = []

        class SubmitConn:
            dialect = mysql_dialect.dialect()

            def execute(self, stmt, *a, **kw):
                sql = _compile_mysql(stmt)
                submit_sql.append(sql)
                return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: None))

            def scalar(self, stmt, *a, **kw):
                sql = _compile_mysql(stmt)
                submit_sql.append(sql)
                if 'UNIX_TIMESTAMP(NOW(6))' in sql:
                    return Decimal('1700000000.500000')
                if 'qa_sessions.position' in sql:
                    return 0
                if 'qa_turns.question' in sql:
                    return None
                if 'qa_faq_head.etag' in sql:
                    return 'push:abc'
                if 'qa_faq_snapshots.etag' in sql:
                    return 'push:abc'
                return None

        submit_conn = SubmitConn()

        @contextmanager
        def fake_tx():
            yield submit_conn

        store._transaction = fake_tx
        err = store.submit('s1', 'r1', '问题', {'scope': None}, 30, lambda rid: ('done', {'status': 'timeout'}))
        assert err is None
        assert any(s.startswith('INSERT IGNORE INTO qa_sessions') for s in submit_sql)
        pin_queries = [s for s in submit_sql if 'FROM qa_faq_snapshots' in s]
        assert len(pin_queries) == 1
        assert 'LOCK IN SHARE MODE' in pin_queries[0]
        assert 'KEY SHARE' not in pin_queries[0]

        # Verify events() fetches UNIX_TIMESTAMP(NOW(6)) in a single narrow query without `inputs`
        event_sql = []

        class EventsConn:
            dialect = mysql_dialect.dialect()

            def execute(self, stmt, *a, **kw):
                event_sql.append(_compile_mysql(stmt))
                row = {
                    'status': None,
                    'deadline': 1700000030.5,
                    'events': [['progress', {'stage': 'faq_match'}]],
                    'now': Decimal('1700000005.250000'),
                }
                return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: row))

        @contextmanager
        def fake_connect():
            yield EventsConn()

        store.engine = SimpleNamespace(connect=fake_connect, dispose=lambda: None, dialect=mysql_dialect.dialect())
        frames = store.events('s1', 'r1', lambda rid: ('done', {'status': 'timeout'}))
        assert frames == [('progress', {'stage': 'faq_match'})]
        assert len(event_sql) == 1
        assert 'UNIX_TIMESTAMP(NOW(6))' in event_sql[0]
        assert 'inputs' not in event_sql[0].lower()
    finally:
        store.close()


def test_index_store_mysql_sql_compilation_ensure_schema_and_char_length():
    # active_scope_query compiles cleanly on MySQL with COALESCE and without legacy _formal_source NOT LIKE filter.
    scope_sql = _compile_mysql(active_scope_query())
    assert 'coalesce(' in scope_sql.lower()
    assert 'JSON_EXTRACT' in scope_sql
    assert 'NOT LIKE' not in scope_sql
    assert 'qa-workbench-originals.invalid' not in scope_sql

    store = IndexStore('mysql://u:p@127.0.0.1:3306/preflight')
    try:
        # _document(create=True) and _queue_notice() emit INSERT IGNORE
        doc_sql = []
        fake_conn = SimpleNamespace(
            dialect=mysql_dialect.dialect(),
            execute=lambda stmt, *a, **kw: (
                doc_sql.append(_compile_mysql(stmt)),
                SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: {'document_id': 'd1'})),
            )[1],
        )
        store._document(fake_conn, 'd1', create=True)
        assert doc_sql[0].startswith('INSERT IGNORE INTO qa_index_documents')
        assert 'ON CONFLICT' not in doc_sql[0]

        notice_sql = []
        notice_conn = SimpleNamespace(
            dialect=mysql_dialect.dialect(),
            execute=lambda stmt, *a, **kw: notice_sql.append(_compile_mysql(stmt)),
        )
        store._queue_notice(notice_conn, {'document_id': 'd1', 'version': 1}, 'completed', 1700000000.5)
        assert notice_sql[0].startswith('INSERT IGNORE INTO qa_index_outbox')
        assert 'ON CONFLICT' not in notice_sql[0]

        # ensure_schema() on MySQL: schema_lock + MySQL indexes + CHAR_LENGTH backfill + postings backfill outside lock
        schema_sql = []
        scalar_calls = []
        timeline = []

        class SchemaConn:
            dialect = mysql_dialect.dialect()

            def scalar(self, stmt, params=None):
                sql = str(stmt)
                scalar_calls.append((sql, params))
                if 'GET_LOCK' in sql:
                    timeline.append('GET_LOCK')
                elif 'RELEASE_LOCK' in sql:
                    timeline.append('RELEASE_LOCK')
                return 1

            def execute(self, stmt, params=None):
                sql = _compile_mysql(stmt) if hasattr(stmt, 'compile') else str(stmt)
                schema_sql.append((sql, params))
                if sql.startswith('INSERT IGNORE INTO qa_index_postings'):
                    timeline.append('INSERT_POSTINGS')
                if sql.startswith('SELECT document_id, version FROM qa_index_versions'):
                    return SimpleNamespace(all=lambda: [('d1', 1)])
                if sql.startswith('SELECT qa_index_versions.status, postings_ready'):
                    return SimpleNamespace(first=lambda: ('completed', False))
                if sql.startswith('SELECT COUNT(*)'):
                    return SimpleNamespace(one=lambda: (2, 18))
                if 'FROM qa_index_chunks' in sql and 'qa_index_chunks.terms' in sql:
                    return SimpleNamespace(
                        mappings=lambda: SimpleNamespace(
                            all=lambda: [
                                {
                                    'position': 0,
                                    'quote': '燃油检查规程',
                                    'locator': {'section': '燃油检查'},
                                    'terms': ' 燃油 检查 ',
                                }
                            ]
                        )
                    )
                return SimpleNamespace()

        tx_count = [0]

        @contextmanager
        def fake_tx():
            tx_count[0] += 1
            timeline.append(f'TX_{tx_count[0]}')
            yield SchemaConn()

        insp = MagicMock()
        insp.get_indexes.return_value = []
        insp.get_columns.return_value = [{'name': 'document_id'}, {'name': 'version'}]

        store._transaction = fake_tx
        with (
            patch('preflight_ai.platform.db_compat.inspect', return_value=insp),
            patch('preflight_ai.platform.qa_index_store.inspect', return_value=insp),
        ):
            store.ensure_schema()

        assert any('GET_LOCK' in s for s, _ in scalar_calls)
        assert any('RELEASE_LOCK' in s for s, _ in scalar_calls)
        # Postings backfill MUST run strictly after RELEASE_LOCK in its own transaction!
        assert timeline.index('RELEASE_LOCK') < timeline.index('INSERT_POSTINGS')
        assert tx_count[0] == 3  # 1: DDL under schema_lock, 2: list missing versions, 3: per-version postings backfill
        sql_texts = [s for s, _ in schema_sql]
        assert 'CREATE INDEX ix_qa_index_versions_active_queue ON qa_index_versions (status, queued_at, lease_until)' in sql_texts
        assert 'CREATE INDEX ix_qa_index_outbox_pending ON qa_index_outbox (ready_at, lease_until)' in sql_texts
        assert 'CREATE INDEX ix_qa_index_postings_doc_ver ON qa_index_postings (document_id, version)' in sql_texts
        assert 'ALTER TABLE qa_index_versions ADD COLUMN postings_ready BOOLEAN' in sql_texts
        assert 'ALTER TABLE qa_index_chunks ADD COLUMN embedding_blob MEDIUMBLOB' in sql_texts
        assert any('FOR UPDATE' in s and 'postings_ready' in s for s in sql_texts)
        assert any(s.startswith('INSERT IGNORE INTO qa_index_postings') for s in sql_texts)
        assert any('CHAR_LENGTH(quote)' in s for s in sql_texts)
        assert not any(re.search(r'(?<!CHAR_)LENGTH\(quote\)', s) for s in sql_texts)
        assert all('IF NOT EXISTS' not in s for s in sql_texts)
        assert all('terms_tsv' not in s and 'pg_extension' not in s for s in sql_texts)

        # lexical() resolves eligible versions cleanly on MySQL without legacy SQL LIKE / _formal_source scans.
        lex_sql = []

        class LexConn:
            dialect = mysql_dialect.dialect()

            def execute(self, stmt, *a, **kw):
                lex_sql.append(_compile_mysql(stmt))
                return SimpleNamespace(all=lambda: [])

        @contextmanager
        def fake_connect():
            yield LexConn()

        store._schema_caps = {'stats': True, 'pgvector': False, 'postings': True, 'embedding_blob': True}
        store.engine = SimpleNamespace(connect=fake_connect, dispose=lambda: None, dialect=mysql_dialect.dialect())
        assert store.lexical([['d1', 1]], ['foo bar'], 5) == []
        assert len(lex_sql) == 1
        assert 'NOT LIKE' not in lex_sql[0]
        assert 'qa_index_versions' in lex_sql[0]
    finally:
        store.close()


def test_index_store_ensure_schema_ignores_mysql_1060_duplicate_column_race():
    store = IndexStore('mysql://u:p@127.0.0.1:3306/preflight')
    try:
        altered = []

        class RaceConn:
            dialect = mysql_dialect.dialect()

            def scalar(self, stmt, params=None):
                # Simulate OceanBase without GET_LOCK support -> degrades to lockless DDL
                raise OperationalError(str(stmt), params or {}, Exception(1305, 'FUNCTION GET_LOCK does not exist'))

            def execute(self, stmt, params=None):
                sql = str(stmt)
                if (
                    sql.startswith('ALTER TABLE qa_index_versions ADD COLUMN')
                    or sql.startswith('ALTER TABLE qa_index_chunks ADD COLUMN')
                ):
                    altered.append(sql)
                    raise OperationalError(sql, {}, Exception(1060, "Duplicate column name"))
                if sql.startswith('SELECT document_id, version FROM qa_index_versions'):
                    return SimpleNamespace(all=lambda: [])
                return SimpleNamespace()

        @contextmanager
        def fake_tx():
            yield RaceConn()

        insp = MagicMock()
        insp.get_indexes.return_value = [
            {'name': 'ix_qa_index_versions_active_queue'},
            {'name': 'ix_qa_index_outbox_pending'},
            {'name': 'ix_qa_index_postings_doc_ver'},
        ]
        insp.get_columns.return_value = [{'name': 'document_id'}, {'name': 'version'}]

        store._transaction = fake_tx
        with (
            patch('preflight_ai.platform.db_compat.inspect', return_value=insp),
            patch('preflight_ai.platform.qa_index_store.inspect', return_value=insp),
        ):
            store.ensure_schema()

        assert altered == [
            'ALTER TABLE qa_index_versions ADD COLUMN chunk_count INTEGER',
            'ALTER TABLE qa_index_versions ADD COLUMN total_chars INTEGER',
            'ALTER TABLE qa_index_versions ADD COLUMN postings_ready BOOLEAN',
            'ALTER TABLE qa_index_versions ADD COLUMN updated_at DOUBLE',
            'ALTER TABLE qa_index_chunks ADD COLUMN embedding_blob MEDIUMBLOB',
        ]

        # Non-1060 MySQL error must still propagate.
        class DeniedConn(RaceConn):
            def execute(self, stmt, params=None):
                sql = str(stmt)
                if sql.startswith('ALTER TABLE qa_index_versions ADD COLUMN'):
                    raise OperationalError(sql, {}, Exception(1142, 'ALTER command denied'))
                return SimpleNamespace(all=lambda: [])

        @contextmanager
        def fake_denied_tx():
            yield DeniedConn()

        store._transaction = fake_denied_tx
        with (
            patch('preflight_ai.platform.db_compat.inspect', return_value=insp),
            patch('preflight_ai.platform.qa_index_store.inspect', return_value=insp),
            pytest.raises(OperationalError),
        ):
            store.ensure_schema()
    finally:
        store.close()


def test_qa_worker_index_threads_for_mysql_pg_and_sqlite(monkeypatch):
    monkeypatch.delenv('QA_INDEX_CONCURRENCY', raising=False)
    assert qa_worker._resolved_index_threads(is_server_db=True) == 2
    assert qa_worker._resolved_index_threads(is_postgres=True) == 2
    assert qa_worker._resolved_index_threads(is_server_db=False, is_postgres=False) == 1
    assert qa_worker._resolved_index_threads(3, is_server_db=False) == 3

    monkeypatch.setenv('QA_INDEX_CONCURRENCY', '4')
    assert qa_worker._resolved_index_threads(is_server_db=False) == 4
    monkeypatch.delenv('QA_INDEX_CONCURRENCY', raising=False)

    # Verify serve() uses single-dispatcher threads for MySQL without spawning PgListenHub
    mysql_engine = create_engine('mysql+pymysql://u:p@127.0.0.1:3306/preflight?charset=utf8mb4')
    pg_target = SimpleNamespace(dialect=pg_dialect.dialect())
    sq_engine = create_engine('sqlite:///:memory:')
    try:
        recorded_loops = []
        started_threads = []

        def fake_loop(stop_ev, interval, step, name, *, wake=None, poll=None, **_kw):
            recorded_loops.append((name, interval, wake, poll))

        orig_thread = qa_worker.Thread

        class SpyThread(orig_thread):
            def __init__(self, *args, **kwargs):
                started_threads.append(kwargs.get('name'))
                super().__init__(*args, **kwargs)

        stop = Event()
        stop.set()
        turns_stub = SimpleNamespace(store=SimpleNamespace(engine=mysql_engine), once=lambda: False)
        knowledge_stub = SimpleNamespace(
            store=SimpleNamespace(engine=mysql_engine),
            once=lambda: False,
            notify_once=lambda: False,
        )
        listen_mock = MagicMock()
        with (
            patch.object(qa_worker, '_loop', fake_loop),
            patch.object(qa_worker, 'Thread', SpyThread),
            patch.object(qa_worker, 'PgListenHub', listen_mock),
        ):
            qa_worker.serve(stop, turns=turns_stub, knowledge=knowledge_stub, poll_seconds=0.25, turn_threads=4)
        listen_mock.assert_not_called()
        # Single dispatcher thread per queue (turn / index / callback), eliminating N-thread idle polling
        assert started_threads == ['qa-turn-dispatch', 'qa-index-dispatch', 'qa-callback-dispatch']
        assert [name for name, _, _, _ in recorded_loops] == ['turn', 'index', 'callback']
        assert all(wake is None for _, _, wake, _ in recorded_loops)
        assert all(poll is not None for _, _, _, poll in recorded_loops)

        # Sanity check PG dialect still resolves 2 index workers and SQLite resolves 1
        assert qa_worker._resolved_index_threads(is_server_db=qa_worker.is_server_dialect(pg_target)) == 2
        assert qa_worker._resolved_index_threads(is_server_db=qa_worker.is_server_dialect(sq_engine)) == 1
    finally:
        mysql_engine.dispose()
        sq_engine.dispose()


def test_pg_dialect_expressions_remain_intact():
    pg = pg_dialect.dialect()
    turn_ddl = str(CreateTable(turns).compile(dialect=pg))
    assert 'created_at FLOAT NOT NULL' in turn_ddl
    chunk_ddl = str(CreateTable(chunks).compile(dialect=pg))
    assert 'quote TEXT NOT NULL' in chunk_ddl
    pin_sql = str(
        select(faq_snapshots.c.etag)
        .where(faq_snapshots.c.etag == 'e1')
        .with_for_update(read=True, key_share=True)
        .compile(dialect=pg)
    )
    assert 'FOR KEY SHARE' in pin_sql


def test_index_store_cache_deepcopy_and_post_commit_invalidation(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "cache_safe.sqlite").as_posix()}', initialize=True)
    try:
        store.submit('doc-1', 1, {'file_name': 'manual.txt', 'file_url': 'https://files.example/m.txt'})
        claim = store.claim(60)
        assert claim is not None
        rec = {
            'quote': '客舱安全检查规范',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 2, 'section': '安全检查'},
            'terms': ' 客舱 安全 检查 规范 ',
            'embedding': None,
        }
        assert store.finish(claim, records=[rec], actual_format='txt') is True

        # Mutating caller's input dict must NOT corrupt _lex_cache.
        rec['locator']['section'] = 'MUTATED_INPUT'
        cached = store._lex_cache[('doc-1', 1)]
        assert cached['rows'][0]['locator']['section'] == '安全检查'

        # Mutating returned lexical row must NOT corrupt _lex_cache.
        hits = store._rank_lexical_blocks([cached], ['客舱', '安全'], 5)
        assert len(hits) == 1
        hits[0]['locator']['section'] = 'MUTATED_OUTPUT'
        hits[0]['body']['file_name'] = 'MUTATED_BODY'
        assert store._lex_cache[('doc-1', 1)]['rows'][0]['locator']['section'] == '安全检查'
        assert store._lex_cache[('doc-1', 1)]['rows'][0]['body']['file_name'] == 'manual.txt'

        # set_embeddings() must invalidate cache strictly AFTER transaction commit.
        events = []
        orig_tx = store._transaction
        orig_inv = store._invalidate_version_cache

        @contextmanager
        def spy_tx():
            events.append('tx_enter')
            with orig_tx() as conn:
                yield conn
            events.append('tx_exit')

        def spy_inv(doc_id, ver):
            events.append(('invalidate', doc_id, ver))
            orig_inv(doc_id, ver)

        store._transaction = spy_tx
        store._invalidate_version_cache = spy_inv
        assert store.set_embeddings('doc-1', 1, None, 'emb-v1', [(0, [1.0, 0.0])]) is True
        assert events == ['tx_enter', 'tx_exit', ('invalidate', 'doc-1', 1)]
    finally:
        store.close()
