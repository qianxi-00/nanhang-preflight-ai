from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
import logging
from threading import Lock
from time import time

from sqlalchemy import (
    JSON, Column, Float, ForeignKey, Index, Integer, MetaData, String, Table, UniqueConstraint,
    create_engine, extract, func, insert, select, text, update,
)
from sqlalchemy.exc import SQLAlchemyError


log = logging.getLogger('sop.v07.store')


class LeaseLost(Exception):
    pass


def utc_time(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


metadata = MetaData()
meetings = Table(
    'sop_v07_meetings', metadata,
    Column('id', String, primary_key=True), Column('snapshot_id', String(64), nullable=False),
    Column('rules', JSON, nullable=False), Column('state', JSON, nullable=False),
)
segments = Table(
    'sop_v07_segments', metadata,
    Column('meeting_id', ForeignKey(meetings.c.id), primary_key=True),
    Column('phase', String(16), primary_key=True), Column('seq', Integer, primary_key=True),
    Column('segment_id', String, nullable=False), Column('received_at', Float, nullable=False),
    Column('body', JSON, nullable=False), UniqueConstraint('meeting_id', 'segment_id'),
)
batches = Table(
    'sop_v07_batches', metadata,
    Column('meeting_id', ForeignKey(meetings.c.id), primary_key=True),
    Column('phase', String(16), primary_key=True), Column('batch_id', String, primary_key=True),
    Column('digest', String(64), nullable=False), Column('receipt', JSON, nullable=False),
)
tasks = Table(
    'sop_v07_tasks', metadata,
    Column('id', String(64), primary_key=True), Column('meeting_id', ForeignKey(meetings.c.id), nullable=False),
    Column('position', Integer, nullable=False), Column('kind', String(32), nullable=False),
    Column('phase', String(16), nullable=False), Column('phase_final', Integer, nullable=False),
    Column('target', Integer, nullable=False), Column('status', String(16), nullable=False),
    Column('ready_at', Float, nullable=False), Column('created_at', Float, nullable=False),
    Column('lease', String(64)), Column('lease_until', Float), Column('started_at', Float),
    Column('ended_at', Float), Column('recoveries', Integer, nullable=False, default=0),
    Column('plan', JSON), Column('result', JSON), Column('error_code', String(64)),
    Column('retryable', Integer), Column('calls', Integer, nullable=False, default=0),
    Column('tokens', Integer, nullable=False, default=0), UniqueConstraint('meeting_id', 'position'),
)
Index('ix_sop_v07_task_ready', tasks.c.status, tasks.c.ready_at)
Index('ix_sop_v07_task_lease', tasks.c.status, tasks.c.lease_until)
Index(
    'ix_sop_v07_task_active_head',
    tasks.c.meeting_id,
    tasks.c.position,
    postgresql_where=tasks.c.status.in_(('queued', 'running')),
    sqlite_where=tasks.c.status.in_(('queued', 'running')),
)
artifacts = Table(
    'sop_v07_artifacts', metadata,
    Column('task_id', ForeignKey(tasks.c.id), primary_key=True),
    Column('work_key', String(64), primary_key=True), Column('body', JSON, nullable=False),
)
attempts = Table(
    'sop_v07_attempts', metadata,
    Column('lease', String(64), primary_key=True), Column('task_id', ForeignKey(tasks.c.id), nullable=False, index=True),
    Column('started_at', Float, nullable=False), Column('ended_at', Float), Column('outcome', String(64)),
)


outbox = Table(
    'sop_v08_outbox', metadata,
    Column('id', String(64), primary_key=True),
    Column('meeting_id', ForeignKey(meetings.c.id), nullable=False),
    Column('task_id', ForeignKey(tasks.c.id), nullable=False, unique=True),
    Column('event_seq', Integer, nullable=False), Column('body', JSON, nullable=False),
    Column('status', String(16), nullable=False), Column('ready_at', Float, nullable=False),
    Column('lease', String(64)), Column('attempt_count', Integer, nullable=False, default=0),
    Column('last_error', String(64)), UniqueConstraint('meeting_id', 'event_seq'),
)
Index('ix_sop_v08_outbox_ready', outbox.c.status, outbox.c.ready_at)
Index(
    'ix_sop_v08_outbox_unconfirmed',
    outbox.c.meeting_id,
    outbox.c.event_seq,
    postgresql_where=outbox.c.status != 'confirmed',
    sqlite_where=outbox.c.status != 'confirmed',
)


class Store:
    def __init__(self, url, *, clock=None, artifact_cache_size: int = 2048):
        is_pg = str(url).startswith(('postgresql://', 'postgresql+'))
        engine_kwargs = {'pool_pre_ping': True, 'hide_parameters': True}
        if is_pg:
            engine_kwargs.update(pool_size=10, max_overflow=20)
        self.engine = create_engine(url, **engine_kwargs)
        self.postgres = self.engine.dialect.name == 'postgresql'
        self._health_engine = (
            create_engine(url, pool_size=1, max_overflow=0, pool_pre_ping=True, hide_parameters=True)
            if self.postgres else None
        )
        self.postgres_dsn = (self.engine.url.set(drivername='postgresql').render_as_string(hide_password=False)
                             if self.postgres else None)
        self.clock = clock
        self._artifact_cache: OrderedDict[tuple[str, str], object] = OrderedDict()
        self._artifact_lock = Lock()
        self._artifact_cache_max = max(0, int(artifact_cache_size))

    def _cache_get(self, task_id: str, key: str):
        if self._artifact_cache_max <= 0:
            return None
        cache_key = (task_id, key)
        with self._artifact_lock:
            value = self._artifact_cache.get(cache_key)
            if value is None:
                return None
            self._artifact_cache.move_to_end(cache_key)
            return deepcopy(value)

    def _cache_put(self, task_id: str, key: str, value) -> None:
        if self._artifact_cache_max <= 0 or value is None:
            return
        cache_key = (task_id, key)
        stored = deepcopy(value)
        with self._artifact_lock:
            self._artifact_cache[cache_key] = stored
            self._artifact_cache.move_to_end(cache_key)
            while len(self._artifact_cache) > self._artifact_cache_max:
                self._artifact_cache.popitem(last=False)

    def setup(self):
        metadata.create_all(self.engine)
        # Ensure hot-path partial indexes exist idempotently on pre-existing databases.
        with self.engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_sop_v07_task_active_head "
                "ON sop_v07_tasks (meeting_id, position) "
                "WHERE status IN ('queued', 'running')"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_sop_v08_outbox_unconfirmed "
                "ON sop_v08_outbox (meeting_id, event_seq) "
                "WHERE status != 'confirmed'"
            )

    def notify(self, channel: str, payload: str = '') -> None:
        """Send a lightweight PostgreSQL NOTIFY wakeup; safe no-op on SQLite."""
        if not self.postgres:
            return
        try:
            with self.engine.begin() as conn:
                conn.execute(text('SELECT pg_notify(:channel, :payload)'), {'channel': channel, 'payload': payload})
        except SQLAlchemyError as exc:
            log.warning('pg_notify_failed channel=%s error=%s', channel, type(exc).__name__)

    def now(self, conn):
        if self.clock is not None:
            return self.clock()
        if self.postgres:
            return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
        return time()

    def ready(self):
        with self.engine.connect() as conn:
            conn.execute(select(tasks.c.id).limit(1))

    def health_check(self):
        """Lightweight DB probe isolated from the main business connection pool on PostgreSQL."""
        engine = self._health_engine if self._health_engine is not None else self.engine
        with engine.connect() as conn:
            conn.execute(text('SELECT 1'))

    def close(self):
        if self._health_engine is not None:
            self._health_engine.dispose()
        self.engine.dispose()

    @contextmanager
    def transaction(self):
        with self.engine.begin() as conn:
            if self.engine.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    @staticmethod
    def meeting(conn, meeting_id, *, for_update: bool = True, skip_locked: bool = False):
        stmt = select(meetings).where(meetings.c.id == meeting_id)
        if for_update:
            stmt = stmt.with_for_update(skip_locked=skip_locked)
        return conn.execute(stmt).mappings().one_or_none()

    @staticmethod
    def task(conn, task_id, *, for_update: bool = False):
        stmt = select(tasks).where(tasks.c.id == task_id)
        if for_update:
            stmt = stmt.with_for_update()
        return conn.execute(stmt).mappings().one_or_none()

    @staticmethod
    def save_task(conn, task_id, **values):
        conn.execute(update(tasks).where(tasks.c.id == task_id).values(**values))

    @staticmethod
    def save_state(conn, meeting_id, state):
        conn.execute(update(meetings).where(meetings.c.id == meeting_id).values(state=state))

    def _check_lease(self, row, claim, now, *, allow_deadline: bool = False):
        if not row or row['status'] != 'running' or row['lease'] != claim['lease']:
            raise LeaseLost
        deadline_hit = (
            row['started_at'] is not None
            and row['plan'] is not None
            and now >= row['started_at'] + row['plan']['deadline_seconds']
        )
        if row['lease_until'] <= now and not (allow_deadline and deadline_hit):
            raise LeaseLost

    @contextmanager
    def fenced(self, claim, *, allow_deadline: bool = False):
        """Row-level task lease fence without locking sop_v07_meetings."""
        with self.transaction() as conn:
            row = self.task(conn, claim['id'], for_update=self.postgres)
            now = self.now(conn)
            self._check_lease(row, claim, now, allow_deadline=allow_deadline)
            yield conn, row, now

    @contextmanager
    def fenced_meeting(self, claim, *, allow_deadline: bool = False):
        """Meeting + task fence in strict lock order (meetings -> tasks) for state settlement."""
        with self.transaction() as conn:
            meeting = self.meeting(conn, claim['meeting_id'], for_update=self.postgres)
            row = self.task(conn, claim['id'], for_update=self.postgres)
            now = self.now(conn)
            self._check_lease(row, claim, now, allow_deadline=allow_deadline)
            yield conn, meeting, row, now

    def assert_lease(self, claim) -> None:
        """Short non-blocking lease check used before external checkpoint writes."""
        with self.engine.connect() as conn:
            row = self.task(conn, claim['id'])
            now = self.now(conn)
            self._check_lease(row, claim, now)

    def renew(self, claim, lease_seconds):
        with self.fenced(claim) as (conn, row, now):
            until = min(now + lease_seconds, row['started_at'] + row['plan']['deadline_seconds'])
            self.save_task(conn, row['id'], lease_until=until)

    def artifact(self, claim, key):
        task_id = claim['id']
        cached = self._cache_get(task_id, key)
        if cached is not None:
            return cached
        with self.engine.connect() as conn:
            value = conn.scalar(select(artifacts.c.body).where(
                artifacts.c.task_id == task_id, artifacts.c.work_key == key,
            ))
        if value is not None:
            self._cache_put(task_id, key, value)
            return deepcopy(value)
        return None

    def save_artifact(self, claim, key, value):
        task_id = claim['id']
        with self.fenced(claim) as (conn, row, _):
            original = conn.scalar(select(artifacts.c.body).where(
                artifacts.c.task_id == row['id'], artifacts.c.work_key == key,
            ))
            if original is not None:
                if original != value:
                    raise ValueError('verified work key produced conflicting results')
                self._cache_put(task_id, key, original)
                return original
            conn.execute(insert(artifacts).values(task_id=row['id'], work_key=key, body=value))
        self._cache_put(task_id, key, value)
        return value

    def reserve_call(self, claim, input_tokens, max_calls, max_tokens):
        with self.fenced(claim, allow_deadline=True) as (conn, row, now):
            if now >= row['started_at'] + row['plan']['deadline_seconds']:
                return 'TASK_DEADLINE'
            calls, tokens = row['calls'] + 1, row['tokens'] + input_tokens
            if calls > max_calls or (max_tokens is not None and tokens > max_tokens):
                return 'TASK_BUDGET_EXHAUSTED'
            self.save_task(conn, row['id'], calls=calls, tokens=tokens)
        return None

    def execution_inputs(self, claim):
        plan = claim['plan']
        with self.fenced(claim) as (conn, row, _):
            meeting = self.meeting(conn, row['meeting_id'], for_update=False)
            selected = []
            for phase in ('main', 'supplement'):
                if plan[phase] == 0:
                    continue
                query = select(segments.c.body).where(
                    segments.c.meeting_id == row['meeting_id'], segments.c.phase == phase, segments.c.seq <= plan[phase],
                ).order_by(segments.c.seq)
                selected.extend(conn.scalars(query).all())
            base = self.task(conn, plan['main_baseline']) if plan['main_baseline'] else None
            prev = self.task(conn, plan['previous']) if plan['previous'] else None
            supp = self.task(conn, plan['supplement_baseline']) if plan['supplement_baseline'] else None
        return (meeting['rules'], selected, base['result'] if base else None,
                prev['result'] if prev else None, supp['result'] if supp else None)
