"""Per-resource ordering and durable receipts, in the same transaction as domain changes."""
import json
import logging
import re
from threading import Condition, Event, Lock, Thread
from time import monotonic

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, UniqueConstraint, func, select, text

from preflight_ai.platform.db_compat import (
    audit_columns,
    compact_json_serializer,
    insert_ignore,
    surrogate_pk,
)


log = logging.getLogger(__name__)
_PG_CHANNEL = re.compile(r'[a-z][a-z0-9_]{0,62}')
TURN_EVENTS_CHANNEL = 'qa_turn_events'
WORKER_WAKE_CHANNEL = 'qa_worker_wake'


metadata = MetaData()
heads = Table(
    'icc_ai_qa_sync_head', metadata,
    surrogate_pk('qa_sync_head_id', '同步版本头主键ID'),
    Column('kind', String(16), nullable=False, comment='同步资源类型（faq标准问答/document知识文档）'),
    Column('resource_id', String(128), nullable=False, comment='外部资源唯一标识（faq_id或document_id）'),
    Column('version', Integer, nullable=False, default=0, server_default=text('0'), comment='当前已生效同步版本号'),
    Column(
        'operation',
        String(16),
        nullable=True,
        comment='最近一次同步操作类型（create新增/update更新/enable启用/disable停用/delete删除/seed迁移水印）',
    ),
    *audit_columns(),
    UniqueConstraint('kind', 'resource_id', name='UK_AI_QA_SHEAD_KEY'),
    comment='算法问答知识同步版本头表',
)
receipts = Table(
    'icc_ai_qa_sync_receipt', metadata,
    surrogate_pk('qa_sync_receipt_id', '同步幂等回执主键ID'),
    Column('kind', String(16), nullable=False, comment='同步资源类型（faq标准问答/document知识文档）'),
    Column('resource_id', String(128), nullable=False, comment='外部资源唯一标识（faq_id或document_id）'),
    Column('version', Integer, nullable=False, comment='已处理的同步版本号'),
    Column('payload', JSON, nullable=False, comment='原始同步请求体JSON（用于幂等重放比对）'),
    *audit_columns(),
    UniqueConstraint('kind', 'resource_id', 'version', name='UK_AI_QA_SRCPT_KEY'),
    comment='算法问答知识同步幂等回执表',
)


json_text = compact_json_serializer


class InvalidChange(ValueError):
    """A domain rejected this operation before it consumed a version."""


def prepare(target_metadata):
    for table in (heads, receipts):
        if table.name not in target_metadata.tables:
            table.to_metadata(target_metadata)


def seed_head(conn, kind, resource_id, version, operation):
    """Register an audited migration watermark. No successful push is implied."""
    conn.execute(heads.insert().values(kind=kind, resource_id=resource_id, version=version, operation=operation))


def apply_item(conn, item, kind, apply, *, validate_new=None):
    id_key = kind + '_id'
    resource_id = item[id_key]
    version = int(item['version'][1:])
    operation = item['operation']
    identity = {id_key: resource_id, 'version': item['version']}
    key = {'kind': kind, 'resource_id': resource_id}
    # With a unique head even the first concurrent create has a row to lock.
    if version == 1 and operation == 'create':
        conn.execute(insert_ignore(
            conn, heads, {**key, 'version': 0}, index_elements=[heads.c.kind, heads.c.resource_id],
        ))
    head = conn.execute(select(heads).filter_by(**key).with_for_update()).mappings().one_or_none()
    current = head['version'] if head else 0
    if version <= current:
        original = conn.scalar(select(receipts.c.payload).filter_by(**key, version=version))
        if original == item:
            return identity | {'result': 'ok'}
        return identity | {'result': 'error', 'message': '该版本已有其他内容，或属于迁移前的版本。'}
    if version != current + 1:
        return identity | {'result': 'retry', 'expected_version': f'v{current + 1}'}
    exists = head is not None and head['operation'] not in (None, 'seed')
    if (head and head['operation'] == 'delete') or ((operation == 'create') == exists):
        return identity | {'result': 'error', 'message': '操作与记录当前状态不符。'}
    if validate_new is not None:
        validate_new()
    previous = conn.scalar(select(receipts.c.payload).filter_by(**key, version=current)) if current else None
    apply(conn, item, previous)
    conn.execute(receipts.insert().values(**key, version=version, payload=item))
    conn.execute(heads.update().filter_by(**key).values(version=version, operation=operation))
    return identity | {'result': 'ok'}


def pg_notify(conn, channel: str, payload: str = '') -> None:
    """Emit a transactional PostgreSQL NOTIFY (no-op on SQLite)."""
    if conn.dialect.name == 'postgresql':
        conn.execute(select(func.pg_notify(channel, payload)))


def postgres_dsn(engine) -> str | None:
    """Return a psycopg3 connection string for a PostgreSQL SQLAlchemy engine, else None."""
    if engine is None or engine.dialect.name != 'postgresql':
        return None
    return engine.url.set(drivername='postgresql').render_as_string(hide_password=False)


