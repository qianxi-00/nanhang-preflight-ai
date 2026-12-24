"""Shared multi-dialect (MySQL/OceanBase, PostgreSQL, SQLite) SQLAlchemy compatibility primitives."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from threading import Lock
from time import time
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    String,
    Text,
    create_engine,
    extract,
    false,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects.mysql import DOUBLE, MEDIUMBLOB, MEDIUMTEXT, insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateColumn, CreateTable, DefaultClause
from sqlalchemy.sql.elements import ClauseElement


__all__ = [
    'EPOCH_FLOAT',
    'LONG_TEXT',
    'LONG_BLOB',
    'PK_BIGINT',
    'AUDIT_COLUMN_NAMES',
    'BEIJING_TZ',
    'beijing_now',
    'surrogate_pk',
    'deleted_column',
    'audit_columns',
    'ROLE_POOL_QUOTAS',
    'compact_json_serializer',
    'db_error_types',
    'normalize_database_url',
    'dialect_flags',
    'is_server_dialect',
    'server_engine_kwargs',
    'shared_server_engine',
    'release_shared_engine',
    'insert_ignore',
    'db_now',
    'char_length_expr',
    'validate_sql_identifier',
    'ensure_index',
    'mysql_table_indexes',
    'supports_skip_locked',
    'schema_lock',
    'safe_set_mysql_readonly',
]

log = logging.getLogger('preflight.db_compat')

# 64-bit DOUBLE on MySQL/OceanBase (asdecimal=False so rows return Python float, matching Float() on PG/SQLite).
EPOCH_FLOAT = Float().with_variant(DOUBLE(asdecimal=False), 'mysql')
# 16 MiB MEDIUMTEXT on MySQL/OceanBase to avoid the 64 KiB TEXT limit on chunks/terms.
LONG_TEXT = Text().with_variant(MEDIUMTEXT(), 'mysql')
# 16 MiB MEDIUMBLOB on MySQL/OceanBase to store compact float32 vectors without 64 KiB BLOB truncation.
LONG_BLOB = LargeBinary().with_variant(MEDIUMBLOB(), 'mysql')
# 64-bit auto-increment surrogate primary key (BIGINT AUTO_INCREMENT on MySQL/OB, BIGSERIAL on PG, INTEGER on SQLite).
PK_BIGINT = BigInteger().with_variant(Integer(), 'sqlite')

AUDIT_COLUMN_NAMES: tuple[str, ...] = (
    'creator_staff_num',
    'creator_staff_name',
    'create_time',
    'update_staff_num',
    'update_staff_name',
    'update_time',
    'deleted',
)

ROLE_POOL_QUOTAS: dict[str, tuple[int, int]] = {
    'default': (6, 6),
    'api': (12, 12),
    'worker': (6, 6),
    'qa_worker': (8, 8),
    'sender': (4, 4),
    'console': (3, 3),
    'health': (2, 2),
}

_IDENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,127}$')
_COLUMN_SPEC_RE = re.compile(
    r'^[A-Za-z_][A-Za-z0-9_]{0,127}(?:\(\d{1,4}\))?(?:\s+(?:ASC|DESC))?$',
    re.IGNORECASE,
)
_WHERE_SQL_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]{0,127}\s+(?:"
    r"IS\s+(?:NOT\s+)?NULL"
    r"|(?:=|!=|<>)\s*(?:'[A-Za-z0-9_.-]*'|\d+)"
    r"|IN\s*\(\s*'[A-Za-z0-9_.-]*'(?:\s*,\s*'[A-Za-z0-9_.-]*')*\s*\)"
    r")$",
    re.IGNORECASE,
)
_SQL_SINGLE_QUOTED_RE = re.compile(r"'(?:''|\\.|[^'])*'")


def validate_sql_identifier(value: str, *, label: str = 'identifier') -> str:
    """Validate a SQL identifier (table, index, or column name) before DDL interpolation."""
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise ValueError(f'invalid {label}: {value!r}')
    return value


def _validate_columns_sql(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('columns_sql must not be empty')
    parts = [part.strip() for part in raw.split(',')]
    if not parts or any(not _COLUMN_SPEC_RE.fullmatch(part) for part in parts):
        raise ValueError(f'invalid columns_sql: {raw!r}')
    return ', '.join(parts)


def _validate_where_sql(raw: str) -> str:
    cleaned = raw.strip() if isinstance(raw, str) else ''
    if not cleaned or not _WHERE_SQL_RE.fullmatch(cleaned):
        raise ValueError(f'invalid where_sql: {raw!r}')
    return cleaned


BEIJING_TZ = timezone(timedelta(hours=8))


def beijing_now() -> datetime:
    """Return naive Asia/Shanghai (UTC+8) wall-clock datetime for MySQL/OceanBase DATETIME columns."""
    return datetime.now(BEIJING_TZ).replace(tzinfo=None)


def _local_now() -> datetime:
    return beijing_now()


class _CurrentTimestampOnUpdate(ClauseElement):
    """Dialect-aware CURRENT_TIMESTAMP server default with MySQL/OceanBase ON UPDATE support."""


@compiles(_CurrentTimestampOnUpdate)
def _compile_current_timestamp_on_update_default(element: Any, compiler: Any, **kw: Any) -> str:
    return 'CURRENT_TIMESTAMP'


@compiles(_CurrentTimestampOnUpdate, 'mysql')
def _compile_current_timestamp_on_update_mysql(element: Any, compiler: Any, **kw: Any) -> str:
    return 'CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'


def surrogate_pk(name: str, comment: str) -> Column[Any]:
    """Build a standard single-column BIGINT auto-increment surrogate primary key."""
    return Column(name, PK_BIGINT, primary_key=True, autoincrement=True, nullable=False, comment=comment)


def deleted_column(comment: str = '删除标记：0未删除/1已删除') -> Column[Any]:
    """Build the standard logical-delete flag column (TINYINT(1)/BOOLEAN NOT NULL DEFAULT 0/false)."""
    return Column('deleted', Boolean, nullable=False, default=False, server_default=false(), comment=comment)


def audit_columns(*, include_deleted: bool = True) -> tuple[Column[Any], ...]:
    """Build the standard audit and logical-delete columns shared by all icc_ai_* tables."""
    cols: list[Column[Any]] = [
        Column(
            'creator_staff_num',
            String(50),
            nullable=False,
            default='system',
            server_default=text("'system'"),
            comment='创建人员工号（算法服务默认system）',
        ),
        Column(
            'creator_staff_name',
            String(50),
            nullable=False,
            default='算法服务',
            server_default=text("'算法服务'"),
            comment='创建人姓名（算法服务默认）',
        ),
        Column(
            'create_time',
            DateTime,
            nullable=False,
            default=_local_now,
            server_default=func.current_timestamp(),
            comment='创建时间',
        ),
        Column(
            'update_staff_num',
            String(50),
            nullable=False,
            default='system',
            server_default=text("'system'"),
            comment='更新人员工号（算法服务默认system）',
        ),
        Column(
            'update_staff_name',
            String(50),
            nullable=False,
            default='算法服务',
            server_default=text("'算法服务'"),
            comment='更新人姓名（算法服务默认）',
        ),
        Column(
            'update_time',
            DateTime,
            nullable=False,
            default=_local_now,
            onupdate=_local_now,
            server_default=DefaultClause(_CurrentTimestampOnUpdate()),
            comment='更新时间',
        ),
    ]
    if include_deleted:
        cols.append(deleted_column())
    return tuple(cols)


@compiles(CreateColumn, 'mysql')
def _compile_mysql_create_column_canonical_comment(element: CreateColumn, compiler: Any, **kw: Any) -> str | None:
    """Place MySQL/OceanBase column COMMENT after AUTO_INCREMENT / DEFAULT for canonical DDL."""
    ddl = compiler.visit_create_column(element, **kw)
    if ddl is None:
        return None
    column = element.element
    if column.comment is None or column.constraints:
        return ddl
    marker = ' COMMENT ' + compiler.sql_compiler.render_literal_value(column.comment, String())
    if marker in ddl and not ddl.endswith(marker):
        ddl = ddl.replace(marker, '', 1) + marker
    return ddl


@compiles(CreateTable, 'mysql')
def _compile_mysql_create_table_utf8mb4(element: CreateTable, compiler: Any, **kw: Any) -> str:
    """Ensure MySQL/OceanBase CREATE TABLE DDL always specifies DEFAULT CHARSET=utf8mb4."""
    ddl = compiler.visit_create_table(element, **kw)
    table = getattr(element, 'element', None)
    mysql_opts = getattr(table, 'dialect_options', {}).get('mysql', {}) if table is not None else {}
    if any(
        mysql_opts.get(opt)
        for opt in ('charset', 'default_charset', 'character_set', 'default_character_set')
    ):
        return ddl
    post_opts = compiler.post_create_table(table) if table is not None else ''
    stripped = ddl.rstrip()
    suffix = ddl[len(stripped):]
    semi = ';' if stripped.endswith(';') else ''
    if semi:
        stripped = stripped[:-1]
    if post_opts and stripped.endswith(post_opts):
        unquoted_opts = _SQL_SINGLE_QUOTED_RE.sub('', post_opts).upper()
        if 'CHARSET' in unquoted_opts or 'CHARACTER SET' in unquoted_opts:
            return ddl
        prefix = stripped[: len(stripped) - len(post_opts)]
        return f'{prefix} DEFAULT CHARSET=utf8mb4 {post_opts}{semi}{suffix}'
    tail_idx = stripped.rfind(')')
    tail_upper = _SQL_SINGLE_QUOTED_RE.sub('', stripped[tail_idx:] if tail_idx != -1 else stripped).upper()
    if 'CHARSET' not in tail_upper and 'CHARACTER SET' not in tail_upper:
        return f'{stripped} DEFAULT CHARSET=utf8mb4{semi}{suffix}'
    return ddl


def compact_json_serializer(value: Any) -> str:
    """Compact UTF-8 JSON serializer shared across server engines (avoids 2x \\uXXXX bloat)."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def db_error_types() -> tuple[type[BaseException], ...]:
    """Return tuple of catchable DB error classes, including optional psycopg.Error when installed."""
    try:
        import psycopg
    except ImportError:
        return (SQLAlchemyError,)
    return (SQLAlchemyError, psycopg.Error)


