import json
import logging
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from threading import Lock, RLock
from time import time
from uuid import uuid4

from sqlalchemy import (
    JSON, Boolean, Column, Index, Integer, MetaData, String, Table, UniqueConstraint,
    create_engine, event, exists, extract, false, func, inspect, literal_column, or_,
    select, text, true, tuple_, update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger
from preflight_ai.platform.db_compat import (
    EPOCH_FLOAT,
    audit_columns,
    db_now,
    dialect_flags,
    ensure_index,
    insert_ignore,
    is_server_dialect,
    normalize_database_url,
    release_shared_engine,
    schema_lock,
    shared_server_engine,
    supports_skip_locked,
    surrogate_pk,
)
from preflight_ai.platform.qa_sync_ledger import TURN_EVENTS_CHANNEL, WORKER_WAKE_CHANNEL, pg_notify
from preflight_ai.platform.wakeup import TOPIC_QA_TURN_EVENT, TOPIC_QA_WORK, notify_wakeup


log = logging.getLogger(__name__)
_FAQ_SNAPSHOT_KEEP_RECENT = 5
_FAQ_SNAPSHOT_WARN_BYTES = 8 * 1024 * 1024


class LeaseLost(Exception):
    pass


metadata = MetaData()
qa_sync_ledger.prepare(metadata)
faq_snapshots = Table(
    'icc_ai_qa_faq_snapshot', metadata,
    surrogate_pk('qa_faq_snap_id', '标准问答快照主键ID'),
    Column('etag', String(128), nullable=False, comment='标准问答快照内容指纹ETag'),
    Column('items', JSON, nullable=False, comment='生效标准问答条目列表JSON'),
    *audit_columns(),
    UniqueConstraint('etag', name='UK_AI_QA_FAQ_ETAG'),
    comment='算法问答标准问答快照表',
)
faq_head = Table(
    'icc_ai_qa_faq_head', metadata,
    surrogate_pk('qa_faq_head_id', '标准问答头指针主键ID'),
    Column('head_slot', Integer, nullable=False, comment='头指针槽位号：1历史拉取/2推送生效'),
    Column('etag', String(128), nullable=True, comment='当前生效标准问答快照ETag'),
    Column('revision', Integer, nullable=False, default=0, server_default=text('0'), comment='头指针乐观锁递增版本号'),
    *audit_columns(),
    UniqueConstraint('head_slot', name='UK_AI_QA_FAQ_SLOT'),
    comment='算法问答标准问答生效头指针表',
)

faq_current = Table(
    'icc_ai_qa_faq_current', metadata,
    surrogate_pk('qa_faq_item_id', '标准问答条目主键ID'),
    Column('faq_id', String(128), nullable=False, comment='标准问答外部业务唯一标识'),
    Column('content', JSON, nullable=False, comment='标准问答内容JSON（问题、答案、分类、关键词）'),
    Column('enabled', Boolean, nullable=False, default=False, server_default=false(), comment='启用状态：0停用/1启用'),
    *audit_columns(),
    UniqueConstraint('faq_id', name='UK_AI_QA_FAQ_UID'),
    comment='算法问答标准问答当前生效表',
)
# Head 1 belongs to the legacy provider. Once present, head 2 is authoritative,
# including its NULL ETag while the pushed inventory is being reconciled.
_PUSH_HEAD = 2


def _active_head(*columns):
    return select(*columns).order_by(faq_head.c.head_slot.desc()).limit(1)


def begin_faq_sync(conn):
    if not inspect(conn).has_table(faq_current.name):
        raise ValueError('QA migration 003 required')
    _ensure_push_head(conn)


def _ensure_push_head(conn):
    conn.execute(insert_ignore(
        conn, faq_head, {'head_slot': _PUSH_HEAD, 'revision': 0}, index_elements=[faq_head.c.head_slot],
    ))


def _lock_push_head(conn):
    _ensure_push_head(conn)
    return conn.execute(select(faq_head.c.etag).where(faq_head.c.head_slot == _PUSH_HEAD).with_for_update()).scalar_one()


def _publish_faq(conn, previous_etag, *, recent_etags=(), max_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT):
    items = conn.scalars(select(faq_current.c.content).where(faq_current.c.enabled).order_by(faq_current.c.faq_id)).all()
    data = json.dumps(items, sort_keys=True, separators=(',', ':')).encode('ascii')
    if len(data) > _FAQ_SNAPSHOT_WARN_BYTES:
        log.warning(
            'qa_faq_snapshot_size_exceeded bytes=%d threshold_bytes=%d count=%d',
            len(data), _FAQ_SNAPSHOT_WARN_BYTES, len(items),
        )
    # Unquoted internal keys cannot collide with the provider's strong ETags.
    etag = 'push:' + sha256(data).hexdigest()
    # Always ensure the snapshot row exists so manually deleted snapshot rows self-heal even when etag is unchanged.
    conn.execute(insert_ignore(
        conn, faq_snapshots, {'etag': etag, 'items': items}, index_elements=[faq_snapshots.c.etag],
    ))
    if etag != previous_etag:
        conn.execute(update(faq_head).where(faq_head.c.head_slot == _PUSH_HEAD).values(etag=etag, revision=faq_head.c.revision + 1))
        _collect_snapshots(conn, etag, previous_etag, recent_etags=recent_etags, max_keep=max_keep)
    return etag, items


def _collect_snapshots(conn, *keep, recent_etags=(), max_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT):
    """Delete pushed snapshots not referenced by active head, unfinished turns, or the latest N snapshots.

    Legacy provider snapshots stay for the 003 audit. Finished turns referencing evicted snapshots have
    their ``faq_etag`` cleared first, then candidate snapshot rows are locked ``FOR UPDATE`` in sorted
    order before re-checking live ``faq_head`` / ``turns`` references so concurrent ``submit()`` pins
    cannot be evicted under READ COMMITTED even without physical foreign-key constraints.
    """
    keep_explicit = [etag for etag in dict.fromkeys(keep) if etag is not None]
    limit = max(len(keep_explicit), int(max_keep))
    protected = list(keep_explicit)
    for etag in recent_etags:
        if len(protected) >= limit:
            break
        if etag is not None and etag not in protected:
            protected.append(etag)
    try:
        with conn.begin_nested():
            cand_stmt = select(faq_snapshots.c.etag).where(
                faq_snapshots.c.etag.startswith('push:'),
                faq_snapshots.c.etag.not_in(protected) if protected else true(),
                ~exists().where(faq_head.c.etag == faq_snapshots.c.etag),
                ~exists().where((turns.c.faq_etag == faq_snapshots.c.etag) & turns.c.status.is_(None)),
            )
            cand_res = conn.execute(cand_stmt)
            if cand_res is None or not hasattr(cand_res, 'scalars'):
                return
            candidates = list(cand_res.scalars().all())
            if not candidates:
                return
            extra_keep = max(0, int(max_keep) - len(protected))
            if extra_keep > 0 and len(candidates) > extra_keep:
                usage_res = conn.execute(
                    select(turns.c.faq_etag, func.max(turns.c.created_at))
                    .where(turns.c.faq_etag.in_(candidates))
                    .group_by(turns.c.faq_etag)
                )
                last_used = {row[0]: float(row[1] or 0.0) for row in usage_res.all()} if usage_res is not None else {}
                ordered_cands = sorted(candidates, key=lambda tag: (last_used.get(tag, 0.0), tag), reverse=True)
                evict = ordered_cands[extra_keep:]
            elif extra_keep >= len(candidates):
                evict = []
            else:
                evict = candidates
            for offset in range(0, len(evict), 200):
                batch = sorted(evict[offset:offset + 200])
                # Clear finished turns BEFORE locking faq_snapshots so lock order stays turns -> faq_snapshots
                # (matching submit(), avoiding deadlocks).
                conn.execute(
                    update(turns)
                    .where(turns.c.status.is_not(None), turns.c.faq_etag.in_(batch))
                    .values(faq_etag=None)
                )
                # Lock candidate snapshot rows FOR UPDATE in deterministic order so any in-flight submit()
                # holding FOR SHARE commits first and new submit() calls cannot pin these rows mid-GC.
                lock_stmt = (
                    select(faq_snapshots.c.etag)
                    .where(faq_snapshots.c.etag.in_(batch))
                    .order_by(faq_snapshots.c.etag)
                )
                if is_server_dialect(conn):
                    lock_stmt = lock_stmt.with_for_update()
                lock_res = conn.execute(lock_stmt)
                if lock_res is None or not hasattr(lock_res, 'scalars'):
                    continue
                locked = list(lock_res.scalars().all())
                if not locked:
                    continue
                # Fresh READ COMMITTED queries see any turn committed by a concurrent submit() before lock acquisition.
                head_res = conn.execute(select(faq_head.c.etag).where(faq_head.c.etag.in_(locked)))
                turn_res = conn.execute(select(turns.c.faq_etag).where(turns.c.faq_etag.in_(locked)))
                pinned_head = set(head_res.scalars().all()) if head_res is not None and hasattr(head_res, 'scalars') else set()
                pinned_turns = set(turn_res.scalars().all()) if turn_res is not None and hasattr(turn_res, 'scalars') else set()
                evictable = [tag for tag in locked if tag not in pinned_head and tag not in pinned_turns]
                if evictable:
                    conn.execute(faq_snapshots.delete().where(faq_snapshots.c.etag.in_(evictable)))
    except IntegrityError:
        pass  # Defensive guard if a legacy DB still carries FK constraints; a later publish collects the rest.


def _apply_faq(
    conn,
    item,
    previous_item,
    *,
    publish=True,
    legacy_cutover=False,
    recent_etags=(),
    max_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT,
    published_out=None,
):
    # Different resource IDs can both change the single published snapshot.
    # When publishing immediately, lock the push head before mutating; for deferred batches (publish=False),
    # sync_batch locks icc_ai_qa_sync_head in sorted faq_id order first and locks push head once at batch end.
    etag = _lock_push_head(conn) if publish else None
    if hasattr(conn, 'info') and isinstance(conn.info, dict):
        conn.info['qa_faq_touched'] = True
    operation = item['operation']
    faq_id = item['faq_id']
    needs_publish = False
    if operation in ('create', 'update'):
        content = {key: value for key, value in item.items() if key != 'operation'}
        if operation == 'create':
            conn.execute(faq_current.insert().values(faq_id=faq_id, content=content, enabled=False))
        else:
            conn.execute(faq_current.update().where(faq_current.c.faq_id == faq_id).values(content=content))
            enabled = conn.execute(select(faq_current.c.enabled).where(faq_current.c.faq_id == faq_id)).scalar_one()
            needs_publish = bool(enabled)
    else:
        enabled = operation == 'enable'
        conn.execute(faq_current.update().where(faq_current.c.faq_id == faq_id).values(enabled=enabled))
        needs_publish = True
    if publish and etag is None and not legacy_cutover:
        needs_publish = True
    if publish and needs_publish and (etag is not None or not legacy_cutover):
        pub = _publish_faq(conn, etag, recent_etags=recent_etags, max_keep=max_keep)
        if published_out is not None:
            published_out.append(pub)


def sync_faq_item(
    conn,
    item,
    *,
    publish=True,
    legacy_cutover=False,
    recent_etags=(),
    max_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT,
    published_out=None,
):
    """Apply a validated push in the caller's transaction, including its receipt.

    With publish=False the caller publishes once after its batch, see TurnStore.publish_faq.
    """
    return qa_sync_ledger.apply_item(
        conn,
        item,
        'faq',
        partial(
            _apply_faq,
            publish=publish,
            legacy_cutover=legacy_cutover,
            recent_etags=recent_etags,
            max_keep=max_keep,
            published_out=published_out,
        ),
    )


def complete_faq_sync(conn, *, recent_etags=(), max_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT):
    """Publish the reconciled inventory, even when it contains zero enabled FAQs."""
    return _publish_faq(conn, _lock_push_head(conn), recent_etags=recent_etags, max_keep=max_keep)


sessions = Table(
    'icc_ai_qa_session', metadata,
    surrogate_pk('qa_session_id', '问答会话主键ID'),
    Column('session_code', String(36), nullable=False, comment='业务会话UUID标识'),
    Column('position', Integer, nullable=False, default=0, server_default=text('0'), comment='会话当前最新轮次序号'),
    *audit_columns(),
    UniqueConstraint('session_code', name='UK_AI_QA_SES_CODE'),
    comment='算法智能问答会话主表',
)
index_snapshots = Table(
    'icc_ai_qa_index_snapshot', metadata,
    surrogate_pk('qa_idx_snap_id', '文档范围快照主键ID'),
    Column('snapshot_id', String(64), nullable=False, comment='冻结文档范围快照SHA256标识'),
    Column('scope', JSON, nullable=False, comment='冻结的有效文档版本范围列表JSON'),
    *audit_columns(),
    UniqueConstraint('snapshot_id', name='UK_AI_QA_ISNAP_UID'),
    comment='算法问答轮次冻结文档范围快照表',
)
turns = Table(
    'icc_ai_qa_turn', metadata,
    surrogate_pk('qa_turn_id', '问答轮次主键ID'),
    Column('session_id', String(36), nullable=False, comment='所属问答会话UUID标识'),
    Column('request_id', String(128), nullable=False, comment='单轮请求幂等唯一标识'),
    Column('question', JSON, nullable=False, comment='用户提问原始文本JSON'),
    Column('position', Integer, nullable=False, comment='轮次在会话内的顺序序号（从1开始）'),
    Column(
        'status',
        String(24),
        nullable=True,
        comment='轮次终态（NULL处理中/faq_answered标准问答命中/supported有依据回答/partially_supported部分覆盖/unsupported无依据/failed失败）',
    ),
    Column('created_at', EPOCH_FLOAT, nullable=False, comment='轮次创建Unix时间戳(秒)'),
    Column('deadline', EPOCH_FLOAT, nullable=False, comment='轮次超时截止Unix时间戳(秒)'),
    Column('lease', String(32), nullable=True, comment='当前执行Worker租约UUID'),
    Column('lease_until', EPOCH_FLOAT, nullable=True, comment='执行租约到期Unix时间戳(秒)'),
    Column('faq_etag', String(128), nullable=True, comment='本轮冻结的标准问答快照ETag'),
    Column('inputs', JSON(none_as_null=True), nullable=True, comment='本轮冻结的检索输入与快照引用JSON'),
    Column('events', JSON, nullable=False, comment='SSE流式输出事件帧序列JSON'),
    *audit_columns(),
    UniqueConstraint('session_id', 'request_id', name='UK_AI_QA_TURN_KEY'),
    comment='算法智能问答轮次记录表',
)
Index('IDX_AI_QA_TURN_POS', turns.c.session_id, turns.c.position)
Index('IDX_AI_QA_TURN_FAQ_ETAG', turns.c.faq_etag, turns.c.status)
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
    def __init__(
        self,
        database_url=None,
        *,
        initialize=False,
        role='default',
        engine=None,
        legacy_cutover: bool = False,
        faq_snapshot_keep: int = _FAQ_SNAPSHOT_KEEP_RECENT,
    ):
        self.legacy_cutover = bool(legacy_cutover)
        self._faq_snapshot_keep = max(2, int(faq_snapshot_keep))
        self._faq_cache = None
        self._faq_by_etag: OrderedDict[str, object] = OrderedDict()
        self._recent_faq_etags: list[str] = []
        self._on_faq_published: list = []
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
                conn.execute(insert_ignore(
                    conn, faq_head, {'head_slot': 1, 'revision': 0}, index_elements=[faq_head.c.head_slot],
                ))
        self._has_index_snapshots = True

    def ensure_schema(self):
        """Idempotently create icc_ai_qa_index_snapshot and hot indexes on existing initialized DBs."""
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_turn_schema', 1176505607):
                index_snapshots.create(conn, checkfirst=True)
                self._ensure_schema_in_tx(conn)
        self._has_index_snapshots = True

    def _ensure_schema_in_tx(self, conn):
        ensure_index(
            conn,
            turns.name,
            'IDX_AI_QA_TURN_QUEUE',
            'deadline, lease_until, created_at',
            where_sql='status IS NULL',
            mysql_columns_sql='status, deadline, lease_until, created_at',
        )
        ensure_index(
            conn,
            turns.name,
            'IDX_AI_QA_TURN_TIME',
            'created_at, session_id',
        )
        ensure_index(
            conn,
            turns.name,
            'IDX_AI_QA_TURN_FAQ_ETAG',
            'faq_etag, status',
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
        conn.execute(insert_ignore(
            conn, index_snapshots, {'snapshot_id': snapshot_id, 'scope': scope},
            index_elements=[index_snapshots.c.snapshot_id],
        ))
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

    def register_faq_publish_hook(self, callback) -> None:
        with self._faq_cache_lock:
            if callback not in self._on_faq_published:
                self._on_faq_published.append(callback)

    def _recent_etags_snapshot(self) -> tuple[str, ...]:
        with self._faq_cache_lock:
            return tuple(self._recent_faq_etags)

    def _record_published_faq(self, etag: str | None, items) -> None:
        if etag is None or items is None:
            return
        with self._faq_cache_lock:
            self._recent_faq_etags = [etag, *(e for e in self._recent_faq_etags if e != etag)][:self._faq_snapshot_keep]
            hooks = list(self._on_faq_published)
        for hook in hooks:
            try:
                hook(etag, items)
            except Exception as exc:
                log.warning('qa_faq_publish_hook_error error=%s', type(exc).__name__, exc_info=True)

    def sync_item(self, item, *, publish=True):
        recent = self._recent_etags_snapshot()
        published: list[tuple[str, list]] = []
        with self._transaction() as conn:
            receipt = sync_faq_item(
                conn,
                item,
                publish=publish,
                legacy_cutover=self.legacy_cutover,
                recent_etags=recent,
                max_keep=self._faq_snapshot_keep,
                published_out=published,
            )
        if published:
            self._record_published_faq(*published[-1])
        return receipt

    def sync_batch(self, items, apply_fn):
        """Apply a whole FAQ sync batch in sorted faq_id lock order and publish once atomically."""
        ordered = sorted(
            enumerate(items),
            key=lambda pair: (
                0,
                pair[1]['faq_id'],
                pair[0],
            ) if isinstance(pair[1], dict) and isinstance(pair[1].get('faq_id'), str) else (1, '', pair[0]),
        )
        receipts = [None] * len(items)
        recent = self._recent_etags_snapshot()
        published = None
        with self._transaction() as conn:
            if hasattr(conn, 'info') and isinstance(conn.info, dict):
                conn.info['qa_faq_touched'] = False
            for orig_idx, item in ordered:
                receipts[orig_idx] = apply_fn(conn, item)
            touched = bool(conn.info.pop('qa_faq_touched', False)) if (
                hasattr(conn, 'info') and isinstance(conn.info, dict)
            ) else False
            row = conn.execute(
                select(faq_head.c.etag).where(faq_head.c.head_slot == _PUSH_HEAD).with_for_update()
            ).one_or_none()
            if row is None and touched and not self.legacy_cutover:
                etag = _lock_push_head(conn)
                published = _publish_faq(conn, etag, recent_etags=recent, max_keep=self._faq_snapshot_keep)
            elif row is not None and (row[0] is not None or not self.legacy_cutover):
                published = _publish_faq(conn, row[0], recent_etags=recent, max_keep=self._faq_snapshot_keep)
        if published is not None:
            self._record_published_faq(*published)
        return receipts

    def publish_faq(self):
        """Publish the pushed inventory after a deferred batch.

        When ``legacy_cutover`` is False (default), a NULL push head is published immediately so FAQ sync
        cannot remain stuck. When ``legacy_cutover`` is True, publishing waits for explicit ``complete_faq_sync()``.
        """
        recent = self._recent_etags_snapshot()
        published = None
        with self._transaction() as conn:
            row = conn.execute(
                select(faq_head.c.etag).where(faq_head.c.head_slot == _PUSH_HEAD).with_for_update()
            ).one_or_none()
            if row is None and not self.legacy_cutover:
                etag = _lock_push_head(conn)
                published = _publish_faq(conn, etag, recent_etags=recent, max_keep=self._faq_snapshot_keep)
            elif row is not None and (row[0] is not None or not self.legacy_cutover):
                published = _publish_faq(conn, row[0], recent_etags=recent, max_keep=self._faq_snapshot_keep)
        if published is not None:
            self._record_published_faq(*published)

    def begin_faq_sync(self):
        with self._transaction() as conn:
            begin_faq_sync(conn)

    def complete_faq_sync(self):
        recent = self._recent_etags_snapshot()
        with self._transaction() as conn:
            published = complete_faq_sync(conn, recent_etags=recent, max_keep=self._faq_snapshot_keep)
        if published is not None:
            self._record_published_faq(*published)
        return published

    def ensure_fresh_faq_ready(self, *, legacy_cutover: bool | None = None) -> bool:
        """Ensure an active FAQ snapshot exists.

        When ``legacy_cutover`` is False (default), any NULL active head ETag publishes immediately
        even if legacy head1/snapshots exist. When ``legacy_cutover`` is True, preserves 003 cutover
        isolation by bootstrapping only when zero snapshots and no non-NULL head ETag exist.
        """
        use_legacy = self.legacy_cutover if legacy_cutover is None else bool(legacy_cutover)
        recent = self._recent_etags_snapshot()
        published = None
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_turn_schema', 1176505607):
                if not inspect(conn).has_table(faq_current.name):
                    return False
                if use_legacy:
                    has_snapshot = conn.scalar(select(faq_snapshots.c.etag).limit(1)) is not None
                    has_head_etag = conn.scalar(
                        select(faq_head.c.etag).where(faq_head.c.etag.is_not(None)).limit(1)
                    ) is not None
                    if has_snapshot or has_head_etag:
                        return False
                    published = complete_faq_sync(conn, recent_etags=recent, max_keep=self._faq_snapshot_keep)
                else:
                    active_etag = conn.scalar(_active_head(faq_head.c.etag))
                    if active_etag is not None:
                        has_row = conn.scalar(
                            select(faq_snapshots.c.etag).where(faq_snapshots.c.etag == active_etag)
                        ) is not None
                        if has_row:
                            return False
                    published = complete_faq_sync(conn, recent_etags=recent, max_keep=self._faq_snapshot_keep)
        if published is not None:
            self._record_published_faq(*published)
        return True

    def faq_readiness(self) -> tuple[str | None, int]:
        """Read-only check returning (verified_faq_etag, enabled_faq_count)."""
        with self._memory_lock, self.engine.connect() as conn:
            etag = conn.scalar(_active_head(faq_head.c.etag))
            if etag is None:
                return None, 0
            cached = self._get_cached_faq(etag)
            if cached is not None:
                exists_row = conn.scalar(select(faq_snapshots.c.etag).where(faq_snapshots.c.etag == etag))
                if exists_row is None:
                    return None, 0
                return etag, len(cached)
            row = conn.execute(
                select(faq_snapshots.c.etag, faq_snapshots.c['items']).where(faq_snapshots.c.etag == etag)
            ).one_or_none()
            if row is None or row[1] is None:
                return None, 0
            etag, items = row
        self._cache_faq(etag, items, set_head=True)
        return etag, len(items)

    def faq_head(self):
        with self._memory_lock, self.engine.connect() as conn:
            return conn.execute(_active_head(faq_head.c.etag, faq_head.c.revision)).one()

    def replace_faq(self, revision, etag, items):
        with self._transaction() as conn:
            head = conn.execute(_active_head(faq_head).with_for_update()).mappings().one()
            if head['head_slot'] == _PUSH_HEAD or head['revision'] != revision:
                return False
            original = conn.scalar(select(faq_snapshots.c['items']).where(faq_snapshots.c.etag == etag))
            if original is None:
                conn.execute(faq_snapshots.insert().values(etag=etag, items=items))
            elif original != items:
                raise ValueError('FAQ content changed without a new ETag')
            if head['etag'] == etag:
                return False
            conn.execute(update(faq_head).where(faq_head.c.head_slot == 1).values(etag=etag, revision=revision + 1))
        self._record_published_faq(etag, items)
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

    def active_pinned_versions(self) -> set[tuple[str, int]]:
        """Return all (document_id, version) pairs pinned by unfinished turns (status IS NULL)."""
        pinned: set[tuple[str, int]] = set()
        with self._memory_lock, self.engine.connect() as conn:
            raw_inputs = conn.scalars(
                select(turns.c.inputs).where(turns.c.status.is_(None))
            ).all()
            snapshot_ids: set[str] = set()
            scopes: list = []
            for inp in raw_inputs:
                if not isinstance(inp, dict):
                    continue
                scope = inp.get('scope')
                if isinstance(scope, list):
                    scopes.append(scope)
                elif isinstance(inp.get('snapshot_id'), str):
                    snapshot_ids.add(inp['snapshot_id'])
            if snapshot_ids and self._supports_index_snapshots(conn):
                sorted_ids = sorted(snapshot_ids)
                for offset in range(0, len(sorted_ids), _EVENTS_BATCH_CHUNK):
                    batch = sorted_ids[offset:offset + _EVENTS_BATCH_CHUNK]
                    for scope in conn.scalars(
                        select(index_snapshots.c.scope).where(index_snapshots.c.snapshot_id.in_(batch))
                    ).all():
                        if isinstance(scope, list):
                            scopes.append(scope)
        for scope in scopes:
            for entry in scope:
                if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    doc_id, ver = entry[0], entry[1]
                    if isinstance(doc_id, str) and isinstance(ver, int):
                        pinned.add((doc_id, ver))
        return pinned

    def submit(self, session_id, request_id, question, inputs, timeout_seconds, timeout_frame, *, scope_query=None,
               created_out=None):
        created = False
        timed_out_key = None
        with self._transaction() as conn:
            conn.execute(insert_ignore(
                conn, sessions, {'session_code': session_id, 'position': 0},
                index_elements=[sessions.c.session_code],
            ))
            session = sessions.c.session_code == session_id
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
                    etag = rows[0].etag if rows else None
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
            # Walk IDX_AI_QA_TURN_QUEUE in pure index order (status, deadline, lease_until) without filesort.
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
