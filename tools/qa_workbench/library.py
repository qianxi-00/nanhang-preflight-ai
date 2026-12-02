"""Local, read-only view of the QA index. Never initialize the supplied database."""
import re
import sqlite3
from ipaddress import ip_address
from pathlib import Path

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

from preflight_ai.platform.qa_index_store import chunks, documents, versions


_BAD_URL = '知识库地址须为本机 SQLite 文件或回环 PostgreSQL，可指定单一检索 schema。'


def read_engine(value):
    try:
        url = make_url(value)
        if not url.database:
            raise ValueError
        if url.drivername in ('sqlite', 'sqlite+pysqlite'):
            if (url.query or url.host or url.port or url.username or url.password or url.database == ':memory:'
                    or url.database.lower().startswith('file:') or url.database.replace('\\', '/').startswith('//')):
                raise ValueError
            path = Path(url.database).resolve()
            if path.as_posix().startswith('//'):
                raise ValueError
            uri = path.as_uri() + '?mode=ro'
            return create_engine('sqlite://', creator=lambda: sqlite3.connect(uri, uri=True), poolclass=NullPool)
        if url.drivername in ('postgresql', 'postgresql+psycopg'):
            addr = ip_address('127.0.0.1' if url.host == 'localhost' else url.host)
            if not addr.is_loopback:
                raise ValueError
            options = '-cdefault_transaction_read_only=on'
            if url.query:
                schema = url.query.get('options')
                if (set(url.query) != {'options'} or not isinstance(schema, str)
                        or not re.fullmatch(r'-csearch_path=[A-Za-z_][A-Za-z0-9_]{0,62}', schema)):
                    raise ValueError
                options += ' ' + schema
            # Pin the numeric address too: libpq also accepts a hostaddr from its environment.
            return create_engine(url.set(drivername='postgresql+psycopg', port=url.port or 5432),
                                 poolclass=NullPool, hide_parameters=True,
                                 connect_args={'hostaddr': str(addr), 'options': options, 'connect_timeout': 3},
                                 isolation_level='REPEATABLE READ')
    except (ArgumentError, ValueError, OSError, RuntimeError):
        pass
    raise ValueError(_BAD_URL) from None


def current_versions(*columns, include_active=False):
    visible = versions.c.version == documents.c.latest_version
    if include_active:
        visible |= documents.c.enabled & (versions.c.version == documents.c.active_version)
    current = documents.join(versions, (versions.c.document_id == documents.c.document_id) & visible)
    return select(*columns).select_from(current).where(~documents.c.deleted)


def chunk_count():
    return select(func.count()).where(chunks.c.document_id == versions.c.document_id,
                                      chunks.c.version == versions.c.version).scalar_subquery()


def list_documents(engine):
    title = func.coalesce(versions.c.display_name, versions.c.body['file_name'].as_string()).label('file_name')
    statement = current_versions(versions.c.document_id, title, versions.c.category, versions.c.version,
                                 versions.c.status, documents.c.enabled, chunk_count().label('chunk_count'))
    with engine.connect() as conn:
        return {'documents': [dict(row, version=f'v{row["version"]}') for row in
                              conn.execute(statement.order_by(versions.c.document_id)).mappings()]}


def chunk_page(engine, document_id, version, page):
    number, page_size = int(version[1:]), 20
    with engine.connect() as conn:
        if engine.dialect.name == 'sqlite':
            # sqlite3's legacy transaction mode doesn't start a snapshot for SELECT.
            conn.exec_driver_sql('BEGIN')
        total = conn.scalar(current_versions(chunk_count(), include_active=True).where(
            versions.c.document_id == document_id, versions.c.version == number))
        if total is None:
            return None
        rows = conn.execute(select(chunks.c.position, chunks.c.quote, chunks.c.locator)
                            .where(chunks.c.document_id == document_id, chunks.c.version == number)
                            .order_by(chunks.c.position).offset((page - 1) * page_size).limit(page_size))
        items = [{'chunk_id': f'{document_id}/{version}/{row.position + 1}', 'quote': row.quote, 'locator': row.locator}
                 for row in rows]
    return {'items': items, 'total': total, 'page': page, 'page_size': page_size}
