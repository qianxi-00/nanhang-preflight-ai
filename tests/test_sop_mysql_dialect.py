"""MySQL/OceanBase dialect compilation and runtime behavior tests for the SOP/Minutes layer."""
from contextlib import contextmanager
from decimal import Decimal
import re
from threading import Event, Thread
from time import monotonic

import httpx
from sqlalchemy import UniqueConstraint, select
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateIndex, CreateTable

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import NON_PG_IDLE_POLL_SECONDS, Worker
from preflight_ai.app.v08_sender import NON_PG_IDLE_POLL_SECONDS as SENDER_IDLE_POLL_SECONDS, Sender
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import AUDIT_COLUMN_NAMES, insert_ignore
from preflight_ai.platform.sop_v07_store import (
    Store,
    artifacts,
    attempts,
    batches,
    meetings,
    metadata,
    outbox,
    segments,
    tasks,
)


_MYSQL_DIALECT = mysql.dialect()
_PG_DIALECT = postgresql.dialect()
_SQLITE_DIALECT = sqlite.dialect()
_BARE_VARCHAR_RE = re.compile(r'\bVARCHAR\b(?!\s*\()', re.IGNORECASE)


def test_sop_metadata_mysql_ddl_has_bounded_strings_double_timestamps_and_no_partial_indexes():
    ddl_by_table = {}
    for table in metadata.sorted_tables:
        sql = str(CreateTable(table).compile(dialect=_MYSQL_DIALECT))
        ddl_by_table[table.name] = sql
        assert not _BARE_VARCHAR_RE.search(sql), f'bare VARCHAR in {table.name}:\n{sql}'
        # No 32-bit FLOAT columns should survive on MySQL/OceanBase.
        assert not re.search(r'\bFLOAT\b', sql, re.IGNORECASE), f'32-bit FLOAT in {table.name}:\n{sql}'
        for idx in table.indexes:
            idx_sql = str(CreateIndex(idx).compile(dialect=_MYSQL_DIALECT))
            assert 'WHERE' not in idx_sql.upper(), f'partial index leaked to MySQL DDL: {idx_sql}'
            assert 'IF NOT EXISTS' not in idx_sql.upper(), f'IF NOT EXISTS leaked to MySQL DDL: {idx_sql}'

    # Public identifier columns must support the formal 256-char API contract while staying <= 3072B utf8mb4 key limit.
    assert re.search(r'meeting_code\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_meeting'])
    assert re.search(r'meeting_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_segment'])
    assert re.search(r'segment_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_segment'])
    assert re.search(r'meeting_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_batch'])
    assert re.search(r'batch_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_batch'])
    assert re.search(r'meeting_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_task'])
    assert re.search(r'meeting_id\s+VARCHAR\(256\)', ddl_by_table['icc_ai_sop_outbox'])

    # All Unix epoch timestamp columns must compile to 64-bit DOUBLE on MySQL, and FLOAT on PG/SQLite.
    timestamp_cols = [
        segments.c.received_at,
        tasks.c.ready_at,
        tasks.c.created_at,
        tasks.c.lease_until,
        tasks.c.started_at,
        tasks.c.ended_at,
        attempts.c.started_at,
        attempts.c.ended_at,
        outbox.c.ready_at,
    ]
    for col in timestamp_cols:
        assert col.type.compile(dialect=_MYSQL_DIALECT).upper() == 'DOUBLE'
        assert col.type.compile(dialect=_PG_DIALECT).upper() == 'FLOAT'
        assert col.type.compile(dialect=_SQLITE_DIALECT).upper() == 'FLOAT'

    # Hot-path indexes are created by Store.setup() via ensure_index, never as redundant metadata indexes.
    meta_index_names = {idx.name for table in metadata.sorted_tables for idx in table.indexes}
    assert 'IDX_AI_SOP_TASK_HEAD' not in meta_index_names
    assert 'IDX_AI_SOP_OB_UNCONF' not in meta_index_names