@dataclass
class _SharedEngineEntry:
    engine: Engine
    refcount: int = 1


_SHARED_LOCK = Lock()
_SHARED_ENGINES: dict[tuple[Any, ...], _SharedEngineEntry] = {}
_ENGINE_TO_KEY: dict[int, tuple[Any, ...]] = {}


def _dialect_name(target: Any) -> str:
    if isinstance(target, str):
        return target.lower()
    if isinstance(target, URL):
        return target.get_backend_name().lower()
    dialect = getattr(target, 'dialect', target)
    return str(getattr(dialect, 'name', '')).lower()


def normalize_database_url(raw: str | URL) -> str:
    """Normalize shorthand DB URLs and ensure utf8mb4 charset on MySQL/OceanBase URLs."""
    if isinstance(raw, URL):
        text_url = raw.render_as_string(hide_password=False).strip()
    else:
        text_url = (raw or '').strip()
    if not text_url:
        return ''
    if text_url.startswith('postgres://'):
        return 'postgresql+psycopg://' + text_url[len('postgres://') :]
    if text_url.startswith('postgresql://'):
        return 'postgresql+psycopg://' + text_url[len('postgresql://') :]
    if text_url.startswith('mysql://'):
        text_url = 'mysql+pymysql://' + text_url[len('mysql://') :]
    if text_url.startswith('mysql+pymysql://'):
        parsed = make_url(text_url)
        if not any(k.lower() == 'charset' for k in parsed.query):
            parsed = parsed.update_query_dict({'charset': 'utf8mb4'})
        return parsed.render_as_string(hide_password=False)
    return text_url


