from contextlib import contextmanager
from datetime import UTC, datetime
from time import time

from sqlalchemy import (
    JSON, Column, Float, ForeignKey, Index, Integer, MetaData, String, Table, UniqueConstraint,
    create_engine, extract, func, insert, select, update,
)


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


class Store:
    def __init__(self, url, *, clock=None):
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
        self.postgres = self.engine.dialect.name == 'postgresql'
        self.postgres_dsn = (self.engine.url.set(drivername='postgresql').render_as_string(hide_password=False)
                             if self.postgres else None)
        self.clock = clock

    def setup(self):
        metadata.create_all(self.engine)

    def now(self, conn):
        if self.clock is not None:
            return self.clock()
        if self.postgres:
            return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
        return time()

    def ready(self):
        with self.engine.connect() as conn:
            conn.execute(select(tasks.c.id).limit(1))

    @contextmanager
    def transaction(self):
        with self.engine.begin() as conn:
            if self.engine.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    @staticmethod
    def meeting(conn, meeting_id):
        return conn.execute(select(meetings).where(meetings.c.id == meeting_id).with_for_update()).mappings().one_or_none()

    @staticmethod
    def task(conn, task_id):
        return conn.execute(select(tasks).where(tasks.c.id == task_id)).mappings().one_or_none()

    @staticmethod
    def save_task(conn, task_id, **values):
        conn.execute(update(tasks).where(tasks.c.id == task_id).values(**values))

    @staticmethod
    def save_state(conn, meeting_id, state):
        conn.execute(update(meetings).where(meetings.c.id == meeting_id).values(state=state))

    @contextmanager
    def fenced(self, claim):
        with self.transaction() as conn:
            self.meeting(conn, claim['meeting_id'])
            row = self.task(conn, claim['id'])
            now = self.now(conn)
            if not row or row['status'] != 'running' or row['lease'] != claim['lease'] or row['lease_until'] <= now:
                raise LeaseLost
            yield conn, row, now

    def renew(self, claim, lease_seconds):
        with self.fenced(claim) as (conn, row, now):
            until = min(now + lease_seconds, row['started_at'] + row['plan']['deadline_seconds'])
            self.save_task(conn, row['id'], lease_until=until)

    def artifact(self, claim, key):
        with self.fenced(claim) as (conn, row, _):
            return conn.scalar(select(artifacts.c.body).where(artifacts.c.task_id == row['id'], artifacts.c.work_key == key))

    def save_artifact(self, claim, key, value):
        with self.fenced(claim) as (conn, row, _):
            original = conn.scalar(select(artifacts.c.body).where(artifacts.c.task_id == row['id'], artifacts.c.work_key == key))
            if original is not None:
                if original != value:
                    raise ValueError('verified work key produced conflicting results')
                return original
            conn.execute(insert(artifacts).values(task_id=row['id'], work_key=key, body=value))
        return value

    def reserve_call(self, claim, input_tokens, max_calls, max_tokens):
        with self.fenced(claim) as (conn, row, now):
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
            meeting = self.meeting(conn, row['meeting_id'])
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