def test_sop_7_tables_match_v210_standardization_spec_and_insert_ignore(tmp_path):
    chinese_re = re.compile(r'[\u4e00-\u9fff]')
    snake_re = re.compile(r'^[a-z][a-z0-9_]*$')
    expected_tables = {
        'icc_ai_sop_meeting': ('sop_meeting_id', {'UK_AI_SOP_MTG_CODE'}, set()),
        'icc_ai_sop_segment': ('sop_segment_id', {'UK_AI_SOP_SEG_ADDR', 'UK_AI_SOP_SEG_UID'}, set()),
        'icc_ai_sop_batch': ('sop_batch_id', {'UK_AI_SOP_BATCH_KEY'}, set()),
        'icc_ai_sop_task': (
            'sop_task_id',
            {'UK_AI_SOP_TASK_CODE', 'UK_AI_SOP_TASK_POS'},
            {'IDX_AI_SOP_TASK_READY', 'IDX_AI_SOP_TASK_LEASE'},
        ),
        'icc_ai_sop_artifact': ('sop_artifact_id', {'UK_AI_SOP_ART_KEY'}, set()),
        'icc_ai_sop_attempt': ('sop_attempt_id', {'UK_AI_SOP_ATT_LEASE'}, {'IDX_AI_SOP_ATT_TASK'}),
        'icc_ai_sop_outbox': (
            'sop_outbox_id',
            {'UK_AI_SOP_OB_CODE', 'UK_AI_SOP_OB_TASK', 'UK_AI_SOP_OB_SEQ'},
            {'IDX_AI_SOP_OB_READY'},
        ),
    }
    assert set(metadata.tables) == set(expected_tables)

    for table in metadata.sorted_tables:
        pk_name, expected_uks, expected_idxs = expected_tables[table.name]
        assert snake_re.match(table.name)
        assert table.comment and chinese_re.search(table.comment), f'missing Chinese comment on {table.name}'
        assert len(table.foreign_keys) == 0, f'unexpected FK on {table.name}'
        assert [c.name for c in table.primary_key.columns] == [pk_name]
        assert table.c[pk_name].type.compile(dialect=_MYSQL_DIALECT).upper() == 'BIGINT'
        assert 'id' not in table.c, f'bare id column survived on {table.name}'
        for audit_col in AUDIT_COLUMN_NAMES:
            assert audit_col in table.c, f'missing audit column {audit_col} on {table.name}'
        for col in table.columns:
            assert snake_re.match(col.name), f'non-snake_case column {table.name}.{col.name}'
            assert col.comment and chinese_re.search(col.comment), f'missing Chinese comment on {table.name}.{col.name}'
            assert 'TIMESTAMP' not in col.type.compile(dialect=_MYSQL_DIALECT).upper()
        uks = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
        assert all(c.name and c.name.startswith('UK_AI_SOP_') and len(c.name) <= 30 for c in uks)
        assert {c.name for c in uks} == expected_uks
        assert all(idx.name and idx.name.startswith('IDX_AI_SOP_') and len(idx.name) <= 30 for idx in table.indexes)
        assert {idx.name for idx in table.indexes} == expected_idxs
        mysql_ddl = str(CreateTable(table).compile(dialect=_MYSQL_DIALECT))
        assert f"DEFAULT CHARSET=utf8mb4 COMMENT='{table.comment}'" in mysql_ddl
        assert f'{pk_name} BIGINT NOT NULL AUTO_INCREMENT' in mysql_ddl

    # Verify enum comments on status columns
    for token in ('queued', 'running', 'succeeded', 'failed', 'absorbed'):
        assert token in (tasks.c.status.comment or '')
    for token in ('pending', 'sending', 'confirmed', 'quarantined'):
        assert token in (outbox.c.status.comment or '')

    # Verify insert_ignore against UK_AI_SOP_* constraints works on SQLite and compiles on PG & MySQL.
    store = Store(f'sqlite:///{tmp_path / "ignore.db"}')
    store.setup()
    try:
        with store.transaction() as conn:
            stmt1 = insert_ignore(
                conn,
                meetings,
                {'meeting_code': 'm-ig', 'snapshot_id': 's1', 'rules': [], 'state': {}},
                index_elements=['meeting_code'],
            )
            assert conn.execute(stmt1).rowcount == 1
            assert conn.execute(stmt1).rowcount == 0
            stmt_art = insert_ignore(
                conn,
                artifacts,
                {'task_id': 't-1', 'work_key': 'wk-1', 'body': {'ok': True}},
                index_elements=['task_id', 'work_key'],
            )
            assert conn.execute(stmt_art).rowcount == 1
            assert conn.execute(stmt_art).rowcount == 0
        for dialect in (_PG_DIALECT, _MYSQL_DIALECT):
            sql_m = str(
                insert_ignore(
                    dialect,
                    meetings,
                    {'meeting_code': 'm-ig', 'snapshot_id': 's1', 'rules': [], 'state': {}},
                    index_elements=['meeting_code'],
                ).compile(dialect=dialect)
            )
            assert 'icc_ai_sop_meeting' in sql_m
            assert 'ON CONFLICT' in sql_m if dialect is _PG_DIALECT else 'INSERT IGNORE' in sql_m
    finally:
        store.close()