def dialect_flags(target: Any) -> tuple[bool, bool, bool]:
    """Return (is_postgres, is_mysql, is_sqlite) for an Engine, Connection, Dialect, URL, or dialect name."""
    name = _dialect_name(target)
    return (name == 'postgresql', name == 'mysql', name == 'sqlite')


def is_server_dialect(target: Any) -> bool:
    """Return True for client-server dialects (PostgreSQL or MySQL/OceanBase)."""
    return _dialect_name(target) in ('postgresql', 'mysql')


def server_engine_kwargs(
    url: str | URL,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    pool_timeout: int = 15,
    connect_timeout: int = 10,
    read_timeout: int = 30,
    write_timeout: int = 30,
    json_serializer: Any = None,
) -> dict[str, Any]:
    """Build dialect-appropriate SQLAlchemy create_engine keyword arguments."""
    kwargs: dict[str, Any] = {'pool_pre_ping': True, 'hide_parameters': True}
    if json_serializer is not None:
        kwargs['json_serializer'] = json_serializer
    normalized = normalize_database_url(url)
    backend = make_url(normalized).get_backend_name() if normalized else ''
    if backend == 'postgresql':
        kwargs.update(pool_size=pool_size, max_overflow=max_overflow, pool_timeout=pool_timeout)
    elif backend == 'mysql':
        kwargs.update(
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_recycle=1800,
            isolation_level='READ COMMITTED',
            connect_args={
                'connect_timeout': connect_timeout,
                'read_timeout': read_timeout,
                'write_timeout': write_timeout,
                'charset': 'utf8mb4',
                'init_command': "SET time_zone = '+08:00'",
            },
        )
    return kwargs


