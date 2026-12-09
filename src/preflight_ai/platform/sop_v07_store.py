from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
import json
import logging
from threading import Event, Lock
from time import monotonic

from sqlalchemy import (
    JSON, Column, ForeignKey, Index, Integer, MetaData, String, Table, UniqueConstraint,
    insert, inspect, select, text, update,
)
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from preflight_ai.platform.db_compat import (
    EPOCH_FLOAT,
    db_now,
    dialect_flags,
    ensure_index,
    mysql_table_indexes,
    normalize_database_url,
    release_shared_engine,
    schema_lock,
    shared_server_engine,
)
from preflight_ai.platform.wakeup import TOPIC_SOP_OUTBOX, TOPIC_SOP_TASK, notify_wakeup


log = logging.getLogger('sop.v07.store')
_CHANNEL_TO_TOPIC = {
    'sop_v07_task': TOPIC_SOP_TASK,
    TOPIC_SOP_TASK: TOPIC_SOP_TASK,
    'sop_v08_result': TOPIC_SOP_OUTBOX,
    TOPIC_SOP_OUTBOX: TOPIC_SOP_OUTBOX,
}


class LeaseLost(Exception):
    pass


def utc_time(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


metadata = MetaData()
meetings = Table(
    'sop_v07_meetings', metadata,
    Column('id', String(256), primary_key=True), Column('snapshot_id', String(64), nullable=False),
    Column('rules', JSON, nullable=False), Column('state', JSON, nullable=False),
)
segments = Table(
    'sop_v07_segments', metadata,
    Column('meeting_id', String(256), ForeignKey(meetings.c.id), primary_key=True),
    Column('phase', String(16), primary_key=True), Column('seq', Integer, primary_key=True),
    Column('segment_id', String(256), nullable=False), Column('received_at', EPOCH_FLOAT, nullable=False),
    Column('body', JSON, nullable=False), UniqueConstraint('meeting_id', 'segment_id'),
)
batches = Table(
    'sop_v07_batches', metadata,
    Column('meeting_id', String(256), ForeignKey(meetings.c.id), primary_key=True),
    Column('phase', String(16), primary_key=True), Column('batch_id', String(256), primary_key=True),
    Column('digest', String(64), nullable=False), Column('receipt', JSON, nullable=False),
)
tasks = Table(
    'sop_v07_tasks', metadata,
    Column('id', String(64), primary_key=True),
    Column('meeting_id', String(256), ForeignKey(meetings.c.id), nullable=False),
    Column('position', Integer, nullable=False), Column('kind', String(32), nullable=False),
    Column('phase', String(16), nullable=False), Column('phase_final', Integer, nullable=False),
    Column('target', Integer, nullable=False), Column('status', String(16), nullable=False),
    Column('ready_at', EPOCH_FLOAT, nullable=False), Column('created_at', EPOCH_FLOAT, nullable=False),
    Column('lease', String(64)), Column('lease_until', EPOCH_FLOAT), Column('started_at', EPOCH_FLOAT),
    Column('ended_at', EPOCH_FLOAT), Column('recoveries', Integer, nullable=False, default=0),
    Column('plan', JSON), Column('result', JSON), Column('error_code', String(64)),
    Column('retryable', Integer), Column('calls', Integer, nullable=False, default=0),
    Column('tokens', Integer, nullable=False, default=0), UniqueConstraint('meeting_id', 'position'),
)
Index('ix_sop_v07_task_ready', tasks.c.status, tasks.c.ready_at)
Index('ix_sop_v07_task_lease', tasks.c.status, tasks.c.lease_until)
artifacts = Table(
    'sop_v07_artifacts', metadata,
    Column('task_id', ForeignKey(tasks.c.id), primary_key=True),
    Column('work_key', String(64), primary_key=True), Column('body', JSON, nullable=False),
)
attempts = Table(
    'sop_v07_attempts', metadata,
    Column('lease', String(64), primary_key=True), Column('task_id', ForeignKey(tasks.c.id), nullable=False, index=True),
    Column('started_at', EPOCH_FLOAT, nullable=False), Column('ended_at', EPOCH_FLOAT), Column('outcome', String(64)),
)


outbox = Table(
    'sop_v08_outbox', metadata,
    Column('id', String(64), primary_key=True),
    Column('meeting_id', String(256), ForeignKey(meetings.c.id), nullable=False),
    Column('task_id', ForeignKey(tasks.c.id), nullable=False, unique=True),
    Column('event_seq', Integer, nullable=False), Column('body', JSON, nullable=False),
    Column('status', String(16), nullable=False), Column('ready_at', EPOCH_FLOAT, nullable=False),
    Column('lease', String(64)), Column('attempt_count', Integer, nullable=False, default=0),
    Column('last_error', String(64)), UniqueConstraint('meeting_id', 'event_seq'),
)
Index('ix_sop_v08_outbox_ready', outbox.c.status, outbox.c.ready_at)


def _is_mysql_cant_drop_index_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', exc)
    args = getattr(orig, 'args', ())
    if args and args[0] == 1091:
        return True
    msg = str(orig).lower()
    return '1091' in msg and ("can't drop" in msg or 'check that column/key exists' in msg)


def _drop_stale_mysql_index(conn, table_name: str, index_name: str, desired_cols: tuple[str, ...]) -> None:
    """Drop an existing MySQL/OceanBase index only if its inspected column order differs from desired_cols."""
    if getattr(getattr(conn, 'dialect', None), 'name', '') != 'mysql':
        return
    try:
        if getattr(getattr(conn, 'dialect', None), 'server_version_info', None) is not None:
            idx_map = mysql_table_indexes(conn, table_name)
        else:
            idx_map = {
                str(idx.get('name') or '').lower(): tuple(str(c).lower() for c in (idx.get('column_names') or ()))
                for idx in inspect(conn).get_indexes(table_name)
                if idx.get('name')
            }
    except Exception:
        return
    target_lower = index_name.lower()
    desired_lower = tuple(col.lower() for col in desired_cols)
    cols = idx_map.get(target_lower)
    if cols and cols != desired_lower:
        try:
            conn.execute(text(f'DROP INDEX {index_name} ON {table_name}'))
        except Exception as exc:
            if _is_mysql_cant_drop_index_error(exc):
                return
            raise


class Store:
    def __init__(self, url, *, clock=None, artifact_cache_size: int = 2048, role: str = 'default'):
        normalized = normalize_database_url(url)
        self.role = role
        self.engine = shared_server_engine(normalized, role=role)
        self.postgres, self.mysql, self.sqlite = dialect_flags(self.engine)
        self.server_db = self.postgres or self.mysql
        self._health_engine = (
            shared_server_engine(normalized, role='health')
            if self.server_db else None
        )
        self.postgres_dsn = (self.engine.url.set(drivername='postgresql').render_as_string(hide_password=False)
                             if self.postgres else None)
        self.clock = clock
        self._artifact_cache: OrderedDict[tuple[str, str, str], object] = OrderedDict()
        self._artifact_lock = Lock()
        self._artifact_cache_max = max(0, int(artifact_cache_size))
        self._close_lock = Lock()
        self._closed = False
        self._health_lock = Lock()
        self._health_ok_until = 0.0
        self._health_inflight: list | None = None
        self._health_cache_seconds = 1.0

    @staticmethod
    def _artifact_binding_sig(claim) -> str:
        plan = claim.get('plan') if isinstance(claim, dict) else None
        if not isinstance(plan, dict):
            return ''
        sig_obj = (plan.get('model'), plan.get('model_binding'))
        if sig_obj == (None, None):
            return ''
        return json.dumps(sig_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def _cache_get(self, task_id: str, binding_sig: str, key: str):
        if self._artifact_cache_max <= 0:
            return None
        cache_key = (task_id, binding_sig, key)
        with self._artifact_lock:
            value = self._artifact_cache.get(cache_key)
            if value is None:
                return None
            self._artifact_cache.move_to_end(cache_key)
            return deepcopy(value)

    def _cache_put(self, task_id: str, binding_sig: str, key: str, value) -> None:
        if self._artifact_cache_max <= 0 or value is None:
            return
        cache_key = (task_id, binding_sig, key)
        stored = deepcopy(value)
        with self._artifact_lock:
            self._artifact_cache[cache_key] = stored
            self._artifact_cache.move_to_end(cache_key)
            while len(self._artifact_cache) > self._artifact_cache_max:
                self._artifact_cache.popitem(last=False)

    def setup(self):
        with self.engine.begin() as conn:
            with schema_lock(conn, 'preflight_sop_schema', 1176505606):
                metadata.create_all(conn)
                # Ensure hot-path indexes exist with optimal leading columns on MySQL/OceanBase, PG, and SQLite.
                _drop_stale_mysql_index(conn, tasks.name, 'ix_sop_v07_task_active_head', ('status', 'meeting_id', 'position'))
                ensure_index(
                    conn,
                    tasks.name,
                    'ix_sop_v07_task_active_head',
                    'meeting_id, position',
                    where_sql="status IN ('queued', 'running')",
                    mysql_columns_sql='status, meeting_id, position',
                )
                _drop_stale_mysql_index(conn, outbox.name, 'ix_sop_v08_outbox_unconfirmed', ('meeting_id', 'event_seq', 'status'))
                ensure_index(
                    conn,
                    outbox.name,
                    'ix_sop_v08_outbox_unconfirmed',
                    'meeting_id, event_seq',
                    where_sql="status != 'confirmed'",
                    mysql_columns_sql='meeting_id, event_seq, status',
                )

    def notify(self, channel: str, payload: str = '') -> None:
        """Trigger loopback UDP wakeup (<1ms in allinone) and optional PostgreSQL NOTIFY."""
        topic = _CHANNEL_TO_TOPIC.get(channel)
        if topic is not None:
            notify_wakeup(topic, payload)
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
        return db_now(conn)

    def ready(self):
        with self.engine.connect() as conn:
            conn.execute(select(tasks.c.id).limit(1))

    def _probe_health_once(self) -> None:
        engine = self._health_engine if self._health_engine is not None else self.engine
        for attempt in range(2):
            try:
                with engine.connect() as conn:
                    try:
                        conn.execute(text('SELECT 1'))
                    except OperationalError:
                        conn.invalidate()
                        raise
                return
            except OperationalError:
                if attempt == 1:
                    raise

    def health_check(self):
        """Lightweight DB probe with 1.0s success-only singleflight coalescing on server databases."""
        if not self.server_db:
            with self.engine.connect() as conn:
                conn.execute(text('SELECT 1'))
            return
        while True:
            now = monotonic()
            with self._health_lock:
                if now < self._health_ok_until:
                    return
                flight = self._health_inflight
                if flight is None:
                    flight = [Event(), None]
                    self._health_inflight = flight
                    is_leader = True
                else:
                    is_leader = False
            if not is_leader:
                flight[0].wait()
                if flight[1] is not None:
                    raise flight[1]
                return
            err: BaseException | None = None
            try:
                self._probe_health_once()
            except BaseException as exc:
                err = exc
                raise
            finally:
                flight[1] = err
                with self._health_lock:
                    if err is None:
                        self._health_ok_until = monotonic() + self._health_cache_seconds
                    else:
                        self._health_ok_until = 0.0
                    if self._health_inflight is flight:
                        self._health_inflight = None
                flight[0].set()
            return

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if self._health_engine is not None:
            release_shared_engine(self._health_engine)
        release_shared_engine(self.engine)

    @contextmanager
    def transaction(self):
        with self.engine.begin() as conn:
            if self.sqlite:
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
            row = self.task(conn, claim['id'], for_update=self.server_db)
            now = self.now(conn)
            self._check_lease(row, claim, now, allow_deadline=allow_deadline)
            yield conn, row, now

    @contextmanager
    def fenced_meeting(self, claim, *, allow_deadline: bool = False):
        """Meeting + task fence in strict lock order (meetings -> tasks) for state settlement."""
        with self.transaction() as conn:
            meeting = self.meeting(conn, claim['meeting_id'], for_update=self.server_db)
            row = self.task(conn, claim['id'], for_update=self.server_db)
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
        binding_sig = self._artifact_binding_sig(claim)
        cached = self._cache_get(task_id, binding_sig, key)
        if cached is not None:
            return cached
        with self.engine.connect() as conn:
            value = conn.scalar(select(artifacts.c.body).where(
                artifacts.c.task_id == task_id, artifacts.c.work_key == key,
            ))
        if value is not None:
            self._cache_put(task_id, binding_sig, key, value)
            return deepcopy(value)
        return None

    def save_artifact(self, claim, key, value):
        task_id = claim['id']
        binding_sig = self._artifact_binding_sig(claim)
        with self.fenced(claim) as (conn, row, _):
            original = conn.scalar(select(artifacts.c.body).where(
                artifacts.c.task_id == row['id'], artifacts.c.work_key == key,
            ))
            if original is not None:
                if original != value:
                    raise ValueError('verified work key produced conflicting results')
                self._cache_put(task_id, binding_sig, key, original)
                return original
            conn.execute(insert(artifacts).values(task_id=row['id'], work_key=key, body=value))
        self._cache_put(task_id, binding_sig, key, value)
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