def test_store_init_dialect_flags_and_pools():
    mysql_store = Store('mysql://user%40tenant%23cluster:secret@127.0.0.1:2881/preflight')
    try:
        assert mysql_store.engine.url.drivername == 'mysql+pymysql'
        assert mysql_store.engine.url.query.get('charset') == 'utf8mb4'
        assert mysql_store.postgres is False
        assert mysql_store.mysql is True
        assert mysql_store.sqlite is False
        assert mysql_store.server_db is True
        assert mysql_store.postgres_dsn is None
        assert mysql_store._health_engine is not None
        assert mysql_store.engine.pool._recycle == 1800
        assert mysql_store._health_engine.pool._recycle == 1800
        assert mysql_store._health_engine.pool.size() == 2
    finally:
        mysql_store.close()

    try:
        import psycopg  # noqa: F401
    except ImportError:
        psycopg_available = False
    else:
        psycopg_available = True
    if psycopg_available:
        pg_store = Store('postgresql://user:secret@127.0.0.1:5432/preflight')
        try:
            assert pg_store.engine.url.drivername == 'postgresql+psycopg'
            assert pg_store.postgres is True
            assert pg_store.mysql is False
            assert pg_store.sqlite is False
            assert pg_store.server_db is True
            assert pg_store.postgres_dsn == 'postgresql://user:secret@127.0.0.1:5432/preflight'
            assert pg_store._health_engine is not None
        finally:
            pg_store.close()

    sqlite_store = Store('sqlite:///:memory:')
    try:
        assert sqlite_store.postgres is False
        assert sqlite_store.mysql is False
        assert sqlite_store.sqlite is True
        assert sqlite_store.server_db is False
        assert sqlite_store.postgres_dsn is None
        assert sqlite_store._health_engine is None
    finally:
        sqlite_store.close()