def shared_server_engine(
    url: str | URL,
    *,
    role: str = 'default',
    **overrides: Any,
) -> Engine:
    """Return a refcounted process-shared Engine for (DSN, role) on server dialects.

    SQLite and non-server dialects always return a dedicated Engine so tests and local files
    remain isolated. Use ``release_shared_engine(engine)`` on close.
    """
    if role not in ROLE_POOL_QUOTAS:
        raise ValueError(f'unknown engine role: {role!r}')
    normalized = normalize_database_url(url)
    default_pool_size, default_max_overflow = ROLE_POOL_QUOTAS[role]
    pool_size = overrides.pop('pool_size', default_pool_size)
    max_overflow = overrides.pop('max_overflow', default_max_overflow)
    pool_timeout = overrides.pop('pool_timeout', 15)
    connect_timeout = overrides.pop('connect_timeout', 10)
    read_timeout = overrides.pop('read_timeout', 30)
    write_timeout = overrides.pop('write_timeout', 30)
    json_serializer = overrides.pop('json_serializer', None)
    effective_serializer = compact_json_serializer if json_serializer is None else json_serializer

    kwargs = server_engine_kwargs(
        normalized,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        write_timeout=write_timeout,
        json_serializer=effective_serializer,
    )
    if role == 'health' and 'pool_pre_ping' not in overrides:
        kwargs['pool_pre_ping'] = False
    if overrides:
        kwargs.update(overrides)

    backend = make_url(normalized).get_backend_name() if normalized else ''
    if backend not in ('postgresql', 'mysql'):
        return create_engine(normalized, **kwargs)

    serializer_key = 'compact' if effective_serializer is compact_json_serializer else id(effective_serializer)
    extra_key = tuple(sorted((k, repr(v)) for k, v in overrides.items()))
    cache_key = (
        normalized,
        role,
        pool_size,
        max_overflow,
        pool_timeout,
        connect_timeout,
        read_timeout,
        write_timeout,
        serializer_key,
        extra_key,
    )
    with _SHARED_LOCK:
        entry = _SHARED_ENGINES.get(cache_key)
        if entry is not None:
            entry.refcount += 1
            return entry.engine
        engine = create_engine(normalized, **kwargs)
        _SHARED_ENGINES[cache_key] = _SharedEngineEntry(engine=engine, refcount=1)
        _ENGINE_TO_KEY[id(engine)] = cache_key
        return engine


