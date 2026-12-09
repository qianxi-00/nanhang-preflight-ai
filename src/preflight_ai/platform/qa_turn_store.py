import json
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from threading import Lock, RLock
from time import time
from uuid import uuid4

from sqlalchemy import (
    JSON, Boolean, Column, ForeignKey, Index, Integer, MetaData, String, Table,
    create_engine, event, exists, extract, func, inspect, literal_column, or_, select, true, tuple_, update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger
from preflight_ai.platform.db_compat import (
    EPOCH_FLOAT,
    db_now,
    dialect_flags,
    ensure_index,
    insert_ignore,
    normalize_database_url,
    release_shared_engine,
    schema_lock,
    shared_server_engine,
    supports_skip_locked,
)
from preflight_ai.platform.qa_sync_ledger import TURN_EVENTS_CHANNEL, WORKER_WAKE_CHANNEL, pg_notify
from preflight_ai.platform.wakeup import TOPIC_QA_TURN_EVENT, TOPIC_QA_WORK, notify_wakeup


class LeaseLost(Exception):
    pass


metadata = MetaData()
qa_sync_ledger.prepare(metadata)
faq_snapshots = Table(
    'qa_faq_snapshots', metadata,
    Column('etag', String(128), primary_key=True), Column('items', JSON, nullable=False),
)
faq_head = Table(
    'qa_faq_head', metadata,
    Column('id', Integer, primary_key=True), Column('etag', String(128)),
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
    conn.execute(insert_ignore(conn, faq_head, {'id': _PUSH_HEAD, 'revision': 0}))


def _lock_push_head(conn):
    _ensure_push_head(conn)
    return conn.execute(select(faq_head.c.etag).where(faq_head.c.id == _PUSH_HEAD).with_for_update()).scalar_one()


def _publish_faq(conn, previous_etag):
    items = conn.scalars(select(faq_current.c.content).where(faq_current.c.enabled).order_by(faq_current.c.faq_id)).all()
    data = json.dumps(items, sort_keys=True, separators=(',', ':')).encode('ascii')
    # Unquoted internal keys cannot collide with the provider's strong ETags.
    etag = 'push:' + sha256(data).hexdigest()
    if etag != previous_etag:
        conn.execute(insert_ignore(conn, faq_snapshots, {'etag': etag, 'items': items}))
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
        conn.execute(faq_current.update().where(faq_current.c.faq_id == faq_id).values(content=content))
        enabled = conn.execute(select(faq_current.c.enabled).where(faq_current.c.faq_id == faq_id)).scalar_one()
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
    Column('status', String(24)), Column('created_at', EPOCH_FLOAT, nullable=False),
    Column('deadline', EPOCH_FLOAT, nullable=False), Column('lease', String(32)), Column('lease_until', EPOCH_FLOAT),
    Column('faq_etag', ForeignKey(faq_snapshots.c.etag)), Column('inputs', JSON),
    Column('events', JSON, nullable=False),
)
Index('ix_qa_turns_session_position', turns.c.session_id, turns.c.position)
_SNAPSHOT_CACHE_MAX = 256
_FAQ_CACHE_MAX = 8
_EVENTS_BATCH_CHUNK = 200


def _set_sqlite_busy_timeout(dbapi_conn, _record):
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute('PRAGMA busy_timeout=5000')
    finally:
        cursor.close()


class TurnStore:
    def __init__(self, database_url=None, *, initialize=False, role='default', engine=None):
        self._faq_cache = None
        self._faq_by_etag: OrderedDict[str, object] = OrderedDict()
        self._faq_cache_lock = Lock()
        self._snapshot_cache: OrderedDict[str, object] = OrderedDict()
        self._snapshot_cache_lock = Lock()
        self._has_index_snapshots: bool | None = None
        if engine is not None:
            self.engine = engine
            self._owns_engine = False
            self._shared_engine = False
            self._owned_engine = None
            self.postgres, self.mysql, self.sqlite = dialect_flags(self.engine)
            self.server_db = self.postgres or self.mysql
            self._in_memory_sqlite = (
                self.sqlite and self.engine.url.database in (None, '', ':memory:')
            )
            self._memory_lock = RLock() if self._in_memory_sqlite else nullcontext()
        else:
            if not database_url:
                raise ValueError('database_url or engine is required')
            normalized = normalize_database_url(database_url)
            parsed = make_url(normalized)
            self._in_memory_sqlite = (
                parsed.get_backend_name() == 'sqlite'
                and parsed.database in (None, '', ':memory:')
            )
            if self._in_memory_sqlite:
                self.engine = create_engine(
                    normalized,
                    poolclass=StaticPool,
                    hide_parameters=True,
                    json_serializer=qa_sync_ledger.json_text,
                    connect_args={'check_same_thread': False},
                )
                self._owns_engine = True
                self._shared_engine = False
                self._owned_engine = self.engine
                self._memory_lock = RLock()
            else:
                self.engine = shared_server_engine(
                    normalized,
                    role=role,
                    json_serializer=qa_sync_ledger.json_text,
                )
                self._owns_engine = True
                self._shared_engine = True
                self._owned_engine = self.engine
                self._memory_lock = nullcontext()
            self.postgres, self.mysql, self.sqlite = dialect_flags(self.engine)
            self.server_db = self.postgres or self.mysql
            if self.sqlite and not self._in_memory_sqlite:
                event.listen(self.engine, 'connect', _set_sqlite_busy_timeout)
        if initialize:
            self.initialize()

    def initialize(self):
        if self.sqlite and not self._in_memory_sqlite:
            with self.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_turn_schema', 1176505607):
                metadata.create_all(conn)
                self._ensure_schema_in_tx(conn)
                conn.execute(insert_ignore(conn, faq_head, {'id': 1, 'revision': 0}))
        self._has_index_snapshots = True

    def ensure_schema(self):
        """Idempotently create qa_index_snapshots and hot indexes on existing initialized DBs."""
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_turn_schema', 1176505607):
                index_snapshots.create(conn, checkfirst=True)
                self._ensure_schema_in_tx(conn)
        self._has_index_snapshots = True

    def _ensure_schema_in_tx(self, conn):
        ensure_index(
            conn,
            turns.name,
            'ix_qa_turns_active_queue',
            'deadline, lease_until, created_at',
            where_sql='status IS NULL',
            mysql_columns_sql='status, deadline, lease_until, created_at',
        )
        ensure_index(
            conn,
            turns.name,
            'ix_qa_turns_created_session',
            'created_at, session_id',
        )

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
        conn.execute(insert_ignore(conn, index_snapshots, {'snapshot_id': snapshot_id, 'scope': scope}))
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
        if not getattr(self, '_owns_engine', True):
            return
        self._owns_engine = False
        owned = getattr(self, '_owned_engine', None)
        self._owned_engine = None
        current = self.engine
        is_shared = getattr(self, '_shared_engine', False)
        if owned is not None and owned is not current:
            if is_shared:
                release_shared_engine(owned)
            else:
                owned.dispose()
        if current is not None:
            if is_shared:
                release_shared_engine(current)
            else:
                current.dispose()

    @contextmanager
    def _transaction(self):
        with self._memory_lock, self.engine.begin() as conn:
            if self.sqlite:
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
            with schema_lock(conn, 'preflight_qa_turn_schema', 1176505607):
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

    def _cache_faq(self, etag: str, items, *, set_head: bool = True) -> None:
        if etag is None or items is None:
            return
        with self._faq_cache_lock:
            self._faq_by_etag[etag] = items
            self._faq_by_etag.move_to_end(etag)
            while len(self._faq_by_etag) > _FAQ_CACHE_MAX:
                self._faq_by_etag.popitem(last=False)
            if set_head or self._faq_cache is None:
                self._faq_cache = (etag, items)

    def _get_cached_faq(self, etag: str | None):
        if etag is None:
            return None
        cached = self._faq_cache
        if cached is not None and cached[0] == etag:
            return cached[1]
        with self._faq_cache_lock:
            if etag in self._faq_by_etag:
                self._faq_by_etag.move_to_end(etag)
                return self._faq_by_etag[etag]
        return None

    def current_faq(self):
        """Items of the published snapshot. Content never changes under an ETag, so parsed items are reused."""
        with self._memory_lock, self.engine.connect() as conn:
            etag = conn.scalar(_active_head(faq_head.c.etag))
            cached = self._get_cached_faq(etag)
            if cached is not None:
                return cached
            row = conn.execute(select(faq_snapshots.c.etag, faq_snapshots.c['items']).where(
                faq_snapshots.c.etag == _active_head(faq_head.c.etag).scalar_subquery())).one_or_none()
            if row is None:
                return None
            etag, items = row
        if items is not None:
            self._cache_faq(etag, items, set_head=True)
        return items

    def _now(self, conn):
        if self.server_db:
            return db_now(conn)
        return time()

    @staticmethod
    def _key(session_id, request_id):
        return (turns.c.session_id == session_id) & (turns.c.request_id == request_id)

    def recorded_question(self, session_id, request_id):
        with self._memory_lock, self.engine.connect() as conn:
            return conn.scalar(select(turns.c.question).where(self._key(session_id, request_id)))

    def submit(self, session_id, request_id, question, inputs, timeout_seconds, timeout_frame, *, scope_query=None,
               created_out=None):
        created = False
        timed_out_key = None
        with self._transaction() as conn:
            conn.execute(insert_ignore(conn, sessions, {'id': session_id, 'position': 0}))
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
                timed_out_key = f"{running['session_id']}:{running['request_id']}"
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
                if etag is None:
                    break
                pin_stmt = select(faq_snapshots.c.etag).where(faq_snapshots.c.etag == etag)
                pin_stmt = (
                    pin_stmt.with_for_update(read=True, key_share=True)
                    if self.postgres
                    else pin_stmt.with_for_update(read=True)
                )
                if conn.scalar(pin_stmt) is not None:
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
            created = True
        if timed_out_key is not None:
            notify_wakeup(TOPIC_QA_TURN_EVENT, timed_out_key)
        if created:
            if created_out is not None:
                created_out.append(True)
            notify_wakeup(TOPIC_QA_WORK, 'turn')
        return None

    def claim(self, lease_seconds, timeout_frame):
        timed_out_key = None
        inline_mysql_now = self.mysql and type(self)._now is TurnStore._now and '_now' not in self.__dict__
        with self._transaction() as conn:
            # Walk ix_qa_turns_active_queue in pure index order (status, deadline, lease_until) without filesort.
            # Expired turns (deadline <= now) naturally sort ahead of live turns (deadline > now).
            if inline_mysql_now:
                now_expr = func.unix_timestamp(func.now(6))
                row = conn.execute(select(turns, now_expr.label('_db_now')).where(
                    turns.c.status.is_(None), or_(turns.c.lease_until.is_(None), turns.c.lease_until <= now_expr),
                ).order_by(turns.c.deadline)
                    .limit(1).with_for_update(skip_locked=supports_skip_locked(conn))).mappings().one_or_none()
                if row is None:
                    return None
                now = float(row['_db_now'])
                row_data = {k: v for k, v in row.items() if k != '_db_now'}
            else:
                now = self._now(conn)
                row = conn.execute(select(turns).where(
                    turns.c.status.is_(None), or_(turns.c.lease_until.is_(None), turns.c.lease_until <= now),
                ).order_by(turns.c.deadline)
                    .limit(1).with_for_update(skip_locked=supports_skip_locked(conn))).mappings().one_or_none()
                if row is None:
                    return None
                row_data = dict(row)
            if row_data['deadline'] <= now:
                self._complete(conn, row_data, [timeout_frame(row_data['request_id'])])
                timed_out_key = f"{row_data['session_id']}:{row_data['request_id']}"
                claim = {}
            else:
                claim = dict(row_data, lease=uuid4().hex, remaining=row_data['deadline'] - now,
                             inputs=self._resolve_inputs(conn, row_data['inputs']))
                lease_until = min(now + lease_seconds, row_data['deadline'])
                conn.execute(update(turns).where(self._key(row_data['session_id'], row_data['request_id'])).values(
                    lease=claim['lease'], lease_until=lease_until,
                ))
        if timed_out_key is not None:
            notify_wakeup(TOPIC_QA_TURN_EVENT, timed_out_key)
        return claim

    def inputs(self, claim, history_limit):
        faq_etag = claim.get('faq_etag')
        faqs = None if faq_etag is None else self._get_cached_faq(faq_etag)
        need_faq = faq_etag is not None and faqs is None
        need_history = history_limit > 0 and claim.get('position', 2) > 1
        history = []
        if need_faq or need_history:
            with self._memory_lock, self.engine.connect() as conn:
                if need_faq:
                    faqs = conn.scalar(select(faq_snapshots.c['items']).where(faq_snapshots.c.etag == faq_etag))
                if need_history:
                    history = conn.execute(select(turns.c.question, turns.c.events).where(
                        turns.c.session_id == claim['session_id'], turns.c.position < claim['position'],
                        turns.c.status.in_(('faq_answered', 'supported', 'partially_supported')),
                    ).order_by(turns.c.position.desc()).limit(history_limit)).all()
            if need_faq and faqs is not None:
                self._cache_faq(faq_etag, faqs, set_head=False)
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
        notified = False
        with self._fenced(claim) as (conn, key, row, _):
            frame = ['progress', {'stage': stage}]
            if stage is not None and frame not in row['events']:
                conn.execute(update(turns).where(key).values(events=[*row['events'], frame]))
                pg_notify(conn, TURN_EVENTS_CHANNEL, f"{claim['session_id']}:{claim['request_id']}")
                notified = True
        if notified:
            notify_wakeup(TOPIC_QA_TURN_EVENT, f"{claim['session_id']}:{claim['request_id']}")

    def renew(self, claim, lease_seconds):
        with self._fenced(claim, lease_seconds=lease_seconds) as (conn, key, row, now):
            conn.execute(update(turns).where(key).values(lease_until=min(now + lease_seconds, row['deadline'])))

    def finish(self, claim, frames):
        with self._fenced(claim) as (conn, _, row, _):
            self._complete(conn, row, frames)
        notify_wakeup(TOPIC_QA_TURN_EVENT, f"{claim['session_id']}:{claim['request_id']}")

    def _complete(self, conn, row, frames):
        conn.execute(update(turns).where(self._key(row['session_id'], row['request_id'])).values(
            status=frames[-1][1]['status'], lease=None, lease_until=None, events=[*row['events'], *frames],
        ))
        pg_notify(conn, TURN_EVENTS_CHANNEL, f"{row['session_id']}:{row['request_id']}")

    def _finalize_expired(self, session_id, request_id, timeout_frame):
        key = self._key(session_id, request_id)
        completed = False
        with self._transaction() as conn:
            locked = conn.execute(select(
                turns.c.session_id, turns.c.request_id, turns.c.status, turns.c.events,
            ).where(key).with_for_update()).mappings().one()
            if locked['status'] is None:
                frame = timeout_frame(request_id)
                self._complete(conn, locked, [frame])
                completed = True
                status = frame[1]['status']
                events = [tuple(event) for event in locked['events']] + [frame]
            else:
                status = locked['status']
                events = [tuple(event) for event in locked['events']]
        if completed:
            notify_wakeup(TOPIC_QA_TURN_EVENT, f'{session_id}:{request_id}')
        return status, events

    def events(self, session_id, request_id, timeout_frame):
        key = self._key(session_id, request_id)
        if self.postgres:
            narrow = select(
                turns.c.status, turns.c.deadline, turns.c.events,
                extract('epoch', func.clock_timestamp()).label('now'),
            ).where(key)
        elif self.mysql:
            narrow = select(
                turns.c.status, turns.c.deadline, turns.c.events,
                literal_column('UNIX_TIMESTAMP(NOW(6))').label('now'),
            ).where(key)
        else:
            narrow = select(turns.c.status, turns.c.deadline, turns.c.events).where(key)
        with self._memory_lock, self.engine.connect() as conn:
            row = conn.execute(narrow).mappings().one_or_none()
            if row is None:
                return []
            now = float(row['now']) if self.server_db else self._now(conn)
            expired = row['status'] is None and row['deadline'] <= now
        if expired:
            _, events = self._finalize_expired(session_id, request_id, timeout_frame)
            return events
        return [tuple(event) for event in row['events']]

    def events_batch(self, keys, timeout_frame=None):
        """Fetch narrow (status, events) for multiple (session_id, request_id) pairs in O(1) batched queries."""
        unique_keys = list(dict.fromkeys((str(sid), str(rid)) for sid, rid in keys))
        if not unique_keys:
            return {}
        cols = [
            turns.c.session_id,
            turns.c.request_id,
            turns.c.status,
            turns.c.deadline,
            turns.c.events,
        ]
        if self.postgres:
            cols.append(extract('epoch', func.clock_timestamp()).label('now'))
        elif self.mysql:
            cols.append(literal_column('UNIX_TIMESTAMP(NOW(6))').label('now'))

        result: dict[tuple[str, str], tuple[str | None, list[tuple[str, dict]]]] = {}
        expired_keys: list[tuple[str, str]] = []
        with self._memory_lock, self.engine.connect() as conn:
            local_now = None if self.server_db else self._now(conn)
            for offset in range(0, len(unique_keys), _EVENTS_BATCH_CHUNK):
                chunk = unique_keys[offset:offset + _EVENTS_BATCH_CHUNK]
                stmt = select(*cols).where(tuple_(turns.c.session_id, turns.c.request_id).in_(chunk))
                for row in conn.execute(stmt).mappings().all():
                    pair = (row['session_id'], row['request_id'])
                    now = float(row['now']) if self.server_db else local_now
                    if timeout_frame is not None and row['status'] is None and row['deadline'] <= now:
                        expired_keys.append(pair)
                    else:
                        result[pair] = (row['status'], [tuple(event) for event in row['events']])
        for session_id, request_id in expired_keys:
            result[(session_id, request_id)] = self._finalize_expired(session_id, request_id, timeout_frame)
        return result