def test_store_setup_on_mysql_uses_schema_lock_and_optimal_composite_indexes(monkeypatch):
    store = Store('mysql://user:pass@127.0.0.1:3306/preflight')
    executed = []
    existing_indexes: dict[str, list[dict]] = {'icc_ai_sop_task': [], 'icc_ai_sop_outbox': []}

    class FakeMySQLConn:
        dialect = _MYSQL_DIALECT

        def scalar(self, stmt, params=None):
            executed.append(('scalar', str(stmt), params))
            return 1

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append(('execute', sql, params))
            match = re.match(r'CREATE INDEX (\w+) ON (\w+) \(([^)]+)\)', sql)
            if match:
                cols = [c.strip() for c in match.group(3).split(',')]
                existing_indexes.setdefault(match.group(2), []).append({'name': match.group(1), 'column_names': cols})
            drop = re.match(r'DROP INDEX (\w+) ON (\w+)', sql)
            if drop:
                existing_indexes[drop.group(2)] = [
                    idx for idx in existing_indexes.get(drop.group(2), []) if idx['name'] != drop.group(1)
                ]

    class FakeInspector:
        def get_indexes(self, table_name):
            return list(existing_indexes.get(table_name, []))

    fake_conn = FakeMySQLConn()

    @contextmanager
    def fake_begin():
        yield fake_conn

    create_all_calls = []
    monkeypatch.setattr(store.engine, 'begin', fake_begin)
    monkeypatch.setattr(metadata, 'create_all', lambda conn: create_all_calls.append(conn))
    monkeypatch.setattr('preflight_ai.platform.db_compat.inspect', lambda _conn: FakeInspector())
    monkeypatch.setattr('preflight_ai.platform.sop_v07_store.inspect', lambda _conn: FakeInspector())

    try:
        store.setup()
        assert create_all_calls == [fake_conn]
        scalar_sqls = [sql for kind, sql, _ in executed if kind == 'scalar']
        assert any('GET_LOCK' in sql for sql in scalar_sqls)
        assert any('RELEASE_LOCK' in sql for sql in scalar_sqls)
        index_sqls = [sql for kind, sql, _ in executed if kind == 'execute']
        assert index_sqls == [
            'CREATE INDEX IDX_AI_SOP_TASK_HEAD ON icc_ai_sop_task (status, meeting_id, position)',
            'CREATE INDEX IDX_AI_SOP_OB_UNCONF ON icc_ai_sop_outbox (meeting_id, event_seq, status)',
        ]

        # Second call is completely idempotent (no duplicate CREATE INDEX).
        executed.clear()
        store.setup()
        assert [sql for kind, sql, _ in executed if kind == 'execute'] == []
    finally:
        store.close()


def test_store_now_transaction_notify_and_fenced_locking_on_mysql(monkeypatch):
    store = Store('mysql://user:pass@127.0.0.1:3306/preflight')
    try:
        # 1) now() executes UNIX_TIMESTAMP(NOW(6)) and converts Decimal -> float.
        seen_now_sql = []

        class FakeNowConn:
            dialect = _MYSQL_DIALECT

            def scalar(self, stmt):
                seen_now_sql.append(str(stmt))
                return Decimal('1796732438.123456')

        now = store.now(FakeNowConn())
        assert isinstance(now, float)
        assert abs(now - 1796732438.123456) < 1e-6
        assert seen_now_sql == ['SELECT UNIX_TIMESTAMP(NOW(6))']

        # 2) transaction() must NOT run SQLite's BEGIN IMMEDIATE on MySQL.
        driver_sqls = []

        class FakeTxConn:
            dialect = _MYSQL_DIALECT

            def exec_driver_sql(self, sql):
                driver_sqls.append(sql)

        @contextmanager
        def fake_begin():
            yield FakeTxConn()

        monkeypatch.setattr(store.engine, 'begin', fake_begin)
        with store.transaction() as conn:
            assert isinstance(conn, FakeTxConn)
        assert driver_sqls == []

        # 3) notify() is a safe no-op on MySQL (never touches engine).
        store.notify('sop_v07_task')

        # 4) fenced() and fenced_meeting() enable FOR UPDATE on MySQL (server_db=True).
        recorded_locks = []
        claim = {'id': 'task-1', 'meeting_id': 'm-1', 'lease': 'lease-1'}
        running_row = {
            'id': 'task-1',
            'meeting_id': 'm-1',
            'status': 'running',
            'lease': 'lease-1',
            'lease_until': 2000.0,
            'started_at': 1000.0,
            'plan': {'deadline_seconds': 600},
        }
        store.clock = lambda: 1010.0

        def fake_task(conn, task_id, *, for_update=False):
            recorded_locks.append(('task', for_update))
            return running_row

        def fake_meeting(conn, meeting_id, *, for_update=True, skip_locked=False):
            recorded_locks.append(('meeting', for_update, skip_locked))
            return {'id': meeting_id, 'state': {}}

        monkeypatch.setattr(store, 'task', fake_task)
        monkeypatch.setattr(store, 'meeting', fake_meeting)

        with store.fenced(claim):
            pass
        with store.fenced_meeting(claim):
            pass
        assert recorded_locks == [
            ('task', True),
            ('meeting', True, False),
            ('task', True),
        ]
    finally:
        store.close()