def release_shared_engine(engine: Engine | None) -> bool:
    """Decrement refcount for a shared engine and dispose it when the last holder releases it.

    Non-shared engines (e.g. SQLite or directly created engines) are disposed immediately.
    Returns True if the engine was disposed, False if other holders remain.
    """
    if engine is None:
        return False
    to_dispose: Engine | None = None
    with _SHARED_LOCK:
        key = _ENGINE_TO_KEY.get(id(engine))
        if key is None:
            to_dispose = engine
        else:
            entry = _SHARED_ENGINES.get(key)
            if entry is None or entry.engine is not engine:
                _ENGINE_TO_KEY.pop(id(engine), None)
                to_dispose = engine
            else:
                entry.refcount -= 1
                if entry.refcount <= 0:
                    _SHARED_ENGINES.pop(key, None)
                    _ENGINE_TO_KEY.pop(id(engine), None)
                    to_dispose = engine
    if to_dispose is not None:
        to_dispose.dispose()
        return True
    return False


def insert_ignore(
    dialect_or_conn: Any,
    table: Any,
    values: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    index_elements: Sequence[Any] | None = None,
):
    """Build a dialect-specific INSERT that silently ignores duplicate-key conflicts."""
    name = _dialect_name(dialect_or_conn)
    if name == 'postgresql':
        stmt = pg_insert(table).values(values)
        return (
            stmt.on_conflict_do_nothing()
            if index_elements is None
            else stmt.on_conflict_do_nothing(index_elements=index_elements)
        )
    if name == 'sqlite':
        stmt = sqlite_insert(table).values(values)
        return (
            stmt.on_conflict_do_nothing()
            if index_elements is None
            else stmt.on_conflict_do_nothing(index_elements=index_elements)
        )
    if name == 'mysql':
        return mysql_insert(table).prefix_with('IGNORE').values(values)
    raise ValueError(f'unsupported dialect for insert_ignore: {name!r}')


def db_now(conn: Any) -> float:
    """Return current Unix epoch seconds from the DB clock on server dialects or local time on SQLite."""
    name = _dialect_name(conn)
    if name == 'postgresql':
        return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
    if name == 'mysql':
        return float(conn.scalar(text('SELECT UNIX_TIMESTAMP(NOW(6))')))
    return time()


def char_length_expr(dialect_name: Any, column: Any):
    """Return character-count SQL expression (CHAR_LENGTH on MySQL, LENGTH elsewhere)."""
    if _dialect_name(dialect_name) == 'mysql':
        return func.char_length(column)
    return func.length(column)


def _is_mysql_duplicate_index_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', exc)
    args = getattr(orig, 'args', ())
    if args and args[0] == 1061:
        return True
    msg = str(orig).lower()
    return '1061' in msg and 'duplicate key name' in msg


def supports_skip_locked(target: Any) -> bool:
    """Return True when the backend supports `FOR UPDATE SKIP LOCKED`.

    PostgreSQL and MySQL >= 8.0.1 support `SKIP LOCKED`; MySQL 5.7 and OceanBase CE 4.2.1.x
    (reporting server_version_info=(5, 7, 25, ...)) reject `SKIP LOCKED` with error 1064 and
    must fall back to standard `FOR UPDATE`.
    """
    dialect = getattr(target, 'dialect', None)
    name = getattr(dialect, 'name', '')
    if name == 'postgresql':
        return True
    if name == 'mysql':
        ver = getattr(dialect, 'server_version_info', None)
        if ver is None:
            return True
        try:
            return tuple(int(part) for part in ver[:3]) >= (8, 0, 1)
        except (TypeError, ValueError):
            return False
    return False


def mysql_table_indexes(conn: Any, table_name: str) -> dict[str, tuple[str, ...]]:
    """Return `{index_name_lower: (col1_lower, ...)}` for a MySQL/OceanBase table.

    Uses `information_schema.STATISTICS` on live server connections so OceanBase DDL clauses
    (`BLOCK_SIZE ... LOCAL`) never break SQLAlchemy's `SHOW CREATE TABLE` parser or emit SAWarnings;
    falls back to `inspect(conn).get_indexes()` for lightweight test doubles without `server_version_info`.
    """
    dialect = getattr(conn, 'dialect', None)
    if getattr(dialect, 'name', '') != 'mysql':
        return {}
    if getattr(dialect, 'server_version_info', None) is not None:
        try:
            rows = conn.execute(
                text(
                    'SELECT INDEX_NAME, COLUMN_NAME '
                    'FROM information_schema.STATISTICS '
                    'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name '
                    'ORDER BY INDEX_NAME, SEQ_IN_INDEX'
                ),
                {'table_name': table_name},
            ).fetchall()
            grouped: dict[str, list[str]] = {}
            for idx_name, col_name in rows:
                if not idx_name or not col_name:
                    continue
                key = str(idx_name).lower()
                if key == 'primary':
                    continue
                grouped.setdefault(key, []).append(str(col_name).lower())
            return {k: tuple(v) for k, v in grouped.items()}
        except Exception:
            pass
    return {
        str(idx.get('name') or '').lower(): tuple(str(c).lower() for c in (idx.get('column_names') or ()))
        for idx in inspect(conn).get_indexes(table_name)
        if idx.get('name')
    }


