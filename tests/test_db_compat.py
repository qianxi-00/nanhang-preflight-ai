"""Unit tests for multi-dialect DB compatibility primitives in preflight_ai.platform.db_compat."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import logging
import re
from time import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, UniqueConstraint, create_engine, inspect, select, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateTable

from preflight_ai.platform import db_compat
from preflight_ai.platform.db_compat import (
    AUDIT_COLUMN_NAMES,
    EPOCH_FLOAT,
    LONG_TEXT,
    PK_BIGINT,
    audit_columns,
    char_length_expr,
    db_now,
    deleted_column,
    dialect_flags,
    ensure_index,
    insert_ignore,
    is_server_dialect,
    mysql_table_indexes,
    normalize_database_url,
    safe_set_mysql_readonly,
    schema_lock,
    server_engine_kwargs,
    supports_skip_locked,
    surrogate_pk,
)


def _sample_table() -> Table:
    meta = MetaData()
    return Table(
        'compat_items',
        meta,
        Column('id', String(64), primary_key=True),
        Column('status', String(16), nullable=False),
        Column('created_at', EPOCH_FLOAT, nullable=False),
        Column('updated_at', EPOCH_FLOAT),
        Column('body', LONG_TEXT, nullable=False),
        Column('seq', Integer, nullable=False, default=0),
    )


def test_mysql_driver_dependencies_importable():
    import cryptography
    import pymysql

    assert pymysql.__version__
    assert cryptography.__version__


def test_column_type_variants_compile_across_dialects():
    table = _sample_table()

    assert EPOCH_FLOAT.compile(dialect=mysql_dialect.dialect()) == 'DOUBLE'
    assert EPOCH_FLOAT.dialect_impl(mysql_dialect.dialect()).asdecimal is False
    assert EPOCH_FLOAT.compile(dialect=pg_dialect.dialect()) == 'FLOAT'
    assert EPOCH_FLOAT.compile(dialect=sqlite_dialect.dialect()) == 'FLOAT'

    assert LONG_TEXT.compile(dialect=mysql_dialect.dialect()) == 'MEDIUMTEXT'
    assert LONG_TEXT.compile(dialect=pg_dialect.dialect()) == 'TEXT'
    assert LONG_TEXT.compile(dialect=sqlite_dialect.dialect()) == 'TEXT'

    mysql_ddl = str(CreateTable(table).compile(dialect=mysql_dialect.dialect()))
    assert 'created_at DOUBLE NOT NULL' in mysql_ddl
    assert 'updated_at DOUBLE' in mysql_ddl
    assert 'body MEDIUMTEXT NOT NULL' in mysql_ddl
    assert 'FLOAT' not in mysql_ddl


def test_normalize_database_url():
    assert normalize_database_url('') == ''
    assert normalize_database_url('   ') == ''

    assert normalize_database_url('postgres://u:p@h:5432/db') == 'postgresql+psycopg://u:p@h:5432/db'
    assert normalize_database_url('postgresql://u:p@h:5432/db') == 'postgresql+psycopg://u:p@h:5432/db'
    assert normalize_database_url('postgresql+psycopg://u:p@h:5432/db') == 'postgresql+psycopg://u:p@h:5432/db'

    assert normalize_database_url('mysql://u:p@h:3306/db') == 'mysql+pymysql://u:p@h:3306/db?charset=utf8mb4'
    assert normalize_database_url('mysql+pymysql://u:p@h:3306/db') == 'mysql+pymysql://u:p@h:3306/db?charset=utf8mb4'
    assert (
        normalize_database_url('mysql+pymysql://u:p@h:3306/db?charset=utf8')
        == 'mysql+pymysql://u:p@h:3306/db?charset=utf8'
    )
    assert (
        normalize_database_url('mysql+pymysql://u:p@h:3306/db?charset=utf8mb4')
        == 'mysql+pymysql://u:p@h:3306/db?charset=utf8mb4'
    )

    with_extra = normalize_database_url('mysql://u:p@h:3306/db?read_timeout=15')
    parsed_extra = make_url(with_extra)
    assert parsed_extra.drivername == 'mysql+pymysql'
    assert parsed_extra.query['charset'] == 'utf8mb4'
    assert parsed_extra.query['read_timeout'] == '15'

    # OceanBase tenant username format: user@tenant#cluster encoded as user%40tenant%23cluster
    ob_raw = 'mysql://user%40tenant%23cluster:p%40ss%23word@10.0.0.8:2881/preflight'
    ob_norm = normalize_database_url(ob_raw)
    assert ob_norm == 'mysql+pymysql://user%40tenant%23cluster:p%40ss%23word@10.0.0.8:2881/preflight?charset=utf8mb4'
    ob_url = make_url(ob_norm)
    assert ob_url.username == 'user@tenant#cluster'
    assert ob_url.password == 'p@ss#word'
    assert ob_url.query['charset'] == 'utf8mb4'

    # Preserves URL object passwords instead of masking with ***
    assert normalize_database_url(make_url(ob_raw)) == ob_norm

    # Other URLs remain untouched
    assert normalize_database_url('sqlite:///tmp/preflight.db') == 'sqlite:///tmp/preflight.db'
    assert normalize_database_url('sqlite:///:memory:') == 'sqlite:///:memory:'
    assert normalize_database_url('mysql+mysqldb://u:p@h/db') == 'mysql+mysqldb://u:p@h/db'


def test_dialect_flags_and_is_server_dialect():
    sqlite_eng = create_engine('sqlite:///:memory:')
    mysql_eng = create_engine('mysql+pymysql://u:p@127.0.0.1:3306/db?charset=utf8mb4')
    pg_url = make_url('postgresql+psycopg://u:p@127.0.0.1:5432/db')
    try:
        assert dialect_flags(sqlite_eng) == (False, False, True)
        assert dialect_flags(pg_url) == (True, False, False)
        assert dialect_flags(pg_dialect.dialect()) == (True, False, False)
        assert dialect_flags(mysql_eng) == (False, True, False)

        assert is_server_dialect(sqlite_eng) is False
        assert is_server_dialect(pg_url) is True
        assert is_server_dialect(mysql_eng) is True

        with sqlite_eng.connect() as conn:
            assert dialect_flags(conn) == (False, False, True)
            assert is_server_dialect(conn) is False

        assert dialect_flags(mysql_dialect.dialect()) == (False, True, False)
        assert dialect_flags('postgresql') == (True, False, False)
        assert is_server_dialect('mysql') is True
    finally:
        sqlite_eng.dispose()
        mysql_eng.dispose()


def test_server_engine_kwargs():
    serializer = lambda v: str(v)  # noqa: E731

    sq = server_engine_kwargs('sqlite:///:memory:', json_serializer=serializer)
    assert sq == {'pool_pre_ping': True, 'hide_parameters': True, 'json_serializer': serializer}

    pg = server_engine_kwargs('postgres://u:p@h/db', pool_size=5, max_overflow=7)
    assert pg == {
        'pool_pre_ping': True,
        'hide_parameters': True,
        'pool_size': 5,
        'max_overflow': 7,
        'pool_timeout': 15,
    }

    my_url = 'mysql://user%40tenant%23cluster:pass@127.0.0.1:2881/preflight'
    my = server_engine_kwargs(my_url, pool_size=8, max_overflow=12, connect_timeout=6, json_serializer=serializer)
    assert my == {
        'pool_pre_ping': True,
        'hide_parameters': True,
        'json_serializer': serializer,
        'pool_size': 8,
        'max_overflow': 12,
        'pool_timeout': 15,
        'pool_recycle': 1800,
        'isolation_level': 'READ COMMITTED',
        'connect_args': {
            'connect_timeout': 6,
            'read_timeout': 30,
            'write_timeout': 30,
            'charset': 'utf8mb4',
            'init_command': "SET time_zone = '+08:00'",
        },
    }
    assert my['isolation_level'] == 'READ COMMITTED'

    # Verify create_engine accepts normalized OceanBase URL + server_engine_kwargs cleanly
    eng = create_engine(normalize_database_url(my_url), **my)
    try:
        assert eng.dialect.name == 'mysql'
        assert eng.url.username == 'user@tenant#cluster'
    finally:
        eng.dispose()


def test_insert_ignore_compilation_and_sqlite_execution():
    table = _sample_table()
    row = {'id': 'k1', 'status': 'ok', 'created_at': 1700000000.5, 'body': 'hello', 'seq': 1}

    pg_stmt = insert_ignore(pg_dialect.dialect(), table, row)
    pg_sql = str(pg_stmt.compile(dialect=pg_dialect.dialect()))
    assert 'INSERT INTO compat_items' in pg_sql
    assert 'ON CONFLICT DO NOTHING' in pg_sql

    pg_idx_stmt = insert_ignore('postgresql', table, row, index_elements=['id'])
    pg_idx_sql = str(pg_idx_stmt.compile(dialect=pg_dialect.dialect()))
    assert 'ON CONFLICT (id) DO NOTHING' in pg_idx_sql

    sq_stmt = insert_ignore('sqlite', table, row, index_elements=['id'])
    sq_sql = str(sq_stmt.compile(dialect=sqlite_dialect.dialect()))
    assert 'ON CONFLICT (id) DO NOTHING' in sq_sql

    my_stmt = insert_ignore('mysql', table, row, index_elements=['id'])
    my_sql = str(my_stmt.compile(dialect=mysql_dialect.dialect()))
    assert my_sql.startswith('INSERT IGNORE INTO compat_items')
    assert 'ON CONFLICT' not in my_sql

    with pytest.raises(ValueError, match='unsupported dialect'):
        insert_ignore('oracle', table, row)

    # Real SQLite roundtrip execution
    eng = create_engine('sqlite:///:memory:')
    try:
        table.metadata.create_all(eng)
        with eng.begin() as conn:
            conn.execute(insert_ignore(conn, table, row))
            conn.execute(insert_ignore(conn, table, {**row, 'status': 'duplicate'}))
            stored = conn.execute(select(table.c.status).where(table.c.id == 'k1')).scalar_one()
            assert stored == 'ok'
    finally:
        eng.dispose()


def test_db_now_across_dialects():
    pg_conn = SimpleNamespace(
        dialect=pg_dialect.dialect(),
        scalar=MagicMock(return_value=Decimal('1765197045.250000')),
    )
    pg_ts = db_now(pg_conn)
    assert isinstance(pg_ts, float)
    assert pg_ts == pytest.approx(1765197045.25)
    pg_sql = str(pg_conn.scalar.call_args[0][0].compile(dialect=pg_dialect.dialect()))
    assert 'clock_timestamp()' in pg_sql.lower()

    my_conn = SimpleNamespace(
        dialect=mysql_dialect.dialect(),
        scalar=MagicMock(return_value=Decimal('1765197045.123456')),
    )
    my_ts = db_now(my_conn)
    assert isinstance(my_ts, float)
    assert my_ts == pytest.approx(1765197045.123456)
    assert 'UNIX_TIMESTAMP(NOW(6))' in str(my_conn.scalar.call_args[0][0])

    eng = create_engine('sqlite:///:memory:')
    try:
        with eng.connect() as conn:
            before = time()
            now_val = db_now(conn)
            after = time()
            assert before - 1.0 <= now_val <= after + 1.0
    finally:
        eng.dispose()


def test_char_length_expr():
    table = _sample_table()
    my_sql = str(select(char_length_expr('mysql', table.c.body)).compile(dialect=mysql_dialect.dialect()))
    pg_sql = str(select(char_length_expr('postgresql', table.c.body)).compile(dialect=pg_dialect.dialect()))
    sq_sql = str(select(char_length_expr('sqlite', table.c.body)).compile(dialect=sqlite_dialect.dialect()))

    assert 'char_length(' in my_sql.lower()
    assert 'length(' in pg_sql.lower() and 'char_length' not in pg_sql.lower()
    assert 'length(' in sq_sql.lower() and 'char_length' not in sq_sql.lower()

    eng = create_engine('sqlite:///:memory:')
    try:
        table.metadata.create_all(eng)
        with eng.begin() as conn:
            conn.execute(table.insert().values(id='c1', status='ok', created_at=1.0, body='南航航前', seq=0))
            length = conn.scalar(select(char_length_expr(conn, table.c.body)).where(table.c.id == 'c1'))
            assert length == 4
    finally:
        eng.dispose()


def test_ensure_index_validation_and_sqlite_pg_behavior():
    eng = create_engine('sqlite:///:memory:')
    table = _sample_table()
    try:
        table.metadata.create_all(eng)
        with eng.begin() as conn:
            with pytest.raises(ValueError, match='invalid table name'):
                ensure_index(conn, 'compat_items; DROP TABLE x', 'ix_ok', 'status')
            with pytest.raises(ValueError, match='invalid index name'):
                ensure_index(conn, 'compat_items', 'ix-bad', 'status')

            ensure_index(
                conn,
                'compat_items',
                'ix_compat_active',
                'seq, created_at',
                where_sql="status = 'active'",
                mysql_columns_sql='status, seq, created_at',
            )
            # Idempotent repeat call
            ensure_index(
                conn,
                'compat_items',
                'ix_compat_active',
                'seq, created_at',
                where_sql="status = 'active'",
                mysql_columns_sql='status, seq, created_at',
            )
            idx_names = {idx['name'] for idx in inspect(conn).get_indexes('compat_items')}
            assert 'ix_compat_active' in idx_names
    finally:
        eng.dispose()

    pg_conn = SimpleNamespace(dialect=pg_dialect.dialect(), execute=MagicMock())
    ensure_index(
        pg_conn,
        'sop_v07_tasks',
        'ix_sop_v07_task_active_head',
        'meeting_id, position',
        where_sql="status IN ('queued', 'running')",
        mysql_columns_sql='meeting_id, status, position',
    )
    pg_sql = str(pg_conn.execute.call_args[0][0])
    assert pg_sql == (
        'CREATE INDEX IF NOT EXISTS ix_sop_v07_task_active_head '
        "ON sop_v07_tasks (meeting_id, position) WHERE status IN ('queued', 'running')"
    )


def test_ensure_index_mysql_idempotency_and_1061_race():
    # Case 1: Index already exists -> skip CREATE INDEX
    conn_existing = SimpleNamespace(dialect=mysql_dialect.dialect(), execute=MagicMock())
    insp_existing = MagicMock()
    insp_existing.get_indexes.return_value = [{'name': 'IX_SOP_V07_TASK_ACTIVE_HEAD'}]
    with patch('preflight_ai.platform.db_compat.inspect', return_value=insp_existing):
        ensure_index(
            conn_existing,
            'sop_v07_tasks',
            'ix_sop_v07_task_active_head',
            'meeting_id, position',
            where_sql="status IN ('queued', 'running')",
            mysql_columns_sql='meeting_id, status, position',
        )
    conn_existing.execute.assert_not_called()

    # Case 2: Index absent -> emit standard CREATE INDEX with mysql_columns_sql (no IF NOT EXISTS, no WHERE)
    conn_create = SimpleNamespace(dialect=mysql_dialect.dialect(), execute=MagicMock())
    insp_empty = MagicMock()
    insp_empty.get_indexes.return_value = []
    with patch('preflight_ai.platform.db_compat.inspect', return_value=insp_empty):
        ensure_index(
            conn_create,
            'sop_v07_tasks',
            'ix_sop_v07_task_active_head',
            'meeting_id, position',
            where_sql="status IN ('queued', 'running')",
            mysql_columns_sql='meeting_id, status, position',
        )
    created_sql = str(conn_create.execute.call_args[0][0])
    assert created_sql == 'CREATE INDEX ix_sop_v07_task_active_head ON sop_v07_tasks (meeting_id, status, position)'
    assert 'IF NOT EXISTS' not in created_sql
    assert 'WHERE' not in created_sql

    # Case 3: Concurrent creation race raises MySQL 1061 -> silently ignored
    dup_exc = OperationalError(
        'CREATE INDEX ...',
        {},
        Exception(1061, "Duplicate key name 'ix_sop_v07_task_active_head'"),
    )
    conn_race = SimpleNamespace(dialect=mysql_dialect.dialect(), execute=MagicMock(side_effect=dup_exc))
    with patch('preflight_ai.platform.db_compat.inspect', return_value=insp_empty):
        ensure_index(conn_race, 'sop_v07_tasks', 'ix_sop_v07_task_active_head', 'meeting_id, status, position')

    # Case 4: Non-1061 MySQL error must propagate
    other_exc = OperationalError('CREATE INDEX ...', {}, Exception(1072, "Key column 'bad' doesn't exist"))
    conn_err = SimpleNamespace(dialect=mysql_dialect.dialect(), execute=MagicMock(side_effect=other_exc))
    with patch('preflight_ai.platform.db_compat.inspect', return_value=insp_empty):
        with pytest.raises(OperationalError):
            ensure_index(conn_err, 'sop_v07_tasks', 'ix_bad', 'bad')


def test_schema_lock_all_dialects(caplog):
    # PostgreSQL advisory transaction lock
    pg_conn = SimpleNamespace(dialect=pg_dialect.dialect(), exec_driver_sql=MagicMock())
    with schema_lock(pg_conn, 'preflight_test', 1176505607):
        pass
    pg_conn.exec_driver_sql.assert_called_once_with('SELECT pg_advisory_xact_lock(1176505607)')

    # MySQL happy path: acquires and releases even when body raises
    my_conn = SimpleNamespace(dialect=mysql_dialect.dialect(), scalar=MagicMock(side_effect=[1, 1]))
    with pytest.raises(RuntimeError, match='body boom'):
        with schema_lock(my_conn, 'preflight_qa_turn_schema', 1176505607, timeout_seconds=15):
            raise RuntimeError('body boom')
    assert my_conn.scalar.call_count == 2
    assert 'GET_LOCK' in str(my_conn.scalar.call_args_list[0][0][0])
    assert my_conn.scalar.call_args_list[0][0][1] == {'name': 'preflight_qa_turn_schema', 'timeout': 15}
    assert 'RELEASE_LOCK' in str(my_conn.scalar.call_args_list[1][0][0])
    assert my_conn.scalar.call_args_list[1][0][1] == {'name': 'preflight_qa_turn_schema'}

    # MySQL GET_LOCK returns 0 (timed out waiting for another holder): raises TimeoutError, skips body and RELEASE_LOCK
    my_timeout = SimpleNamespace(dialect=mysql_dialect.dialect(), scalar=MagicMock(return_value=0))
    ran = False
    with pytest.raises(TimeoutError, match=r"failed to acquire MySQL schema lock 'preflight_timeout' within 12s"):
        with schema_lock(my_timeout, 'preflight_timeout', 1, timeout_seconds=12):
            ran = True
    assert ran is False
    assert my_timeout.scalar.call_count == 1

    # MySQL / OceanBase GET_LOCK raises SQLAlchemyError: logs warning, degrades without failing, skips RELEASE_LOCK
    my_denied = SimpleNamespace(
        dialect=mysql_dialect.dialect(),
        scalar=MagicMock(
            side_effect=OperationalError(
                'SELECT GET_LOCK(:name, :timeout)',
                {},
                Exception(1305, 'FUNCTION GET_LOCK does not exist'),
            )
        ),
    )
    ran = False
    with caplog.at_level(logging.WARNING, logger='preflight.db_compat'):
        with schema_lock(my_denied, 'preflight_ob', 1):
            ran = True
    assert ran is True
    assert my_denied.scalar.call_count == 1
    assert 'GET_LOCK' in caplog.text

    # MySQL GET_LOCK returns None (unexpected NULL): logs warning, proceeds idempotently, skips RELEASE_LOCK
    my_null = SimpleNamespace(dialect=mysql_dialect.dialect(), scalar=MagicMock(return_value=None))
    ran = False
    with caplog.at_level(logging.WARNING, logger='preflight.db_compat'):
        with schema_lock(my_null, 'preflight_null', 1):
            ran = True
    assert ran is True
    assert my_null.scalar.call_count == 1

    # SQLite: no-op
    eng = create_engine('sqlite:///:memory:')
    try:
        with eng.connect() as conn:
            executed = False
            with schema_lock(conn, 'preflight_sq', 1):
                executed = True
            assert executed is True
    finally:
        eng.dispose()


def test_safe_set_mysql_readonly(caplog):
    cursor = MagicMock()
    dbapi_conn = SimpleNamespace(cursor=MagicMock(return_value=cursor))
    safe_set_mysql_readonly(dbapi_conn, object())
    cursor.execute.assert_called_once_with('SET SESSION TRANSACTION READ ONLY')
    cursor.close.assert_called_once()

    # OceanBase restricted tenant raises on SET SESSION -> logs warning, closes cursor, does not raise
    err_cursor = MagicMock()
    err_cursor.execute.side_effect = RuntimeError('Access denied for SET SESSION')
    err_conn = SimpleNamespace(cursor=MagicMock(return_value=err_cursor))
    with caplog.at_level(logging.WARNING, logger='preflight.db_compat'):
        safe_set_mysql_readonly(err_conn)
    err_cursor.close.assert_called_once()
    assert 'SET SESSION' in caplog.text or 'read-only' in caplog.text


def test_supports_skip_locked_and_oceanbase_index_reflection():
    pg_conn = SimpleNamespace(dialect=SimpleNamespace(name='postgresql', server_version_info=(16, 4)))
    mysql8_conn = SimpleNamespace(dialect=SimpleNamespace(name='mysql', server_version_info=(8, 0, 39)))
    ob42_conn = SimpleNamespace(dialect=SimpleNamespace(name='mysql', server_version_info=(5, 7, 25, 2, 1, 11)))
    mysql_mock = SimpleNamespace(dialect=SimpleNamespace(name='mysql', server_version_info=None))
    sqlite_conn = SimpleNamespace(dialect=SimpleNamespace(name='sqlite', server_version_info=(3, 45, 0)))

    assert supports_skip_locked(pg_conn) is True
    assert supports_skip_locked(mysql8_conn) is True
    assert supports_skip_locked(ob42_conn) is False
    assert supports_skip_locked(mysql_mock) is True
    assert supports_skip_locked(sqlite_conn) is False

    # Live OceanBase connection queries information_schema.STATISTICS cleanly (bypassing BLOCK_SIZE SAWarning)
    fake_rows = [
        ('PRIMARY', 'id'),
        ('ix_sop_v07_task_active_head', 'status'),
        ('ix_sop_v07_task_active_head', 'meeting_id'),
        ('ix_sop_v07_task_active_head', 'position'),
    ]
    fake_result = SimpleNamespace(fetchall=lambda: fake_rows)
    ob_exec = MagicMock(return_value=fake_result)
    live_ob_conn = SimpleNamespace(
        dialect=SimpleNamespace(name='mysql', server_version_info=(5, 7, 25, 2, 1, 11)),
        execute=ob_exec,
    )
    idx_map = mysql_table_indexes(live_ob_conn, 'sop_v07_tasks')
    assert idx_map == {'ix_sop_v07_task_active_head': ('status', 'meeting_id', 'position')}
    ensure_index(live_ob_conn, 'sop_v07_tasks', 'ix_sop_v07_task_active_head', 'status, meeting_id, position')
    assert ob_exec.call_count == 2  # only information_schema queries; zero CREATE INDEX issued


def test_standardization_helpers_exports_and_multi_dialect_ddl():
    for symbol in ('PK_BIGINT', 'AUDIT_COLUMN_NAMES', 'surrogate_pk', 'deleted_column', 'audit_columns'):
        assert symbol in db_compat.__all__

    assert AUDIT_COLUMN_NAMES == (
        'creator_staff_num',
        'creator_staff_name',
        'create_time',
        'update_staff_num',
        'update_staff_name',
        'update_time',
        'deleted',
    )
    assert PK_BIGINT.compile(dialect=mysql_dialect.dialect()) == 'BIGINT'
    assert PK_BIGINT.compile(dialect=pg_dialect.dialect()) == 'BIGINT'
    assert PK_BIGINT.compile(dialect=sqlite_dialect.dialect()) == 'INTEGER'

    meta = MetaData()
    tbl = Table(
        'icc_ai_demo_item',
        meta,
        surrogate_pk('demo_item_id', '演示记录主键ID'),
        Column('item_code', String(64), nullable=False, comment='演示业务编码'),
        Column('label', String(64), nullable=False, default='', server_default=text("''"), comment='标签说明'),
        *audit_columns(),
        UniqueConstraint('item_code', name='UK_AI_DEMO_ITEM_CODE'),
        comment='中文表注释',
    )
    # Second table using include_deleted=False + deleted_column() ensures fresh Column instances per call
    tbl_custom_del = Table(
        'icc_ai_demo_doc',
        meta,
        surrogate_pk('demo_doc_id', '演示文档主键ID'),
        Column('doc_code', String(64), nullable=False, comment='文档编码'),
        *audit_columns(include_deleted=False),
        deleted_column('删除标记：0未删除/1已删除（逻辑删除）'),
        UniqueConstraint('doc_code', name='UK_AI_DEMO_DOC_CODE'),
        comment='算法表(含charset)说明',
    )
    assert tuple(c.name for c in tbl.columns)[-7:] == AUDIT_COLUMN_NAMES
    assert tuple(c.name for c in tbl_custom_del.columns)[-7:] == AUDIT_COLUMN_NAMES

    # MySQL / OceanBase DDL (default, MySQL 8.0 with _support_default_function, and OceanBase 4.2.1.11)
    my_default = mysql_dialect.dialect()
    my_80 = mysql_dialect.dialect()
    my_80.server_version_info = (8, 0, 39)
    my_80._support_default_function = True
    my_ob = mysql_dialect.dialect()
    my_ob.server_version_info = (5, 7, 25, 2, 1, 11)

    for dialect in (my_default, my_80, my_ob):
        my_ddl = str(CreateTable(tbl).compile(dialect=dialect))
        assert "demo_item_id BIGINT NOT NULL AUTO_INCREMENT COMMENT '演示记录主键ID'" in my_ddl
        assert "item_code VARCHAR(64) NOT NULL COMMENT '演示业务编码'" in my_ddl
        assert (
            "creator_staff_num VARCHAR(50) NOT NULL DEFAULT 'system' COMMENT '创建人员工号（算法服务默认system）'"
            in my_ddl
        )
        assert "creator_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务' COMMENT '创建人姓名（算法服务默认）'" in my_ddl
        assert "create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间'" in my_ddl
        assert (
            "update_staff_num VARCHAR(50) NOT NULL DEFAULT 'system' COMMENT '更新人员工号（算法服务默认system）'"
            in my_ddl
        )
        assert "update_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务' COMMENT '更新人姓名（算法服务默认）'" in my_ddl
        assert (
            "update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间'"
            in my_ddl
        )
        assert "deleted BOOL NOT NULL DEFAULT false COMMENT '删除标记：0未删除/1已删除'" in my_ddl
        assert 'PRIMARY KEY (demo_item_id)' in my_ddl
        assert 'CONSTRAINT `UK_AI_DEMO_ITEM_CODE` UNIQUE (item_code)' in my_ddl
        assert ") DEFAULT CHARSET=utf8mb4 COMMENT='中文表注释'" in my_ddl
        # Zero TIMESTAMP column types (only CURRENT_TIMESTAMP expression allowed)
        assert not re.search(r'(?<!CURRENT_)TIMESTAMP', my_ddl, re.IGNORECASE), my_ddl

    # Table whose comment contains both ')' and 'charset' still gets DEFAULT CHARSET=utf8mb4
    my_custom_ddl = str(CreateTable(tbl_custom_del).compile(dialect=my_default))
    assert ") DEFAULT CHARSET=utf8mb4 COMMENT='算法表(含charset)说明'" in my_custom_ddl
    assert "deleted BOOL NOT NULL DEFAULT false COMMENT '删除标记：0未删除/1已删除（逻辑删除）'" in my_custom_ddl

    # PostgreSQL DDL: BIGSERIAL, no ON UPDATE CURRENT_TIMESTAMP, BOOLEAN DEFAULT false
    pg_ddl = str(CreateTable(tbl).compile(dialect=pg_dialect.dialect()))
    assert 'demo_item_id BIGSERIAL NOT NULL' in pg_ddl
    assert 'ON UPDATE' not in pg_ddl.upper()
    assert 'update_time TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL' in pg_ddl
    assert 'deleted BOOLEAN DEFAULT false NOT NULL' in pg_ddl
    assert 'CHARSET' not in pg_ddl.upper()

    # SQLite DDL: INTEGER PK, DATETIME DEFAULT CURRENT_TIMESTAMP (no ON UPDATE), BOOLEAN DEFAULT 0
    sq_ddl = str(CreateTable(tbl).compile(dialect=sqlite_dialect.dialect()))
    assert 'demo_item_id INTEGER NOT NULL' in sq_ddl
    assert 'PRIMARY KEY (demo_item_id)' in sq_ddl
    assert 'ON UPDATE' not in sq_ddl.upper()
    assert 'create_time DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL' in sq_ddl
    assert 'update_time DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL' in sq_ddl
    assert 'deleted BOOLEAN DEFAULT 0 NOT NULL' in sq_ddl


def test_surrogate_pk_audit_columns_and_insert_ignore_sqlite_roundtrip():
    meta = MetaData()
    tbl = Table(
        'icc_ai_demo_roundtrip',
        meta,
        surrogate_pk('demo_rt_id', '演示往返主键ID'),
        Column('item_code', String(64), nullable=False, comment='业务编码'),
        Column('label', String(64), nullable=False, default='init', server_default=text("'init'"), comment='状态标签'),
        *audit_columns(),
        UniqueConstraint('item_code', name='UK_AI_DEMO_RT_CODE'),
        comment='往返测试表',
    )

    eng = create_engine('sqlite:///:memory:')
    try:
        meta.create_all(eng)
        with eng.begin() as conn:
            # 1. SQLAlchemy insert triggers Python defaults (naive local datetime + system defaults + autoincrement PK)
            conn.execute(tbl.insert().values(item_code='k1', label='v1'))
            # 2. Raw SQL insert exercises DB-level server_default on all 7 audit columns
            conn.execute(text("INSERT INTO icc_ai_demo_roundtrip (item_code) VALUES ('k2')"))

            row1 = conn.execute(select(tbl).where(tbl.c.item_code == 'k1')).mappings().one()
            row2 = conn.execute(select(tbl).where(tbl.c.item_code == 'k2')).mappings().one()

            assert row1['demo_rt_id'] == 1
            assert row2['demo_rt_id'] == 2
            for row in (row1, row2):
                assert row['creator_staff_num'] == 'system'
                assert row['creator_staff_name'] == '算法服务'
                assert row['update_staff_num'] == 'system'
                assert row['update_staff_name'] == '算法服务'
                assert isinstance(row['create_time'], datetime) and row['create_time'].tzinfo is None
                assert isinstance(row['update_time'], datetime) and row['update_time'].tzinfo is None
                assert row['deleted'] is False

            # 3. UPDATE triggers Python onupdate=_local_now on update_time while keeping create_time unchanged
            past = datetime(2020, 1, 1, 0, 0, 0)
            conn.execute(
                tbl.update().where(tbl.c.item_code == 'k1').values(create_time=past, update_time=past)
            )
            conn.execute(tbl.update().where(tbl.c.item_code == 'k1').values(label='v1-updated'))
            updated = conn.execute(select(tbl).where(tbl.c.item_code == 'k1')).mappings().one()
            assert updated['label'] == 'v1-updated'
            assert updated['create_time'] == past
            assert updated['update_time'] > past + timedelta(days=365)
            assert updated['update_time'].tzinfo is None

            # 4. insert_ignore with surrogate_pk + named UniqueConstraint ignores duplicates & inserts new rows
            conn.execute(
                insert_ignore(conn, tbl, {'item_code': 'k1', 'label': 'dup-ignored'}, index_elements=['item_code'])
            )
            conn.execute(
                insert_ignore(conn, tbl, {'item_code': 'k2', 'label': 'dup-no-idx'})
            )
            conn.execute(
                insert_ignore(conn, tbl, {'item_code': 'k3', 'label': 'v3'}, index_elements=['item_code'])
            )

            all_rows = {
                r['item_code']: r
                for r in conn.execute(select(tbl).order_by(tbl.c.demo_rt_id)).mappings().all()
            }
            assert set(all_rows) == {'k1', 'k2', 'k3'}
            assert all_rows['k1']['label'] == 'v1-updated'
            assert all_rows['k2']['label'] == 'init'
            assert all_rows['k3']['demo_rt_id'] == 3
            assert all_rows['k3']['label'] == 'v3'
            assert all_rows['k3']['creator_staff_num'] == 'system'
            assert all_rows['k3']['deleted'] is False
    finally:
        eng.dispose()


def test_beijing_now_is_naive_utc_plus_8():
    from preflight_ai.platform.db_compat import BEIJING_TZ, beijing_now

    expected = datetime.now(BEIJING_TZ).replace(tzinfo=None)
    actual = beijing_now()
    assert actual.tzinfo is None
    assert abs((actual - expected).total_seconds()) < 5.0