def test_mysql_row_locking_and_query_compilation_for_queue_sender_and_sop_primary(monkeypatch):
    # 1) Queue.claim() passes for_update=True, skip_locked=True on MySQL.
    store = Store('mysql://user:pass@127.0.0.1:3306/preflight')
    try:
        settings = Settings(_env_file=None, database_url='mysql://user:pass@127.0.0.1:3306/preflight')
        queue = Queue(SopService(store, settings))
        seen = []

        @contextmanager
        def fake_tx():
            yield object()

        def fake_meeting(conn, meeting_id, *, for_update=True, skip_locked=False):
            seen.append((meeting_id, for_update, skip_locked))
            return None

        monkeypatch.setattr(store, 'transaction', fake_tx)
        monkeypatch.setattr(store, 'meeting', fake_meeting)
        assert queue.claim('m-lock') is None
        assert seen == [('m-lock', True, True)]

        # 2) Verify FOR UPDATE SKIP LOCKED compiles cleanly for both meetings and outbox on MySQL.
        meeting_sql = str(
            select(meetings).where(meetings.c.meeting_code == 'm1').with_for_update(skip_locked=True)
            .compile(dialect=_MYSQL_DIALECT)
        )
        assert 'FOR UPDATE SKIP LOCKED' in meeting_sql

        # 3) Sender.claim() executes FOR UPDATE SKIP LOCKED on MySQL.
        captured_stmts = []

        class FakeMappingsResult:
            def mappings(self):
                return self

            def first(self):
                return None

        class FakeSenderConn:
            dialect = _MYSQL_DIALECT

            def execute(self, stmt):
                captured_stmts.append(stmt)
                return FakeMappingsResult()

        @contextmanager
        def fake_sender_tx():
            yield FakeSenderConn()

        store.clock = lambda: 1000.0
        monkeypatch.setattr(store, 'transaction', fake_sender_tx)
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as http:
            sender = Sender(store, http, 'https://receiver.test/results', 'tok')
            assert sender.claim() is None
        assert len(captured_stmts) == 1
        sender_sql = str(captured_stmts[0].compile(dialect=_MYSQL_DIALECT))
        assert 'FOR UPDATE SKIP LOCKED' in sender_sql

        # 4) sop_primary legacy protocol query compiles using JSON_EXTRACT + JSON_UNQUOTE (no PG ->>).
        protocol = meetings.c.state['protocol'].as_string()
        primary_sql = str(
            select(meetings.c.meeting_code)
            .where(protocol.is_(None) | (protocol == '0.7.0'))
            .compile(dialect=_MYSQL_DIALECT, compile_kwargs={'literal_binds': True})
        )
        assert 'JSON_EXTRACT' in primary_sql
        assert 'JSON_UNQUOTE' in primary_sql
        assert '->>' not in primary_sql
        assert 'IS NULL' in primary_sql
        assert "'0.7.0'" in primary_sql

        # 5) Queue.candidates() compiles cleanly on MySQL (GROUP BY + JOIN + ORDER BY + LIMIT).
        candidate_stmts = []

        class FakeCandidateConn:
            dialect = _MYSQL_DIALECT

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def scalars(self, stmt):
                candidate_stmts.append(stmt)
                return self

            def all(self):
                return []

        monkeypatch.setattr(store.engine, 'connect', lambda: FakeCandidateConn())
        assert queue.candidates(limit=16) == []
        assert len(candidate_stmts) == 1
        cand_sql = str(candidate_stmts[0].compile(dialect=_MYSQL_DIALECT))
        assert 'GROUP BY' in cand_sql
        assert 'LIMIT' in cand_sql
    finally:
        store.close()