def ensure_index(
    conn: Any,
    table_name: str,
    index_name: str,
    columns_sql: str,
    *,
    where_sql: str | None = None,
    mysql_columns_sql: str | None = None,
) -> None:
    """Idempotently create an index across PostgreSQL, SQLite, and MySQL/OceanBase."""
    validate_sql_identifier(table_name, label='table name')
    validate_sql_identifier(index_name, label='index name')
    validated_cols = _validate_columns_sql(columns_sql)
    validated_mysql_cols = _validate_columns_sql(mysql_columns_sql) if (mysql_columns_sql and mysql_columns_sql.strip()) else None
    validated_where = _validate_where_sql(where_sql) if where_sql is not None else None

    if _dialect_name(conn) == 'mysql':
        cols = validated_mysql_cols or validated_cols
        existing = set(mysql_table_indexes(conn, table_name))
        if index_name.lower() in existing:
            return
        try:
            conn.execute(text(f'CREATE INDEX {index_name} ON {table_name} ({cols})'))
        except Exception as exc:
            if _is_mysql_duplicate_index_error(exc):
                return
            raise
        return

    sql = f'CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} ({validated_cols})'
    if validated_where:
        sql += f' WHERE {validated_where}'
    conn.execute(text(sql))


@contextmanager
def schema_lock(
    conn: Any,
    lock_name: str,
    pg_lock_id: int,
    *,
    timeout_seconds: int = 30,
) -> Iterator[None]:
    """Acquire a best-effort advisory schema lock on server dialects; no-op on SQLite."""
    name = _dialect_name(conn)
    if name == 'postgresql':
        conn.exec_driver_sql(f'SELECT pg_advisory_xact_lock({int(pg_lock_id)})')
        yield
        return

    if name == 'mysql':
        acquired = False
        try:
            result = conn.scalar(
                text('SELECT GET_LOCK(:name, :timeout)'),
                {'name': lock_name, 'timeout': int(timeout_seconds)},
            )
        except SQLAlchemyError as exc:
            log.warning(
                'MySQL/OceanBase GET_LOCK(%r) unavailable (%s); degrading to idempotent DDL without advisory lock',
                lock_name,
                exc,
            )
        else:
            if result == 1:
                acquired = True
            elif result == 0:
                raise TimeoutError(
                    f'failed to acquire MySQL schema lock {lock_name!r} within {timeout_seconds}s'
                )
            else:
                log.warning(
                    'MySQL/OceanBase GET_LOCK(%r) returned %r; degrading to idempotent DDL without advisory lock',
                    lock_name,
                    result,
                )
        try:
            yield
        finally:
            if acquired:
                try:
                    conn.scalar(text('SELECT RELEASE_LOCK(:name)'), {'name': lock_name})
                except Exception as exc:
                    log.warning('MySQL RELEASE_LOCK(%r) failed (%s)', lock_name, exc)
        return

    yield


def safe_set_mysql_readonly(dbapi_conn: Any, _record: Any = None) -> None:
    """Set session read-only mode on a MySQL/OceanBase DBAPI connection without breaking restricted tenants."""
    cursor = None
    try:
        cursor = dbapi_conn.cursor()
        cursor.execute('SET SESSION TRANSACTION READ ONLY')
    except Exception as exc:
        log.warning('Failed to set MySQL session read-only (%s); continuing', exc)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
