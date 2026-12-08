import json
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from threading import Lock, RLock
from time import time
from uuid import uuid4

from sqlalchemy import (
    JSON, Boolean, Column, Float, ForeignKey, Index, Integer, MetaData, String, Table,
    create_engine, event, exists, extract, func, inspect, or_, select, text, true, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger
from preflight_ai.platform.qa_sync_ledger import TURN_EVENTS_CHANNEL, WORKER_WAKE_CHANNEL, pg_notify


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
index_snapshots = Table(
    'qa_index_snapshots', metadata,
    Column('snapshot_id', String(64), primary_key=True),
    Column('scope', JSON, nullable=False),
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
_SNAPSHOT_CACHE_MAX = 256


def _set_sqlite_busy_timeout(dbapi_conn, _record):
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute('PRAGMA busy_timeout=5000')
    finally:
        cursor.close()


class TurnStore:
    def __init__(self, database_url, *, initialize=False):
        self.engine = create_engine(database_url, pool_pre_ping=True, hide_parameters=True,
                                    json_serializer=qa_sync_ledger.json_text)
        self.postgres = self.engine.dialect.name == 'postgresql'
        self._memory_lock = nullcontext()
        self._faq_cache = None
        self._snapshot_cache: OrderedDict[str, object] = OrderedDict()
        self._snapshot_cache_lock = Lock()
        self._has_index_snapshots: bool | None = None
        self._in_memory_sqlite = (
            self.engine.dialect.name == 'sqlite' and self.engine.url.database in (None, '', ':memory:')
        )
        if self._in_memory_sqlite:
            self.engine.dispose()
            self.engine = create_engine(database_url, poolclass=StaticPool, hide_parameters=True,
                                        json_serializer=qa_sync_ledger.json_text,
                                        connect_args={'check_same_thread': False})
            self._memory_lock = RLock()
        elif not self.postgres and self.engine.dialect.name == 'sqlite':
            event.listen(self.engine, 'connect', _set_sqlite_busy_timeout)
        if initialize:
            self.initialize()

    def initialize(self):
        if not self.postgres and not self._in_memory_sqlite and self.engine.dialect.name == 'sqlite':
            with self.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        with self._transaction() as conn:
            if self.postgres:
                conn.exec_driver_sql('SELECT pg_advisory_xact_lock(1176505607)')
            metadata.create_all(conn)
            conn.exec_driver_sql('INSERT INTO qa_faq_head (id, revision) VALUES (1, 0) ON CONFLICT DO NOTHING')
            self._ensure_schema_in_tx(conn)
        self._has_index_snapshots = True

    def ensure_schema(self):
        """Idempotently create qa_index_snapshots and hot partial indexes on existing initialized DBs."""
        with self._transaction() as conn:
            if self.postgres:
                conn.exec_driver_sql('SELECT pg_advisory_xact_lock(1176505607)')
            index_snapshots.create(conn, checkfirst=True)
            self._ensure_schema_in_tx(conn)
        self._has_index_snapshots = True

    def _ensure_schema_in_tx(self, conn):
        conn.execute(text(
            'CREATE INDEX IF NOT EXISTS ix_qa_turns_active_queue '
            'ON qa_turns (deadline, lease_until, created_at) WHERE status IS NULL'
        ))
        conn.execute(text(
            'CREATE INDEX IF NOT EXISTS ix_qa_turns_created_session '
            'ON qa_turns (created_at, session_id)'
        ))

    def _supports_index_snapshots(self, conn) -> bool:
        if self._has_index_snapshots is None:
            self._has_index_snapshots = inspect(conn).has_table(index_snapshots.name)
        return self._has_index_snapshots

    def _cache_snapshot(self, snapshot_id: str, scope) -> None:
        with self._snapshot_cache_lock:
            self._snapshot_cache[snapshot_id] = scope
            self._snapshot_cache.move_to_end(snapshot_id)
            while len(self._snapshot_cache) > _SNAPSHOT_CACHE_MAX:
                self._snapshot_cache.popitem(last=False)

    def _store_inputs(self, conn, inputs):
        if (not isinstance(inputs, dict) or 'error' in inputs or 'snapshot_id' in inputs
                or not inputs.get('scope') or not self._supports_index_snapshots(conn)):
            return inputs
        scope = inputs['scope']
        snapshot_id = sha256(qa_sync_ledger.json_text(scope).encode('utf-8')).hexdigest()
        insert_fn = pg_insert if self.postgres else sqlite_insert
        conn.execute(insert_fn(index_snapshots).values(snapshot_id=snapshot_id, scope=scope).on_conflict_do_nothing())
        self._cache_snapshot(snapshot_id, scope)
        extra = {k: v for k, v in inputs.items() if k != 'scope'}
        return extra | {'snapshot_id': snapshot_id}

    def _resolve_inputs(self, conn, pinned):
        if not isinstance(pinned, dict) or 'snapshot_id' not in pinned or 'scope' in pinned:
            return pinned
        snapshot_id = pinned['snapshot_id']
        with self._snapshot_cache_lock:
            if snapshot_id in self._snapshot_cache:
                self._snapshot_cache.move_to_end(snapshot_id)
                scope = self._snapshot_cache[snapshot_id]
                return {k: v for k, v in pinned.items() if k != 'snapshot_id'} | {'scope': scope}
        scope = conn.scalar(select(index_snapshots.c.scope).where(index_snapshots.c.snapshot_id == snapshot_id))
        self._cache_snapshot(snapshot_id, scope)
        return {k: v for k, v in pinned.items() if k != 'snapshot_id'} | {'scope': scope}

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

    def sync_batch(self, items, apply_fn):
        """Apply a whole FAQ sync batch and publish once in a single atomic transaction."""
        with self._transaction() as conn:
            receipts = [apply_fn(conn, item) for item in items]
            etag = conn.execute(select(faq_head.c.etag).where(faq_head.c.id == _PUSH_HEAD)
                                .with_for_update()).scalar_one_or_none()
            if etag is not None:
                _publish_faq(conn, etag)
            return receipts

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

    def ensure_fresh_faq_ready(self) -> bool:
        """Bootstrap an initial pushed FAQ snapshot only on a fresh DB with zero snapshots and no non-NULL head ETag.

        Legacy databases undergoing 003 cutover already contain legacy snapshots or a non-NULL head ETag, so
        ``begin_faq_sync()`` isolation semantics remain untouched.
        """
        with self._transaction() as conn:
            if self.postgres:
                conn.exec_driver_sql('SELECT pg_advisory_xact_lock(1176505607)')
            if not inspect(conn).has_table(faq_current.name):
                return False
            has_snapshot = conn.scalar(select(faq_snapshots.c.etag).limit(1)) is not None
            has_head_etag = conn.scalar(
                select(faq_head.c.etag).where(faq_head.c.etag.is_not(None)).limit(1)
            ) is not None
            if has_snapshot or has_head_etag:
                return False
            complete_faq_sync(conn)
            return True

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
            for snapshot_attempt in range(8):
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
            stored_inputs = self._store_inputs(conn, inputs)
            conn.execute(turns.insert().values(
                session_id=session_id, request_id=request_id, question=question, position=position + 1,
                created_at=now, deadline=now + timeout_seconds, faq_etag=etag, inputs=stored_inputs,
                events=[('progress', {'stage': 'faq_match'})],
            ))
            conn.execute(update(sessions).where(session).values(position=position + 1))
            pg_notify(conn, TURN_EVENTS_CHANNEL, f'{session_id}:{request_id}')
            pg_notify(conn, WORKER_WAKE_CHANNEL, 'turn')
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
            claim = dict(row, lease=uuid4().hex, remaining=row['deadline'] - now,
                         inputs=self._resolve_inputs(conn, row['inputs']))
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
                timeout = f'{max(1, int(min(5.0, lease_seconds / 3) * 1000))}ms'
                conn.execute(select(func.set_config('lock_timeout', timeout, True),
                                    func.set_config('statement_timeout', timeout, True)))
            key = self._key(claim['session_id'], claim['request_id'])
            row = conn.execute(select(
                turns.c.session_id, turns.c.request_id, turns.c.status,
                turns.c.deadline, turns.c.lease, turns.c.lease_until, turns.c.events,
            ).where(key).with_for_update()).mappings().one()
            now = self._now(conn)
            if row['status'] is not None or row['lease'] != claim['lease'] or row['lease_until'] <= now:
                raise LeaseLost
            yield conn, key, row, now

    def progress(self, claim, stage=None):
        with self._fenced(claim) as (conn, key, row, _):
            frame = ['progress', {'stage': stage}]
            if stage is not None and frame not in row['events']:
                conn.execute(update(turns).where(key).values(events=[*row['events'], frame]))
                pg_notify(conn, TURN_EVENTS_CHANNEL, f"{claim['session_id']}:{claim['request_id']}")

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
        pg_notify(conn, TURN_EVENTS_CHANNEL, f"{row['session_id']}:{row['request_id']}")

    def events(self, session_id, request_id, timeout_frame):
        key = self._key(session_id, request_id)
        if self.postgres:
            narrow = select(
                turns.c.status, turns.c.deadline, turns.c.events,
                extract('epoch', func.clock_timestamp()).label('now'),
            ).where(key)
        else:
            narrow = select(turns.c.status, turns.c.deadline, turns.c.events).where(key)
        with self._memory_lock, self.engine.connect() as conn:
            row = conn.execute(narrow).mappings().one_or_none()
            if row is None:
                return []
            now = float(row['now']) if self.postgres else self._now(conn)
            expired = row['status'] is None and row['deadline'] <= now
        if expired:
            with self._transaction() as conn:
                locked = conn.execute(select(
                    turns.c.session_id, turns.c.request_id, turns.c.status, turns.c.events,
                ).where(key).with_for_update()).mappings().one()
                if locked['status'] is None:
                    frame = timeout_frame(request_id)
                    self._complete(conn, locked, [frame])
                    return [tuple(event) for event in locked['events']] + [frame]
                return [tuple(event) for event in locked['events']]
        return [tuple(event) for event in row['events']]