def test_create_app_skips_setup_for_mysql_and_runs_setup_for_sqlite(tmp_path, monkeypatch):
    mysql_store = Store('mysql://user:pass@127.0.0.1:3306/preflight')
    mysql_setup_calls = []
    monkeypatch.setattr(mysql_store, 'setup', lambda: mysql_setup_calls.append(True))
    try:
        settings = Settings(
            _env_file=None,
            database_url='mysql://user:pass@127.0.0.1:3306/preflight',
            service_token='tok',
            qa_enabled=False,
            risk_interpretation_enabled=False,
        )
        create_app(settings, store=mysql_store)
        assert mysql_setup_calls == []
    finally:
        mysql_store.close()

    sqlite_store = Store(f'sqlite:///{tmp_path / "api.db"}')
    sqlite_setup_calls = []
    orig_setup = sqlite_store.setup
    monkeypatch.setattr(sqlite_store, 'setup', lambda: (sqlite_setup_calls.append(True), orig_setup()))
    try:
        settings = Settings(
            _env_file=None,
            database_url=f'sqlite:///{tmp_path / "api.db"}',
            service_token='tok',
            qa_enabled=False,
            risk_interpretation_enabled=False,
        )
        create_app(settings, store=sqlite_store)
        assert sqlite_setup_calls == [True]
    finally:
        sqlite_store.close()


def test_worker_and_sender_non_pg_loops_use_adaptive_poll_and_stop_promptly(tmp_path, monkeypatch):
    store = Store(f'sqlite:///{tmp_path / "poll.db"}')
    store.setup()
    store.setup()  # Verify SQLite setup() remains idempotent.
    try:
        settings = Settings(
            _env_file=None,
            database_url=f'sqlite:///{tmp_path / "poll.db"}',
            service_token='tok',
            qa_enabled=False,
            risk_interpretation_enabled=False,
        )
        # 1) Worker non-PG loop without UDP uses AdaptivePoll (skipping extra next_wakeup_delay) and stops promptly.
        worker = Worker(SopService(store, settings), lambda *a, **kw: None)
        worker_waits = []
        worker_delay_calls = []
        orig_wait = worker._wait

        def track_wait(seconds):
            worker_waits.append(seconds)
            orig_wait(seconds)

        def track_delay(max_wait=30.0):
            worker_delay_calls.append(max_wait)
            return max_wait

        monkeypatch.setattr(worker, '_wait', track_wait)
        monkeypatch.setattr(worker.queue, 'next_wakeup_delay', track_delay)
        t_worker = Thread(target=worker.run, daemon=True)
        t_worker.start()
        deadline = monotonic() + 2.0
        while not worker_waits and monotonic() < deadline:
            pass
        assert worker_waits and 0.15 <= worker_waits[0] <= NON_PG_IDLE_POLL_SECONDS
        assert worker_delay_calls == []
        stop_started = monotonic()
        worker.request_stop()
        t_worker.join(timeout=2.0)
        assert not t_worker.is_alive()
        assert monotonic() - stop_started < 0.5

        # 2) Worker uses adaptive wait (or idle_cap when full) instead of 5 QPS fixed 0.2s polling while active.
        active_worker = Worker(SopService(store, settings), lambda *a, **kw: None)
        gate = Event()
        active_waits = []
        claimed_once = [False]

        def fake_claims():
            if not claimed_once[0]:
                claimed_once[0] = True
                yield {'id': 'task-1', 'meeting_id': 'm1', 'kind': 'main_final_review', 'target': 1, 'recoveries': 0}

        def block_execute(_claim):
            gate.wait(2.0)

        def record_wait(seconds):
            active_waits.append(seconds)
            gate.set()
            active_worker.request_stop()

        monkeypatch.setattr(active_worker, 'claims', fake_claims)
        monkeypatch.setattr(active_worker, 'execute', block_execute)
        monkeypatch.setattr(active_worker, '_wait', record_wait)
        active_worker.run()
        assert len(active_waits) == 1 and 0.05 <= active_waits[0] <= NON_PG_IDLE_POLL_SECONDS

        # 3) Sender non-PG loop uses AdaptivePoll capped by SENDER_IDLE_POLL_SECONDS and stops promptly on request_stop().
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as http:
            sender = Sender(store, http, 'https://receiver.test/results', 'tok')
            sender_sleeps = []
            orig_sleep = sender._sleep

            def track_sleep(seconds):
                sender_sleeps.append(seconds)
                orig_sleep(seconds)

            monkeypatch.setattr(sender, '_sleep', track_sleep)
            t_sender = Thread(target=sender.run, daemon=True)
            t_sender.start()
            deadline = monotonic() + 2.0
            while not sender_sleeps and monotonic() < deadline:
                pass
            assert sender_sleeps and 0.2 <= sender_sleeps[0] <= SENDER_IDLE_POLL_SECONDS
            stop_started = monotonic()
            sender.request_stop()
            t_sender.join(timeout=2.0)
            assert not t_sender.is_alive()
            assert monotonic() - stop_started < 0.5
    finally:
        store.close()


