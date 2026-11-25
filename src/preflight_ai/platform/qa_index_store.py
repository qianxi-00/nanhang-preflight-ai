from contextlib import contextmanager, nullcontext
from threading import Lock
from time import time
from uuid import uuid4

from sqlalchemy import (
    JSON, Column, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, MetaData,
    String, Table, Text, case, create_engine, extract, func, insert, or_, select, tuple_, update,
)
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.pool import StaticPool


metadata = MetaData()
documents = Table(
    'qa_index_documents', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('latest_version', Integer, nullable=False),
    Column('disabled_through', Integer, nullable=False),
    Column('active_version', Integer),
)
versions = Table(
    'qa_index_versions', metadata,
    Column('document_id', ForeignKey(documents.c.document_id), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('body', JSON, nullable=False),
    Column('status', String(16), nullable=False),
    Column('error', JSON),
    Column('queued_at', Float, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', Float),
    Column('embedding_id', String),
    Column('dimensions', Integer),
)
Index('ix_qa_index_versions_queue', versions.c.status, versions.c.queued_at)
chunks = Table(
    'qa_index_chunks', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('position', Integer, primary_key=True),
    Column('quote', Text, nullable=False),
    Column('locator', JSON, nullable=False),
    Column('terms', Text, nullable=False),
    Column('embedding', JSON),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
outbox = Table(
    'qa_index_outbox', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('payload', JSON, nullable=False),
    Column('ready_at', Float),
    Column('attempts', Integer, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', Float),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
Index('ix_qa_index_outbox_ready', outbox.c.ready_at)


def _key(table, document_id, version):
    return (table.c.document_id == document_id, table.c.version == version)


def _version_key(table, row):
    return _key(table, row['document_id'], row['version'])


class IndexStore:
    def __init__(self, database_url, *, initialize=False):
        url = make_url(database_url)
        options = {'pool_pre_ping': True, 'hide_parameters': True}
        self._connection_lock = nullcontext()
        if url.get_backend_name() == 'sqlite' and url.database in (None, '', ':memory:'):
            # An in-memory database shares a single connection, including its transaction state.
            self._connection_lock = Lock()
            options.update(poolclass=StaticPool, connect_args={'check_same_thread': False})
        self.engine = create_engine(url, **options)
        self.postgres = self.engine.dialect.name == 'postgresql'
        if initialize:
            self.initialize()

    def initialize(self):
        with self._connection_lock:
            metadata.create_all(self.engine)

    def close(self):
        with self._connection_lock:
            self.engine.dispose()

    def _now(self, conn):
        if self.postgres:
            return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
        return time()

    @contextmanager
    def _transaction(self):
        with self._connection_lock, self.engine.begin() as conn:
            if not self.postgres:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    def _document(self, conn, document_id, *, create=False):
        if create:
            statement = (postgres_insert if self.postgres else sqlite_insert)(documents)
            conn.execute(statement.values(document_id=document_id, latest_version=0, disabled_through=0)
                         .on_conflict_do_nothing(index_elements=[documents.c.document_id]))
        return conn.execute(select(documents).where(documents.c.document_id == document_id)
                            .with_for_update()).mappings().one()

    def submit(self, document_id, version, body):
        with self._transaction() as conn:
            head = self._document(conn, document_id, create=True)
            if version <= head['disabled_through'] or version < head['latest_version']:
                return 'conflict', None
            row = conn.execute(select(versions).where(*_key(versions, document_id, version))).mappings().first()
            if row is not None:
                return (row['status'], row['error']) if row['body'] == body else ('conflict', None)
            busy = conn.scalar(select(versions.c.version).where(
                versions.c.document_id == document_id, versions.c.status == 'processing',
            ).limit(1))
            if busy is not None:
                return 'busy', None
            conn.execute(insert(versions).values(document_id=document_id, version=version, body=body,
                                                 status='processing', queued_at=self._now(conn)))
            conn.execute(update(documents).where(documents.c.document_id == document_id)
                         .values(latest_version=version))
            return 'processing', None

    def disable(self, document_id, version):
        with self._transaction() as conn:
            head = self._document(conn, document_id, create=True)
            if version <= head['disabled_through']:
                return
            active = head['active_version']
            conn.execute(update(documents).where(documents.c.document_id == document_id).values(
                disabled_through=version, active_version=active if active is not None and active > version else None,
            ))
            conn.execute(update(versions).where(
                versions.c.document_id == document_id, versions.c.version <= version,
                versions.c.status == 'processing',
            ).values(status='disabled', lease=None, lease_until=None))

    def _claim(self, table, ready, order, lease_seconds):
        with self._transaction() as conn:
            now = self._now(conn)
            row = conn.execute(select(table).where(
                ready(now), or_(table.c.lease_until.is_(None), table.c.lease_until <= now),
            ).order_by(order, table.c.document_id, table.c.version).limit(1)
                .with_for_update(skip_locked=True)).mappings().first()
            if row is None:
                return None
            lease = uuid4().hex
            conn.execute(update(table).where(*_version_key(table, row))
                         .values(lease=lease, lease_until=self._now(conn) + lease_seconds))
            return dict(row, lease=lease)

    def claim(self, lease_seconds):
        return self._claim(versions, lambda _: versions.c.status == 'processing', versions.c.queued_at,
                           lease_seconds)

    def claim_notice(self, lease_seconds):
        return self._claim(outbox, lambda now: outbox.c.ready_at <= now, outbox.c.ready_at, lease_seconds)

    def _leased_row(self, conn, table, claim):
        row = conn.execute(select(table).where(*_version_key(table, claim))
                           .with_for_update()).mappings().one()
        now = self._now(conn)
        if row['lease'] != claim['lease'] or row['lease_until'] <= now:
            return None, now
        return row, now

    def finish(self, claim, *, records=(), error=None, embedding_id=None, dimensions=None):
        document_id, version = claim['document_id'], claim['version']
        with self._transaction() as conn:
            head = self._document(conn, document_id)
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing' or version <= head['disabled_through']:
                return
            status = 'failed' if error else 'completed'
            if not error:
                conn.execute(insert(chunks), [dict(record, document_id=document_id, version=version,
                                                  position=position) for position, record in enumerate(records)])
                conn.execute(update(documents).where(documents.c.document_id == document_id)
                             .values(active_version=version))
            conn.execute(update(versions).where(*_version_key(versions, row)).values(
                status=status, error=error, lease=None, lease_until=None,
                embedding_id=embedding_id, dimensions=dimensions,
            ))
            payload = {'document_id': document_id, 'version': f'v{version}', 'status': status}
            if error:
                payload['error'] = error
            conn.execute(insert(outbox).values(document_id=document_id, version=version, payload=payload,
                                               ready_at=now, attempts=0))

    def finish_notice(self, claim, *, delivered):
        with self._transaction() as conn:
            row, now = self._leased_row(conn, outbox, claim)
            if row is None:
                return
            delay = min(60, 2 ** min(row['attempts'], 6))
            conn.execute(update(outbox).where(*_version_key(outbox, row)).values(
                ready_at=None if delivered else now + delay, attempts=row['attempts'] + 1,
                lease=None, lease_until=None,
            ))

    def snapshot(self):
        with self._connection_lock, self.engine.connect() as conn:
            rows = conn.execute(select(documents.c.document_id, documents.c.active_version)
                                .where(documents.c.active_version.is_not(None))
                                .order_by(documents.c.document_id))
            return [list(row) for row in rows] or None

    @staticmethod
    def _scoped_chunks(scope):
        return select(chunks.c.document_id, chunks.c.version, chunks.c.position, chunks.c.quote,
                      chunks.c.locator, versions.c.body).join(versions).where(
            tuple_(chunks.c.document_id, chunks.c.version).in_(scope), versions.c.status == 'completed',
        )

    def lexical(self, scope, words, limit):
        if not words:
            return []
        matches = [chunks.c.terms.contains(f' {word} ', autoescape=True) for word in words]
        score = sum(case((match, 1), else_=0) for match in matches)
        query = self._scoped_chunks(scope).where(or_(*matches)).order_by(
            score.desc(), chunks.c.document_id, chunks.c.version, chunks.c.position,
        ).limit(limit)
        with self._connection_lock, self.engine.connect() as conn:
            return conn.execute(query).mappings().all()

    def has_vectors(self, scope, embedding_id):
        query = select(versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed', versions.c.embedding_id == embedding_id,
        ).limit(1)
        with self._connection_lock, self.engine.connect() as conn:
            return conn.scalar(query) is not None

    @contextmanager
    def vectors(self, scope, embedding_id, dimensions):
        query = self._scoped_chunks(scope).add_columns(chunks.c.embedding).where(
            versions.c.embedding_id == embedding_id, versions.c.dimensions == dimensions,
        )
        with self._connection_lock, self.engine.connect() as conn:
            yield conn.execution_options(yield_per=64).execute(query).mappings()