class WakeSignal:
    """Generation-based thread wakeup signal that avoids lost notifications."""

    def __init__(self):
        self._cond = Condition()
        self._gen = 0

    def generation(self) -> int:
        with self._cond:
            return self._gen

    def notify(self) -> None:
        with self._cond:
            self._gen += 1
            self._cond.notify_all()

    def wait_since(self, gen: int, stop: Event, timeout: float) -> bool:
        deadline = monotonic() + max(0.0, timeout)
        with self._cond:
            while self._gen == gen and not stop.is_set():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.5))
            return self._gen != gen


class PgListenHub:
    """Single dedicated PostgreSQL LISTEN connection dispatching to sync and async waiters."""

    def __init__(self, dsn: str, channels: tuple[str, ...]):
        for ch in channels:
            if not _PG_CHANNEL.fullmatch(ch):
                raise ValueError(f'invalid PostgreSQL channel: {ch!r}')
        self.dsn = dsn
        self.channels = tuple(dict.fromkeys(channels))
        self._stop = Event()
        self._lock = Lock()
        self._connected = False
        self._sync_waiters: dict[tuple[str, str], WakeSignal] = {}
        self._async_waiters: dict[tuple[str, str], set[tuple[object, object]]] = {}
        self._callbacks: dict[tuple[str, str], set[object]] = {}
        self._thread = Thread(target=self._run, name='qa-pg-listen', daemon=True)
        self._thread.start()

    @property
    def connected(self) -> bool:
        return self._connected and not self._stop.is_set()

    def signal(self, channel: str, payload: str) -> WakeSignal:
        key = (channel, payload)
        with self._lock:
            sig = self._sync_waiters.get(key)
            if sig is None:
                sig = WakeSignal()
                self._sync_waiters[key] = sig
            return sig

    def register_async(self, channel: str, payload: str, loop, event) -> None:
        key = (channel, payload)
        with self._lock:
            self._async_waiters.setdefault(key, set()).add((loop, event))

    def unregister_async(self, channel: str, payload: str, loop, event) -> None:
        key = (channel, payload)
        with self._lock:
            bucket = self._async_waiters.get(key)
            if bucket is not None:
                bucket.discard((loop, event))
                if not bucket:
                    self._async_waiters.pop(key, None)

    def register_callback(self, channel: str, payload: str, callback) -> None:
        key = (channel, payload)
        with self._lock:
            self._callbacks.setdefault(key, set()).add(callback)

    def unregister_callback(self, channel: str, payload: str, callback) -> None:
        key = (channel, payload)
        with self._lock:
            bucket = self._callbacks.get(key)
            if bucket is not None:
                bucket.discard(callback)
                if not bucket:
                    self._callbacks.pop(key, None)

    def _dispatch(self, channel: str, payload: str) -> None:
        with self._lock:
            sigs = [sig for key, sig in self._sync_waiters.items()
                    if key == (channel, payload) or key == (channel, '')]
            async_targets = list(self._async_waiters.get((channel, payload), ()))
            callbacks = list(self._callbacks.get((channel, payload), ()))
            if payload:
                async_targets.extend(self._async_waiters.get((channel, ''), ()))
                callbacks.extend(self._callbacks.get((channel, ''), ()))
        for sig in sigs:
            sig.notify()
        for cb in callbacks:
            try:
                cb(payload)
            except Exception:
                pass
        for loop, event in async_targets:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def wake_all(self) -> None:
        with self._lock:
            sigs = list(self._sync_waiters.values())
            async_targets = [target for bucket in self._async_waiters.values() for target in bucket]
            callbacks = [cb for bucket in self._callbacks.values() for cb in bucket]
        for sig in sigs:
            sig.notify()
        for cb in callbacks:
            try:
                cb('')
            except Exception:
                pass
        for loop, event in async_targets:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def close(self) -> None:
        self._stop.set()
        self.wake_all()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        try:
            import psycopg
        except ImportError:
            log.warning('qa_pg_listen disabled: optional psycopg package is not installed')
            return

        backoff = 1.0
        while not self._stop.is_set():
            conn = None
            try:
                conn = psycopg.connect(self.dsn, autocommit=True, connect_timeout=5)
                for ch in self.channels:
                    conn.execute(f'LISTEN {ch}')
                self._connected = True
                backoff = 1.0
                # Wake all waiters after (re)connect so no notifications missed during downtime are lost.
                self.wake_all()
                while not self._stop.is_set():
                    for notify in conn.notifies(timeout=0.5):
                        if self._stop.is_set():
                            break
                        self._dispatch(notify.channel, notify.payload or '')
            except Exception as exc:
                self._connected = False
                self.wake_all()
                if not self._stop.is_set():
                    log.warning('qa_pg_listen reconnect error=%s retry_in=%.1fs', type(exc).__name__, backoff)
                    self._stop.wait(backoff)
                    backoff = min(5.0, backoff * 2.0)
            finally:
                self._connected = False
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