def test_next_wakeup_delay_and_sender_next_ready_delay_handle_decimal_aggregates(tmp_path, monkeypatch):
    store = Store(f'sqlite:///{tmp_path / "dec.db"}')
    store.setup()
    store.clock = lambda: 1000.0
    try:
        settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "dec.db"}')
        queue = Queue(SopService(store, settings))

        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def scalar(self, _stmt):
                return Decimal('1000.400000')

        monkeypatch.setattr(store.engine, 'connect', lambda: FakeConn())
        assert abs(queue.next_wakeup_delay(1.0) - 0.4) < 1e-6

        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as http:
            sender = Sender(store, http, 'https://receiver.test/results', 'tok')
            assert abs(sender._next_ready_delay(1.0) - 0.5) < 1e-6
    finally:
        store.close()


def test_worker_non_pg_storage_backoff_skips_next_wakeup_delay(tmp_path, monkeypatch):
    from preflight_ai.app import v07_worker

    store = Store(f'sqlite:///{tmp_path / "backoff.db"}')
    store.setup()
    try:
        settings = Settings(
            _env_file=None,
            database_url=f'sqlite:///{tmp_path / "backoff.db"}',
            service_token='tok',
            qa_enabled=False,
            risk_interpretation_enabled=False,
        )
        worker = Worker(SopService(store, settings), lambda *a, **kw: None)
        now = [100.0]
        waits = []
        wakeup_calls = []

        monkeypatch.setattr(v07_worker, 'monotonic', lambda: now[0])

        def fail_candidates(limit=32):
            raise OperationalError('SELECT', {}, Exception('connection lost'))

        def track_wakeup(max_wait=30.0):
            wakeup_calls.append(max_wait)
            return max_wait

        def fake_wait(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                # Still inside backoff window -> next iteration must stay in backoff without querying DB
                now[0] += 0.99
            elif len(waits) == 2:
                # Advance past backoff -> next iteration fails again (delay=2s), capped at NON_PG_IDLE_POLL_SECONDS
                now[0] += 0.5
            else:
                worker.request_stop()

        monkeypatch.setattr(worker.queue, 'candidates', fail_candidates)
        monkeypatch.setattr(worker.queue, 'next_wakeup_delay', track_wakeup)
        monkeypatch.setattr(worker, '_wait', fake_wait)

        worker.run()

        assert wakeup_calls == []
        # 1st failure sets storage_retry_at=101.0 (remaining=1.0s);
        # 2nd tick at 100.99 has remaining=0.01 -> floored to 0.05s;
        # 3rd tick at 101.49 fails again -> full exponential backoff delay=2.0s (not clamped to 1.5s idle poll).
        assert len(waits) == 3
        assert abs(waits[0] - 1.0) < 1e-6
        assert abs(waits[1] - 0.05) < 1e-6
        assert abs(waits[2] - 2.0) < 1e-6
    finally:
        store.close()


def test_coverage_rate_tolerates_mysql_json_ulp_drift_and_rejects_bad_rates():
    import pytest
    from preflight_ai.modules.meeting_minutes._v07_content import MinutesError
    from preflight_ai.modules.meeting_minutes._v07_coverage import _check_coverage, locked_sources
    from preflight_ai.modules.sop_review.v07_review import ReviewError, _locked_segments, _read_baseline, _snapshot

    rules = [
        {
            'id': f'sop-base-{i:02d}',
            'name': f'规则{i:02d}',
            'sopStage': '协作确认',
            'riskLevel': '中',
            'coverageMode': 'any',
            'recognitionPoints': [{'name': f'要点{i:02d}', 'description': f'描述{i:02d}'}],
        }
        for i in range(1, 14)
    ]
    segments = [
        {'phase': 'main', 'segment_id': 'main-0001', 'seq': 1, 'speaker_id': 'S1', 'text': '已完成航前准备核对。'}
    ]
    ev = {'phase': 'main', 'segment_id': 'main-0001', 'seq': 1, 'quote': '已完成航前准备核对。'}

    def build_result(covered_count: int, rate: object, *, scope: str = 'main') -> dict:
        rows = []
        omitted = []
        for idx, rule in enumerate(rules):
            cov = idx < covered_count
            pt = rule['recognitionPoints'][0]
            if cov:
                rows.append({
                    'rule_id': rule['id'], 'rule_name': rule['name'], 'sop_stage': rule['sopStage'],
                    'risk_level': rule['riskLevel'], 'coverage_mode': rule['coverageMode'],
                    'status': 'covered', 'covered_by': 'main', 'explanation': '已覆盖。',
                    'point_results': [{
                        'point_name': pt['name'], 'point_description': pt['description'],
                        'status': 'covered', 'evidence_segment_ids': ['main-0001'],
                    }],
                    'missing_points': [], 'evidence': [dict(ev)],
                })
            else:
                omitted.append(rule['id'])
                rows.append({
                    'rule_id': rule['id'], 'rule_name': rule['name'], 'sop_stage': rule['sopStage'],
                    'risk_level': rule['riskLevel'], 'coverage_mode': rule['coverageMode'],
                    'status': 'uncovered', 'covered_by': None, 'explanation': '未覆盖。',
                    'point_results': [{
                        'point_name': pt['name'], 'point_description': pt['description'],
                        'status': 'uncovered', 'evidence_segment_ids': [],
                    }],
                    'missing_points': [pt['name']], 'evidence': [],
                })
        return {
            'phase_scope': scope, 'through_seq': 1, 'phase_final': True,
            'covered_rule_count': covered_count, 'total_rule_count': len(rules),
            'coverage_rate': rate, 'rules': rows, 'omitted_rule_ids': omitted,
        }

    snap = _snapshot(rules)
    index, _ = _locked_segments(segments)
    sources, _ = locked_sources(segments, supplement_used=False)

    # Exact MySQL 8.0 JSON my_gcvt() 1-ULP round-trip drifts observed on 12/13 and 2/13:
    for covered_count, drifted_rate in ((12, 0.9230769230769232), (2, 0.15384615384615383)):
        assert drifted_rate != covered_count / 13
        res = build_result(covered_count, drifted_rate)
        assert _read_baseline(res, snap, index, scope='main', through_seq=1)
        assert _check_coverage(rules, sources, 1, 'main', {'main'}, res)

    # Real mismatches, non-finite floats, and bools must still be rejected by both validators:
    for bad_rate in (11 / 13, float('nan'), float('inf'), float('-inf'), True):
        res = build_result(12, bad_rate)
        with pytest.raises(ReviewError):
            _read_baseline(res, snap, index, scope='main', through_seq=1)
        with pytest.raises(MinutesError):
            _check_coverage(rules, sources, 1, 'main', {'main'}, res)
