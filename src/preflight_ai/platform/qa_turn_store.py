import json
from contextlib import contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from threading import RLock
from time import time
from uuid import uuid4

from sqlalchemy import (
    JSON, Boolean, Column, Float, ForeignKey, Index, Integer, MetaData, String, Table,
    create_engine, exists, extract, func, inspect, or_, select, true, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger


class LeaseLost(Exception):
    pass


metadata = MetaData()
qa_sync_ledger.prepare(metadata)
faq_snapshots = Table(
    'qa_faq_snapshots', metadata,
    Column('etag', String, primary_key=True), Column('items', JSON, nullable=False),
)
faq_head = Table(
    'qa_faq_head', metadata,
    Column('id', Integer, primary_key=True), Column('etag', String),
    Column('revision', Integer, nullable=False),
)

faq_current = Table(
    'qa_faq_current', metadata, Column('faq_id', String(128), primary_key=True),
    Column('content', JSON, nullable=False), Column('enabled', Boolean, nullable=False),
)
# Head 1 belongs to the legacy provider. Once present, head 2 is authoritative,
# including its NULL ETag while the pushed inventory is being reconciled.
_PUSH_HEAD = 2


def _active_head(*columns):
    return select(*columns).order_by(faq_head.c.id.desc()).limit(1)


def begin_faq_sync(conn):
    if not inspect(conn).has_table(faq_current.name):
        raise ValueError('QA migration 003 required')
    _ensure_push_head(conn)


def _ensure_push_head(conn):
    insert = pg_insert if conn.dialect.name == 'postgresql' else sqlite_insert
    conn.execute(insert(faq_head).values(id=_PUSH_HEAD, revision=0).on_conflict_do_nothing())


def _lock_push_head(conn):
    _ensure_push_head(conn)
    return conn.execute(select(faq_head.c.etag).where(faq_head.c.id == _PUSH_HEAD).with_for_update()).scalar_one()


def _publish_faq(conn, previous_etag):
    items = conn.scalars(select(faq_current.c.content).where(faq_current.c.enabled).order_by(faq_current.c.faq_id)).all()
    data = json.dumps(items, sort_keys=True, separators=(',', ':')).encode('ascii')
    # Unquoted internal keys cannot collide with the provider's strong ETags.
    etag = 'push:' + sha256(data).hexdigest()
    if etag != previous_etag:
        insert = pg_insert if conn.dialect.name == 'postgresql' else sqlite_insert
        conn.execute(insert(faq_snapshots).values(etag=etag, items=items).on_conflict_do_nothing())
        conn.execute(update(faq_head).where(faq_head.c.id == _PUSH_HEAD).values(etag=etag, revision=faq_head.c.revision + 1))
        _collect_snapshots(conn, etag, previous_etag)


def _collect_snapshots(conn, *keep):
    """Delete pushed snapshots that no head or turn references. Legacy provider snapshots stay for the 003 audit.

    The replaced snapshot stays as well: a turn being submitted right now may have read it as the head.
    """
    unused = faq_snapshots.delete().where(
        faq_snapshots.c.etag.startswith('push:'), faq_snapshots.c.etag.not_in([etag for etag in keep if etag is not None]),
        ~exists().where(faq_head.c.etag == faq_snapshots.c.etag),
        ~exists().where(turns.c.faq_etag == faq_snapshots.c.etag),
    )
    try:
        with conn.begin_nested():
            conn.execute(unused)
    except IntegrityError:
        pass  # A concurrent turn pinned one of them. A later publish collects the rest.


def _apply_faq(conn, item, previous_item, *, publish=True):
    # Different resource IDs can both change the single published snapshot.
    # Lock its head before reading or modifying the enabled inventory.
    etag = _lock_push_head(conn)
    operation = item['operation']
    faq_id = item['faq_id']
    if operation in ('create', 'update'):
        content = {key: value for key, value in item.items() if key != 'operation'}
        if operation == 'create':
            conn.execute(faq_current.insert().values(faq_id=faq_id, content=content, enabled=False))
            return
        enabled = conn.execute(faq_current.update().where(faq_current.c.faq_id == faq_id)
                               .values(content=content).returning(faq_current.c.enabled)).scalar_one()
        if not enabled:
            return
    else:
        enabled = operation == 'enable'
        conn.execute(faq_current.update().where(faq_current.c.faq_id == faq_id).values(enabled=enabled))
    if publish and etag is not None:
        _publish_faq(conn, etag)


def sync_faq_item(conn, item, *, publish=True):
    """Apply a validated push in the caller's transaction, including its receipt.

    With publish=False the caller publishes once after its batch, see TurnStore.publish_faq.
    """
    return qa_sync_ledger.apply_item(conn, item, 'faq', partial(_apply_faq, publish=publish))


def complete_faq_sync(conn):
    """Publish the reconciled inventory, even when it contains zero enabled FAQs."""
    _publish_faq(conn, _lock_push_head(conn))


sessions = Table(
    'qa_sessions', metadata, Column('id', String(36), primary_key=True),
    Column('position', Integer, nullable=False),
)
turns = Table(
    'qa_turns', metadata,
    Column('session_id', ForeignKey(sessions.c.id), primary_key=True),
    Column('request_id', String(128), primary_key=True),
    Column('question', JSON, nullable=False), Column('position', Integer, nullable=False),
    Column('status', String(24)), Column('created_at', Float, nullable=False),
    Column('deadline', Float, nullable=False), Column('lease', String(32)), Column('lease_until', Float),
    Column('faq_etag', ForeignKey(faq_snapshots.c.etag)), Column('inputs', JSON),
    Column('events', JSON, nullable=False),
)
Index('ix_qa_turns_session_position', turns.c.session_id, turns.c.position)
Index('ix_qa_turns_queue', turns.c.status, turns.c.deadline, turns.c.lease_until)


class TurnStore:
    def __init__(self, database_url, *, initialize=False):
        self.engine = create_engine(database_url, pool_pre_ping=True, hide_parameters=True,
                                    json_serializer=qa_sync_ledger.json_text)
        self.postgres = self.engine.dialect.name == 'postgresql'
        self._memory_lock = nullcontext()
        self._faq_cache = None
        if self.engine.dialect.name == 'sqlite' and self.engine.url.database in (None, '', ':memory:'):
            self.engine.dispose()
            self.engine = create_engine(database_url, poolclass=StaticPool, hide_parameters=True,
                                        json_serializer=qa_sync_ledger.json_text,
                                        connect_args={'check_same_thread': False})
            self._memory_lock = RLock()
        if initialize:
            self.initialize()

    def initialize(self):
        with self._transaction() as conn:
            if self.postgres:
                conn.exec_driver_sql('SELECT pg_advisory_xact_lock(1176505607)')
            metadata.create_all(conn)
            conn.exec_driver_sql('INSERT INTO qa_faq_head (id, revision) VALUES (1, 0) ON CONFLICT DO NOTHING')

    def close(self):
        self.engine.dispose()

    @contextmanager
    def _transaction(self):
        with self._memory_lock, self.engine.begin() as conn:
            if not self.postgres:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    def sync_item(self, item, *, publish=True):
        with self._transaction() as conn:
            return sync_faq_item(conn, item, publish=publish)

    def publish_faq(self):
        """Publish the pushed inventory after a deferred batch. Nothing is published before the first confirmation."""
        with self._transaction() as conn:
            etag = conn.execute(select(faq_head.c.etag).where(faq_head.c.id == _PUSH_HEAD)
                                .with_for_update()).scalar_one_or_none()
            if etag is not None:
                _publish_faq(conn, etag)

    def begin_faq_sync(self):
        with self._transaction() as conn:
            begin_faq_sync(conn)

    def complete_faq_sync(self):
        with self._transaction() as conn:
            complete_faq_sync(conn)

    def faq_head(self):
        with self._memory_lock, self.engine.connect() as conn:
            return conn.execute(_active_head(faq_head.c.etag, faq_head.c.revision)).one()

    def replace_faq(self, revision, etag, items):
        with self._transaction() as conn:
            head = conn.execute(_active_head(faq_head).with_for_update()).mappings().one()
            if head['id'] == _PUSH_HEAD or head['revision'] != revision:
                return False
            original = conn.scalar(select(faq_snapshots.c['items']).where(faq_snapshots.c.etag == etag))
            if original is None:
                conn.execute(faq_snapshots.insert().values(etag=etag, items=items))
            elif original != items:
                raise ValueError('FAQ content changed without a new ETag')
            if head['etag'] == etag:
                return False
            conn.execute(update(faq_head).where(faq_head.c.id == 1).values(etag=etag, revision=revision + 1))
        return True

    def current_faq(self):
        """Items of the published snapshot. Content never changes under an ETag, so parsed items are reused."""
        with self._memory_lock, self.engine.connect() as conn:
            etag = conn.scalar(_active_head(faq_head.c.etag))
            cached = self._faq_cache
            if cached is not None and cached[0] == etag:
                return cached[1]
            row = conn.execute(select(faq_snapshots.c.etag, faq_snapshots.c['items']).where(
                faq_snapshots.c.etag == _active_head(faq_head.c.etag).scalar_subquery())).one_or_none()
            if row is None:
                return None
            etag, items = row
        if items is not None:
            self._faq_cache = (etag, items)
        return items

    def _now(self, conn):
        if self.postgres:
            return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
        return time()

    @staticmethod
    def _key(session_id, request_id):
        return (turns.c.session_id == session_id) & (turns.c.request_id == request_id)

    def recorded_question(self, session_id, request_id):
        with self._memory_lock, self.engine.connect() as conn:
            return conn.scalar(select(turns.c.question).where(self._key(session_id, request_id)))

    def submit(self, session_id, request_id, question, inputs, timeout_seconds, timeout_frame, *, scope_query=None):
        with self._transaction() as conn:
            insert = pg_insert if self.postgres else sqlite_insert
            conn.execute(insert(sessions).values(id=session_id, position=0).on_conflict_do_nothing())
            session = sessions.c.id == session_id
            position = conn.scalar(select(sessions.c.position).where(session).with_for_update())
            existing = conn.scalar(select(turns.c.question).where(self._key(session_id, request_id)))
            if existing is not None:
                return None if existing == question else 'REQUEST_ID_CONFLICT'
            running = conn.execute(select(turns).where(
                turns.c.session_id == session_id, turns.c.position == position, turns.c.status.is_(None),
            ).with_for_update()).mappings().one_or_none()
            now = self._now(conn)
            if running:
                if running['deadline'] > now:
                    return 'CONVERSATION_BUSY'
                self._complete(conn, running, [timeout_frame(running['request_id'])])
            for snapshot_attempt in range(3):
                if scope_query is None:
                    etag = conn.scalar(_active_head(faq_head.c.etag))
                else:
                    head = _active_head(faq_head.c.etag).subquery()
                    scope = scope_query().subquery()
                    rows = conn.execute(select(head.c.etag, scope.c.document_id, scope.c.version, scope.c.file_name)
                                        .select_from(head.outerjoin(scope, true())).order_by(scope.c.document_id)).all()
                    etag = rows[0].etag
                    inputs = {'scope': [list(row[1:]) for row in rows if row.document_id is not None] or None}
                if etag is None or conn.scalar(select(faq_snapshots.c.etag).where(
                    faq_snapshots.c.etag == etag).with_for_update(read=True, key_share=True)) is not None:
                    break
            else:
                raise SQLAlchemyError('FAQ snapshot is unavailable while accepting the turn')
            conn.execute(turns.insert().values(
                session_id=session_id, request_id=request_id, question=question, position=position + 1,
                created_at=now, deadline=now + timeout_seconds, faq_etag=etag, inputs=inputs,
                events=[('progress', {'stage': 'faq_match'})],
            ))
            conn.execute(update(sessions).where(session).values(position=position + 1))
        return None

    def claim(self, lease_seconds, timeout_frame):
        with self._transaction() as conn:
            now = self._now(conn)
            row = conn.execute(select(turns).where(
                turns.c.status.is_(None), or_(turns.c.lease.is_(None), turns.c.lease_until <= now),
            ).order_by((turns.c.deadline > now), turns.c.created_at, turns.c.session_id, turns.c.position)
                .limit(1).with_for_update(skip_locked=True)).mappings().one_or_none()
            if row is None:
                return None
            if row['deadline'] <= self._now(conn):
                self._complete(conn, row, [timeout_frame(row['request_id'])])
                return {}
            now = self._now(conn)
            claim = dict(row, lease=uuid4().hex, remaining=row['deadline'] - now)
            lease_until = min(now + lease_seconds, row['deadline'])
            conn.execute(update(turns).where(self._key(row['session_id'], row['request_id'])).values(
                lease=claim['lease'], lease_until=lease_until,
            ))
        return claim

    def inputs(self, claim, history_limit):
        with self._memory_lock, self.engine.connect() as conn:
            faqs = conn.scalar(select(faq_snapshots.c['items']).where(faq_snapshots.c.etag == claim['faq_etag']))
            history = conn.execute(select(turns.c.question, turns.c.events).where(
                turns.c.session_id == claim['session_id'], turns.c.position < claim['position'],
                turns.c.status.in_(('faq_answered', 'supported', 'partially_supported')),
            ).order_by(turns.c.position.desc()).limit(history_limit)).all()
        return faqs, [(question, events[-1][1]['answer']) for question, events in history]

    @contextmanager
    def _fenced(self, claim, *, lease_seconds=None):
        with self._transaction() as conn:
            if self.postgres and lease_seconds is not None:
                timeout = f'{max(1, int(min(1.0, lease_seconds / 3) * 1000))}ms'
                conn.execute(select(func.set_config('lock_timeout', timeout, True),
                                    func.set_config('statement_timeout', timeout, True)))
            key = self._key(claim['session_id'], claim['request_id'])
            row = conn.execute(select(turns).where(key).with_for_update()).mappings().one()
            now = self._now(conn)
            if row['status'] is not None or row['lease'] != claim['lease'] or row['lease_until'] <= now:
                raise LeaseLost
            yield conn, key, row, now

    def progress(self, claim, stage=None):
        with self._fenced(claim) as (conn, key, row, _):
            frame = ['progress', {'stage': stage}]
            if stage is not None and frame not in row['events']:
                conn.execute(update(turns).where(key).values(events=[*row['events'], frame]))

    def renew(self, claim, lease_seconds):
        with self._fenced(claim, lease_seconds=lease_seconds) as (conn, key, row, now):
            conn.execute(update(turns).where(key).values(lease_until=min(now + lease_seconds, row['deadline'])))

    def finish(self, claim, frames):
        with self._fenced(claim) as (conn, _, row, _):
            self._complete(conn, row, frames)

    def _complete(self, conn, row, frames):
        conn.execute(update(turns).where(self._key(row['session_id'], row['request_id'])).values(
            status=frames[-1][1]['status'], lease=None, lease_until=None, events=[*row['events'], *frames],
        ))

    def events(self, session_id, request_id, timeout_frame):
        query = select(turns).where(self._key(session_id, request_id))
        with self._memory_lock, self.engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
            expired = row is not None and row['status'] is None and row['deadline'] <= self._now(conn)
        if expired:
            with self._transaction() as conn:
                row = conn.execute(query.with_for_update()).mappings().one()
                if row['status'] is None:
                    frame = timeout_frame(request_id)
                    self._complete(conn, row, [frame])
                    return [tuple(event) for event in row['events']] + [frame]
        return [tuple(event) for event in row['events']] if row else []
