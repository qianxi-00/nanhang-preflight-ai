"""Shared multi-dialect (MySQL/OceanBase, PostgreSQL, SQLite) SQLAlchemy compatibility primitives."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import logging
import re
from time import time
from typing import Any

from sqlalchemy import Float, LargeBinary, Text, extract, func, inspect, select, text
from sqlalchemy.dialects.mysql import DOUBLE, MEDIUMBLOB, MEDIUMTEXT, insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError


__all__ = [
    'EPOCH_FLOAT',
    'LONG_TEXT',
    'LONG_BLOB',
    'normalize_database_url',
    'dialect_flags',
    'is_server_dialect',
    'server_engine_kwargs',
    'insert_ignore',
    'db_now',
    'char_length_expr',
    'ensure_index',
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

_IDENT_RE = re.compile(r'^[A-Za-z0-9_]+$')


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
    connect_timeout: int = 10,
    json_serializer: Any = None,
) -> dict[str, Any]:
    """Build dialect-appropriate SQLAlchemy create_engine keyword arguments."""
    kwargs: dict[str, Any] = {'pool_pre_ping': True, 'hide_parameters': True}
    if json_serializer is not None:
        kwargs['json_serializer'] = json_serializer
    normalized = normalize_database_url(url)
    backend = make_url(normalized).get_backend_name() if normalized else ''
    if backend == 'postgresql':
        kwargs.update(pool_size=pool_size, max_overflow=max_overflow)
    elif backend == 'mysql':
        kwargs.update(
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_recycle=1800,
            isolation_level='READ COMMITTED',
            connect_args={'connect_timeout': connect_timeout, 'charset': 'utf8mb4'},
        )
    return kwargs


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
    if not isinstance(table_name, str) or not _IDENT_RE.fullmatch(table_name):
        raise ValueError(f'invalid table name: {table_name!r}')
    if not isinstance(index_name, str) or not _IDENT_RE.fullmatch(index_name):
        raise ValueError(f'invalid index name: {index_name!r}')

    if _dialect_name(conn) == 'mysql':
        cols = (mysql_columns_sql or '').strip() or columns_sql.strip()
        if not cols:
            raise ValueError('columns_sql must not be empty')
        existing = {
            str(idx.get('name') or '').lower()
            for idx in inspect(conn).get_indexes(table_name)
        }
        if index_name.lower() in existing:
            return
        try:
            conn.execute(text(f'CREATE INDEX {index_name} ON {table_name} ({cols})'))
        except Exception as exc:
            if _is_mysql_duplicate_index_error(exc):
                return
            raise
        return

    cols = columns_sql.strip()
    if not cols:
        raise ValueError('columns_sql must not be empty')
    sql = f'CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} ({cols})'
    if where_sql:
        sql += f' WHERE {where_sql.strip()}'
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
            log.warning('MySQL GET_LOCK(%r) unavailable (%s); proceeding without advisory lock', lock_name, exc)
        else:
            if result == 1:
                acquired = True
            elif result == 0:
                raise TimeoutError(
                    f'failed to acquire MySQL schema lock {lock_name!r} within {timeout_seconds}s'
                )
            else:
                log.warning('MySQL GET_LOCK(%r) returned %r; proceeding idempotently', lock_name, result)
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
