"""Read-only SQLAlchemy inspection for QA documents, chunks, and FAQs."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic
from typing import Any

from sqlalchemy import (
    String,
    Text,
    case,
    cast,
    create_engine,
    event,
    func,
    inspect,
    literal,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool, QueuePool

from preflight_ai.platform import qa_sync_ledger as ledger
from preflight_ai.platform.db_compat import char_length_expr, normalize_database_url, safe_set_mysql_readonly
from preflight_ai.platform.qa_index_store import chunks, documents, versions
from preflight_ai.platform.qa_turn_store import (
    faq_current,
    faq_head,
    faq_snapshots,
    sessions as qa_sessions,
    turns as qa_turns,
)
from preflight_ai.platform.risk_store import risk_runs
from preflight_ai.platform.sop_v07_store import (
    meetings as sop_meetings,
    segments as sop_segments,
    tasks as sop_tasks,
)
from .history_store import (
    build_history_summary,
    default_meeting_title,
    format_utc_iso,
    normalize_meeting_info,
    summarize_qa_snapshot,
    summarize_risk_snapshot,
)

DEFAULT_CHUNK_MAX_CHARS = 600
_VERSION_RE = re.compile(r'^v([1-9][0-9]{0,8})$')
_PG_READONLY_OPT = '-cdefault_transaction_read_only=on'
_TABLE_CACHE_HIT_TTL = 60.0
_TABLE_CACHE_MISS_TTL = 2.0
_STAGE_KINDS = ('main_final_review', 'supplement_review', 'minutes_generate')
_KIND_TO_STAGE = {
    'main_final_review': 'main_final',
    'supplement_review': 'supplement_final',
    'minutes_generate': 'minutes_generate',
}


def _format_version(num: int | None) -> str | None:
    return f'v{num}' if isinstance(num, int) and num > 0 else None


def _format_ts(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def build_readonly_engine(database_url: str) -> Engine:
    """Create a strictly read-only SQLAlchemy engine for MySQL/OceanBase, PostgreSQL, or file-backed SQLite."""
    raw = (database_url or '').strip()
    if not raw:
        raise ValueError('database URL is empty')
    try:
        normalized = normalize_database_url(raw)
        url = make_url(normalized)
    except (ArgumentError, ValueError) as exc:
        raise ValueError('invalid database URL') from exc

    backend = url.get_backend_name()
    if backend == 'sqlite':
        if not url.database or url.database == ':memory:':
            raise ValueError('read-only SQLite requires a file path')
        db_path = Path(url.database).resolve()
        uri = db_path.as_uri() + '?mode=ro'
        return create_engine(
            'sqlite://',
            creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False),
            poolclass=NullPool,
            hide_parameters=True,
        )

    if backend == 'postgresql':
        query = dict(url.query)
        existing_options = query.pop('options', '')
        if isinstance(existing_options, (list, tuple)):
            existing_options = ' '.join(str(x) for x in existing_options if x)
        options = f'{_PG_READONLY_OPT} {existing_options}'.strip() if existing_options else _PG_READONLY_OPT
        clean_url = url.set(drivername='postgresql+psycopg', query=query)
        try:
            return create_engine(
                clean_url,
                poolclass=QueuePool,
                pool_size=3,
                max_overflow=3,
                pool_pre_ping=True,
                pool_timeout=10.0,
                hide_parameters=True,
                connect_args={'options': options, 'connect_timeout': 3},
                isolation_level='REPEATABLE READ',
            )
        except ModuleNotFoundError as exc:
            raise ValueError('PostgreSQL 驱动（psycopg）未安装，请安装可选依赖 [postgres] 或改用 MySQL/OceanBase') from exc

    if backend == 'mysql':
        clean_url = url.set(drivername='mysql+pymysql')
        engine = create_engine(
            clean_url,
            poolclass=QueuePool,
            pool_size=3,
            max_overflow=3,
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_timeout=10.0,
            hide_parameters=True,
            connect_args={
                'connect_timeout': 5,
                'read_timeout': 30,
                'write_timeout': 30,
                'charset': 'utf8mb4',
            },
            isolation_level='READ COMMITTED',
        )
        event.listen(engine, 'connect', safe_set_mysql_readonly)
        return engine

    raise ValueError(f'unsupported database backend: {backend}')


class DatabaseReader:
    """Read-only QA database inspector supporting MySQL/OceanBase, PostgreSQL, and SQLite."""

    def __init__(self, database_url: str, *, chunk_max_chars: int = DEFAULT_CHUNK_MAX_CHARS):
        self._engine = build_readonly_engine(database_url)
        self._dialect = self._engine.dialect.name
        self._is_sqlite = self._dialect == 'sqlite'
        self._chunk_max_chars = max(1, int(chunk_max_chars))
        self._table_cache: dict[str, tuple[bool, float]] = {}
        self._table_cache_lock = Lock()

    def close(self) -> None:
        self._engine.dispose()

    def _has_table(self, conn, table_name: str) -> bool:
        now = monotonic()
        with self._table_cache_lock:
            cached = self._table_cache.get(table_name)
            if cached is not None and cached[1] > now:
                return cached[0]
        exists = bool(inspect(conn).has_table(table_name))
        ttl = _TABLE_CACHE_HIT_TTL if exists else _TABLE_CACHE_MISS_TTL
        with self._table_cache_lock:
            self._table_cache[table_name] = (exists, now + ttl)
        return exists

    def check_health(self) -> dict[str, Any]:
        try:
            with self._engine.connect() as conn:
                conn.execute(text('SELECT 1'))
            return {'ok': True, 'detail': 'ok'}
        except SQLAlchemyError as exc:
            return {'ok': False, 'detail': f'数据库连接失败（{type(exc).__name__}）'}

    def list_documents(self, *, chunk_max_chars: int | None = None) -> dict[str, Any]:
        threshold = max(1, int(chunk_max_chars if chunk_max_chars is not None else self._chunk_max_chars))
        try:
            with self._engine.connect() as conn:
                if not (
                    self._has_table(conn, documents.name)
                    and self._has_table(conn, versions.name)
                    and self._has_table(conn, chunks.name)
                ):
                    return {'connected': True, 'documents': [], 'chunk_max_chars': threshold, 'detail': 'QA 知识库表尚未初始化'}

                has_heads = self._has_table(conn, ledger.heads.name)
                join_expr = documents.join(
                    versions,
                    (versions.c.document_id == documents.c.document_id)
                    & (versions.c.version == documents.c.latest_version),
                )

                cols: list[Any] = [
                    documents.c.document_id,
                    documents.c.enabled,
                    documents.c.active_version,
                    versions.c.version,
                    versions.c.body,
                    versions.c.display_name,
                    versions.c.category,
                    versions.c.actual_format,
                    versions.c.status,
                    versions.c.error,
                    versions.c.queued_at,
                ]
                if has_heads:
                    join_expr = join_expr.outerjoin(
                        ledger.heads,
                        (ledger.heads.c.kind == 'document')
                        & (ledger.heads.c.resource_id == documents.c.document_id),
                    )
                    cols.append(ledger.heads.c.version.label('operation_version'))

                stmt = (
                    select(*cols)
                    .select_from(join_expr)
                    .where(~documents.c.deleted)
                    .order_by(versions.c.queued_at.desc(), documents.c.document_id.asc())
                )

                rows = conn.execute(stmt).mappings().all()

                # Aggregate chunk stats ONLY for active/latest valid (document_id, version) pairs,
                # avoiding full-table GROUP BY scans over historical superseded versions in qa_index_chunks.
                target_pairs: list[tuple[str, int]] = []
                seen_pairs: set[tuple[str, int]] = set()
                for row in rows:
                    ver = row['version'] or row['active_version']
                    if isinstance(ver, int) and ver > 0:
                        pair = (str(row['document_id']), ver)
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            target_pairs.append(pair)

                stats_by_pair: dict[tuple[str, int], tuple[int, int, int]] = {}
                if target_pairs:
                    quote_len = char_length_expr(self._dialect, chunks.c.quote)
                    for offset in range(0, len(target_pairs), 100):
                        batch = target_pairs[offset : offset + 100]
                        pair_filter = or_(
                            *[(chunks.c.document_id == doc_id) & (chunks.c.version == ver) for doc_id, ver in batch]
                        )
                        stat_rows = conn.execute(
                            select(
                                chunks.c.document_id.label('doc_id'),
                                chunks.c.version.label('ver'),
                                func.count().label('chunk_count'),
                                func.max(quote_len).label('max_chunk_chars'),
                                func.sum(case((quote_len > threshold, 1), else_=0)).label('over_limit'),
                            )
                            .where(pair_filter)
                            .group_by(chunks.c.document_id, chunks.c.version)
                        ).mappings().all()
                        for srow in stat_rows:
                            stats_by_pair[(str(srow['doc_id']), int(srow['ver']))] = (
                                int(srow['chunk_count'] or 0),
                                int(srow['max_chunk_chars'] or 0),
                                int(srow['over_limit'] or 0),
                            )

                items: list[dict[str, Any]] = []
                for row in rows:
                    body = row['body'] if isinstance(row['body'], dict) else {}
                    file_name = body.get('file_name') or row['display_name'] or row['document_id']
                    display_name = row['display_name'] or file_name
                    op_ver = row.get('operation_version') if has_heads else None
                    ver = row['version'] or row['active_version']
                    chunk_count, max_chunk_chars, over_limit = (
                        stats_by_pair.get((str(row['document_id']), int(ver)), (0, 0, 0))
                        if isinstance(ver, int) and ver > 0
                        else (0, 0, 0)
                    )
                    items.append(
                        {
                            'document_id': row['document_id'],
                            'version': _format_version(row['version']),
                            'active_version': _format_version(row['active_version']),
                            'operation_version': _format_version(op_ver),
                            'display_name': display_name,
                            'file_name': file_name,
                            'file_url': body.get('file_url'),
                            'category': row['category'],
                            'actual_format': row['actual_format'],
                            'status': row['status'],
                            'error': row['error'],
                            'enabled': bool(row['enabled']),
                            'chunk_count': chunk_count,
                            'max_chunk_chars': max_chunk_chars,
                            'chunk_max_chars': threshold,
                            'over_limit': over_limit,
                            'over_1000': over_limit,
                            'updated_at': _format_ts(row['queued_at']),
                        }
                    )
                return {'connected': True, 'documents': items, 'chunk_max_chars': threshold}
        except SQLAlchemyError as exc:
            return {
                'connected': False,
                'documents': [],
                'chunk_max_chars': threshold,
                'detail': f'读取文档库失败（{type(exc).__name__}）',
            }

    def list_chunks(
        self,
        document_id: str,
        version: str | None = None,
        *,
        page: int = 1,
        page_size: int = 20,
        q: str = '',
        chunk_max_chars: int | None = None,
    ) -> dict[str, Any] | None:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        query_text = (q or '').strip().casefold()
        threshold = max(1, int(chunk_max_chars if chunk_max_chars is not None else self._chunk_max_chars))

        try:
            with self._engine.connect() as conn:
                if self._is_sqlite:
                    conn.exec_driver_sql('BEGIN')
                if not (self._has_table(conn, documents.name) and self._has_table(conn, chunks.name)):
                    return None

                if version:
                    match = _VERSION_RE.fullmatch(version.strip())
                    if not match:
                        raise ValueError('version must match v<N>')
                    ver_num = int(match.group(1))
                    exists_row = conn.execute(
                        select(versions.c.version)
                        .join(documents, documents.c.document_id == versions.c.document_id)
                        .where(
                            versions.c.document_id == document_id,
                            versions.c.version == ver_num,
                            ~documents.c.deleted,
                        )
                    ).first()
                    if exists_row is None:
                        return None
                else:
                    doc_row = conn.execute(
                        select(documents.c.latest_version, documents.c.active_version).where(
                            documents.c.document_id == document_id,
                            ~documents.c.deleted,
                        )
                    ).mappings().first()
                    if doc_row is None:
                        return None
                    ver_num = doc_row['latest_version'] or doc_row['active_version']
                    if not ver_num:
                        return None

                version_str = f'v{ver_num}'
                quote_len = char_length_expr(self._dialect, chunks.c.quote)
                stats = conn.execute(
                    select(
                        func.count().label('total'),
                        func.max(quote_len).label('max_chars'),
                        func.sum(case((quote_len > threshold, 1), else_=0)).label('over_limit'),
                    ).where(chunks.c.document_id == document_id, chunks.c.version == ver_num)
                ).mappings().one()

                total = int(stats['total'] or 0)
                max_chars = int(stats['max_chars'] or 0)
                over_limit = int(stats['over_limit'] or 0)

                if not query_text:
                    rows = conn.execute(
                        select(chunks.c.position, chunks.c.quote, chunks.c.locator)
                        .where(chunks.c.document_id == document_id, chunks.c.version == ver_num)
                        .order_by(chunks.c.position.asc())
                        .offset((page - 1) * page_size)
                        .limit(page_size)
                    ).all()
                    items = [
                        {
                            'chunk_id': f'{document_id}/{version_str}/{row.position + 1}',
                            'position': row.position,
                            'quote': row.quote,
                            'char_len': len(row.quote),
                            'locator': row.locator if isinstance(row.locator, dict) else {},
                        }
                        for row in rows
                    ]
                    filtered_total = total
                else:
                    base_where = _build_chunk_search_where(
                        document_id,
                        version_str,
                        ver_num,
                        query_text,
                        dialect=self._dialect,
                    )
                    filtered_total = int(
                        conn.scalar(select(func.count()).select_from(chunks).where(base_where)) or 0
                    )
                    rows = conn.execute(
                        select(chunks.c.position, chunks.c.quote, chunks.c.locator)
                        .where(base_where)
                        .order_by(chunks.c.position.asc())
                        .offset((page - 1) * page_size)
                        .limit(page_size)
                    ).all()
                    items = [
                        {
                            'chunk_id': f'{document_id}/{version_str}/{row.position + 1}',
                            'position': row.position,
                            'quote': row.quote,
                            'char_len': len(row.quote),
                            'locator': row.locator if isinstance(row.locator, dict) else {},
                        }
                        for row in rows
                    ]

                return {
                    'connected': True,
                    'document_id': document_id,
                    'version': version_str,
                    'items': items,
                    'total': total,
                    'filtered_total': filtered_total,
                    'max_chars': max_chars,
                    'chunk_max_chars': threshold,
                    'over_limit': over_limit,
                    'over_1000': over_limit,
                    'page': page,
                    'page_size': page_size,
                }
        except SQLAlchemyError as exc:
            return {
                'connected': False,
                'document_id': document_id,
                'version': version,
                'items': [],
                'total': 0,
                'filtered_total': 0,
                'max_chars': 0,
                'chunk_max_chars': threshold,
                'over_limit': 0,
                'over_1000': 0,
                'page': page,
                'page_size': page_size,
                'detail': f'读取切片失败（{type(exc).__name__}）',
            }

    def list_faqs(self) -> dict[str, Any]:
        try:
            with self._engine.connect() as conn:
                has_current = self._has_table(conn, faq_current.name)
                has_heads = self._has_table(conn, ledger.heads.name)
                items: list[dict[str, Any]] = []

                if has_current:
                    join_expr = faq_current
                    cols: list[Any] = [faq_current.c.faq_id, faq_current.c.content, faq_current.c.enabled]
                    if has_heads:
                        join_expr = faq_current.outerjoin(
                            ledger.heads,
                            (ledger.heads.c.kind == 'faq') & (ledger.heads.c.resource_id == faq_current.c.faq_id),
                        )
                        cols.extend([ledger.heads.c.version.label('op_version'), ledger.heads.c.operation.label('op_name')])

                    stmt = select(*cols).select_from(join_expr).order_by(faq_current.c.faq_id.asc())
                    for row in conn.execute(stmt).mappings().all():
                        if has_heads and row.get('op_name') == 'delete':
                            continue
                        content = row['content'] if isinstance(row['content'], dict) else {}
                        items.append(
                            {
                                'faq_id': row['faq_id'],
                                'version': content.get('version'),
                                'operation_version': _format_version(row.get('op_version')) if has_heads else content.get('version'),
                                'question': content.get('question', ''),
                                'answer': content.get('answer', ''),
                                'category': content.get('category'),
                                'keywords': content.get('keywords') if isinstance(content.get('keywords'), list) else [],
                                'enabled': bool(row['enabled']),
                            }
                        )

                if not items and self._has_table(conn, faq_head.name) and self._has_table(conn, faq_snapshots.name):
                    etag = conn.scalar(select(faq_head.c.etag).order_by(faq_head.c.id.desc()).limit(1))
                    if etag:
                        snap = conn.scalar(select(faq_snapshots.c.items).where(faq_snapshots.c.etag == etag))
                        if isinstance(snap, list):
                            for entry in snap:
                                if not isinstance(entry, dict):
                                    continue
                                items.append(
                                    {
                                        'faq_id': entry.get('faq_id', ''),
                                        'version': entry.get('version'),
                                        'operation_version': entry.get('version'),
                                        'question': entry.get('question', ''),
                                        'answer': entry.get('answer', ''),
                                        'category': entry.get('category'),
                                        'keywords': entry.get('keywords') if isinstance(entry.get('keywords'), list) else [],
                                        'enabled': True,
                                    }
                                )

                return {'connected': True, 'items': items, 'total': len(items)}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'total': 0, 'detail': f'读取 FAQ 失败（{type(exc).__name__}）'}

    def list_sop_meetings(self, limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(500, int(limit)))
        try:
            with self._engine.connect() as conn:
                if self._is_sqlite:
                    conn.exec_driver_sql('BEGIN')
                if not (
                    self._has_table(conn, sop_meetings.name)
                    and self._has_table(conn, sop_segments.name)
                    and self._has_table(conn, sop_tasks.name)
                ):
                    return {'connected': True, 'items': [], 'detail': 'SOP 会议表尚未初始化'}

                # Collect bounded candidate meeting IDs before aggregating segments/tasks (avoid full-table GROUP BY).
                candidate_ids: list[str] = []
                seen_ids: set[str] = set()

                def _add_candidates(ids: list[Any], cap: int) -> None:
                    for raw_id in ids:
                        mid = str(raw_id)
                        if mid not in seen_ids:
                            seen_ids.add(mid)
                            candidate_ids.append(mid)
                            if len(candidate_ids) >= cap:
                                break

                task_recent_ts = func.coalesce(sop_tasks.c.ended_at, sop_tasks.c.started_at, sop_tasks.c.created_at)
                recent_task_mids = conn.scalars(
                    select(sop_tasks.c.meeting_id)
                    .order_by(task_recent_ts.desc())
                    .limit(min(limit * 8, 2000))
                ).all()
                _add_candidates(recent_task_mids, limit)

                recent_seg_mids = conn.scalars(
                    select(sop_segments.c.meeting_id)
                    .where((sop_segments.c.phase == 'main') & (sop_segments.c.seq == 1))
                    .order_by(sop_segments.c.received_at.desc())
                    .limit(limit)
                ).all()
                _add_candidates(recent_seg_mids, limit * 2)

                if len(candidate_ids) < limit:
                    fallback_mids = conn.scalars(
                        select(sop_meetings.c.id).order_by(sop_meetings.c.id.desc()).limit(limit)
                    ).all()
                    _add_candidates(fallback_mids, limit * 2)

                if not candidate_ids:
                    return {'connected': True, 'items': []}

                seg_agg = (
                    select(
                        sop_segments.c.meeting_id.label('meeting_id'),
                        func.max(sop_segments.c.received_at).label('seg_max_ts'),
                    )
                    .where(sop_segments.c.meeting_id.in_(candidate_ids))
                    .group_by(sop_segments.c.meeting_id)
                    .subquery()
                )
                task_agg = (
                    select(
                        sop_tasks.c.meeting_id.label('meeting_id'),
                        func.max(task_recent_ts).label('task_max_ts'),
                        func.max(sop_tasks.c.created_at).label('task_created_ts'),
                        func.max(sop_tasks.c.started_at).label('task_started_ts'),
                    )
                    .where(sop_tasks.c.meeting_id.in_(candidate_ids))
                    .group_by(sop_tasks.c.meeting_id)
                    .subquery()
                )
                t_ts = func.coalesce(task_agg.c.task_max_ts, 0.0)
                s_ts = func.coalesce(seg_agg.c.seg_max_ts, 0.0)
                sort_ts = case((t_ts >= s_ts, t_ts), else_=s_ts)

                meeting_rows = conn.execute(
                    select(
                        sop_meetings.c.id,
                        sop_meetings.c.state,
                        task_agg.c.task_max_ts,
                        task_agg.c.task_created_ts,
                        task_agg.c.task_started_ts,
                    )
                    .where(sop_meetings.c.id.in_(candidate_ids))
                    .outerjoin(seg_agg, seg_agg.c.meeting_id == sop_meetings.c.id)
                    .outerjoin(task_agg, task_agg.c.meeting_id == sop_meetings.c.id)
                    .order_by(sort_ts.desc(), sop_meetings.c.id.asc())
                    .limit(limit)
                ).mappings().all()

                if not meeting_rows:
                    return {'connected': True, 'items': []}

                meeting_ids = [row['id'] for row in meeting_rows]

                seg_counts: dict[str, dict[str, int]] = {}
                seg_bounds: dict[str, list[float]] = {}
                seg_rows = conn.execute(
                    select(
                        sop_segments.c.meeting_id,
                        sop_segments.c.phase,
                        func.count().label('cnt'),
                        func.min(sop_segments.c.received_at).label('min_ts'),
                        func.max(sop_segments.c.received_at).label('max_ts'),
                    )
                    .where(sop_segments.c.meeting_id.in_(meeting_ids))
                    .group_by(sop_segments.c.meeting_id, sop_segments.c.phase)
                ).mappings().all()
                for row in seg_rows:
                    mid = row['meeting_id']
                    seg_counts.setdefault(mid, {})[row['phase']] = int(row['cnt'] or 0)
                    for key in ('min_ts', 'max_ts'):
                        val = row[key]
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            seg_bounds.setdefault(mid, []).append(float(val))

                # SQL pushdown: filter to the 3 display stages, pick 1 winning row per (meeting_id, kind)
                # via window function, and project ONLY tiny coverage counts (never pull full minutes/transcript JSON).
                stage_stmt = _build_sop_stage_query(meeting_ids, dialect=self._dialect)
                stage_rows = conn.execute(stage_stmt).mappings().all()
                selected_by_meeting: dict[str, dict[str, dict[str, Any] | None]] = {}
                for srow in stage_rows:
                    stage = _KIND_TO_STAGE.get(srow['kind'])
                    if stage is None:
                        continue
                    bucket = selected_by_meeting.setdefault(
                        srow['meeting_id'],
                        {'main_final': None, 'supplement_final': None, 'minutes_generate': None},
                    )
                    bucket[stage] = _serialize_projected_stage_task(srow)

                items: list[dict[str, Any]] = []
                for row in meeting_rows:
                    mid = row['id']
                    info = _extract_db_meeting_info(row['state'])
                    counts = seg_counts.get(mid, {})
                    selected_tasks = selected_by_meeting.get(
                        mid,
                        {'main_final': None, 'supplement_final': None, 'minutes_generate': None},
                    )
                    all_ts = list(seg_bounds.get(mid, []))
                    for tcol in ('task_max_ts', 'task_created_ts', 'task_started_ts'):
                        val = row[tcol]
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            all_ts.append(float(val))
                    updated_at = format_utc_iso(max(all_ts)) if all_ts else None
                    items.append(
                        build_history_summary(
                            record_id=f'db:{mid}',
                            meeting_id=mid,
                            source='db',
                            pinned=False,
                            title=default_meeting_title(mid, info),
                            notes='',
                            meeting_info=info,
                            main_segment_count=counts.get('main', 0),
                            supplement_segment_count=counts.get('supplement', 0),
                            tasks=selected_tasks,
                            updated_at=updated_at,
                        )
                    )
                return {'connected': True, 'items': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'detail': f'读取 SOP 会议记录失败（{type(exc).__name__}）'}

    def get_sop_meeting_detail(self, meeting_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            if self._is_sqlite:
                conn.exec_driver_sql('BEGIN')
            if not (
                self._has_table(conn, sop_meetings.name)
                and self._has_table(conn, sop_segments.name)
                and self._has_table(conn, sop_tasks.name)
            ):
                return None

            meeting_row = conn.execute(
                select(sop_meetings).where(sop_meetings.c.id == meeting_id)
            ).mappings().one_or_none()
            if meeting_row is None:
                return None

            seg_rows = conn.execute(
                select(
                    sop_segments.c.phase,
                    sop_segments.c.seq,
                    sop_segments.c.segment_id,
                    sop_segments.c.received_at,
                    sop_segments.c.body,
                )
                .where(sop_segments.c.meeting_id == meeting_id)
                .order_by(sop_segments.c.phase.asc(), sop_segments.c.seq.asc())
            ).mappings().all()

            main_segments: list[dict[str, Any]] = []
            supplement_segments: list[dict[str, Any]] = []
            timestamps: list[float] = []
            for seg in seg_rows:
                body = dict(seg['body']) if isinstance(seg['body'], dict) else {}
                body.setdefault('segment_id', seg['segment_id'])
                body.setdefault('seq', seg['seq'])
                if isinstance(seg['received_at'], (int, float)) and not isinstance(seg['received_at'], bool):
                    timestamps.append(float(seg['received_at']))
                if seg['phase'] == 'supplement':
                    supplement_segments.append(body)
                else:
                    main_segments.append(body)

            main_segments.sort(key=lambda item: int(item.get('seq') or 0))
            supplement_segments.sort(key=lambda item: int(item.get('seq') or 0))

            task_rows = conn.execute(
                select(
                    sop_tasks.c.id,
                    sop_tasks.c.position,
                    sop_tasks.c.kind,
                    sop_tasks.c.phase_final,
                    sop_tasks.c.status,
                    sop_tasks.c.created_at,
                    sop_tasks.c.started_at,
                    sop_tasks.c.ended_at,
                    sop_tasks.c.result,
                    sop_tasks.c.error_code,
                    sop_tasks.c.retryable,
                )
                .where(sop_tasks.c.meeting_id == meeting_id)
                .order_by(sop_tasks.c.position.asc())
            ).mappings().all()

            selected_tasks, min_task_ts, max_task_ts = _pick_stage_tasks(task_rows)
            if min_task_ts is not None:
                timestamps.append(min_task_ts)
            if max_task_ts is not None:
                timestamps.append(max_task_ts)

            info = _extract_db_meeting_info(meeting_row['state'])
            created_at = format_utc_iso(min(timestamps)) if timestamps else None
            updated_at = format_utc_iso(max(timestamps)) if timestamps else None

            return {
                'schema_version': 1,
                'record_id': f'db:{meeting_id}',
                'source': 'db',
                'pinned': False,
                'title': default_meeting_title(meeting_id, info),
                'notes': '',
                'created_at': created_at,
                'updated_at': updated_at,
                'meeting_id': meeting_id,
                'meeting_info': info,
                'rules': meeting_row['rules'] if isinstance(meeting_row['rules'], list) else [],
                'main_segments': main_segments,
                'supplement_segments': supplement_segments,
                'tasks': selected_tasks,
            }

    def list_qa_sessions(self, limit: int = 100) -> dict[str, Any]:
        capped = max(1, min(int(limit), 200))
        try:
            with self._engine.connect() as conn:
                if not (self._has_table(conn, qa_sessions.name) and self._has_table(conn, qa_turns.name)):
                    return {'connected': True, 'items': [], 'detail': 'QA 会话表尚未初始化'}

                # Pick bounded candidate session IDs by recency before GROUP BY aggregation (avoid full-table GROUP BY).
                candidate_sids: list[str] = []
                seen_sids: set[str] = set()
                recent_sids = conn.scalars(
                    select(qa_turns.c.session_id)
                    .order_by(qa_turns.c.created_at.desc())
                    .limit(capped * 5)
                ).all()
                for raw_sid in recent_sids:
                    sid = str(raw_sid)
                    if sid not in seen_sids:
                        seen_sids.add(sid)
                        candidate_sids.append(sid)
                        if len(candidate_sids) >= capped:
                            break
                if len(candidate_sids) < capped:
                    first_turn_sids = conn.scalars(
                        select(qa_turns.c.session_id)
                        .where(qa_turns.c.position == 1)
                        .order_by(qa_turns.c.created_at.desc())
                        .limit(capped)
                    ).all()
                    for raw_sid in first_turn_sids:
                        sid = str(raw_sid)
                        if sid not in seen_sids:
                            seen_sids.add(sid)
                            candidate_sids.append(sid)
                            if len(candidate_sids) >= capped:
                                break

                if not candidate_sids:
                    return {'connected': True, 'items': []}

                # SQL pushdown: aggregate candidate sessions without transferring `events`.
                sess_rows = conn.execute(
                    select(
                        qa_turns.c.session_id,
                        func.count().label('turn_count'),
                        func.min(qa_turns.c.created_at).label('min_ts'),
                        func.max(qa_turns.c.created_at).label('max_ts'),
                    )
                    .where(qa_turns.c.session_id.in_(candidate_sids))
                    .group_by(qa_turns.c.session_id)
                    .order_by(func.max(qa_turns.c.created_at).desc(), qa_turns.c.session_id.asc())
                    .limit(capped)
                ).mappings().all()

                if not sess_rows:
                    return {'connected': True, 'items': []}

                top_sids = [str(row['session_id']) for row in sess_rows]

                # Fetch first & last turn metadata via window functions, and sum source counts in SQL.
                edge_stmt, done_sources_col = _build_qa_edge_turns_query(top_sids, dialect=self._dialect)
                edge_rows = conn.execute(edge_stmt).mappings().all()

                first_q_by_sid: dict[str, str] = {}
                last_q_by_sid: dict[str, str] = {}
                last_status_by_sid: dict[str, str] = {}
                for erow in edge_rows:
                    sid = str(erow['session_id'])
                    q_text = erow['question'] if isinstance(erow['question'], str) else str(erow['question'] or '')
                    if erow['rn_asc'] == 1:
                        first_q_by_sid[sid] = q_text
                    if erow['rn_desc'] == 1:
                        last_q_by_sid[sid] = q_text
                        d_status = erow['done_status']
                        last_status_by_sid[sid] = str(d_status or erow['status'] or 'pending')

                src_rows = conn.execute(
                    select(
                        qa_turns.c.session_id,
                        func.coalesce(func.sum(done_sources_col), 0).label('source_count'),
                    )
                    .where(qa_turns.c.session_id.in_(top_sids))
                    .group_by(qa_turns.c.session_id)
                ).mappings().all()
                source_count_by_sid = {str(r['session_id']): int(r['source_count'] or 0) for r in src_rows}

                items: list[dict[str, Any]] = []
                for row in sess_rows:
                    sid = str(row['session_id'])
                    first_q = first_q_by_sid.get(sid, '')
                    last_q = last_q_by_sid.get(sid, '')
                    q_stripped = first_q.strip()
                    if q_stripped:
                        title = q_stripped if len(q_stripped) <= 36 else f'{q_stripped[:36]}…'
                    else:
                        title = sid
                    items.append(
                        {
                            'module': 'qa',
                            'record_id': f'db:{sid}',
                            'session_id': sid,
                            'source': 'db',
                            'pinned': False,
                            'title': title,
                            'notes': '',
                            'turn_count': int(row['turn_count'] or 0),
                            'first_question': first_q,
                            'last_question': last_q,
                            'status': last_status_by_sid.get(sid, 'pending'),
                            'source_count': source_count_by_sid.get(sid, 0),
                            'updated_at': format_utc_iso(row['max_ts']) or format_utc_iso(row['min_ts']),
                        }
                    )
                return {'connected': True, 'items': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'detail': f'读取 QA 会话历史失败（{type(exc).__name__}）'}

    def get_qa_session_detail(self, session_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            if not (self._has_table(conn, qa_sessions.name) and self._has_table(conn, qa_turns.name)):
                return None
            rows = conn.execute(
                select(
                    qa_turns.c.session_id,
                    qa_turns.c.request_id,
                    qa_turns.c.question,
                    qa_turns.c.position,
                    qa_turns.c.status,
                    qa_turns.c.created_at,
                    qa_turns.c.events,
                )
                .where(qa_turns.c.session_id == session_id)
                .order_by(qa_turns.c.position.asc(), qa_turns.c.created_at.asc())
            ).mappings().all()
            if not rows:
                return None
            turns = [_serialize_db_qa_turn(row) for row in rows]
            timestamps = [float(r['created_at']) for r in rows if isinstance(r['created_at'], (int, float))]
            first_q = turns[0]['question'] if turns else session_id
            title = first_q if len(first_q) <= 36 else f'{first_q[:36]}…'
            return {
                'schema_version': 1,
                'module': 'qa',
                'record_id': f'db:{session_id}',
                'source': 'db',
                'pinned': False,
                'title': title,
                'notes': '',
                'created_at': format_utc_iso(min(timestamps)) if timestamps else None,
                'updated_at': format_utc_iso(max(timestamps)) if timestamps else None,
                'session_id': session_id,
                'turns': turns,
            }

    def list_risk_runs(self, limit: int = 100) -> dict[str, Any]:
        capped = max(1, min(int(limit), 200))
        try:
            with self._engine.connect() as conn:
                if not self._has_table(conn, risk_runs.name):
                    return {'connected': True, 'items': [], 'detail': '风险解读留痕表尚未初始化'}
                comb_col, factor_cnt_col, point_cnt_col, ref_cnt_col = _risk_summary_projection_cols(self._dialect)
                rows = conn.execute(
                    select(
                        risk_runs.c.run_id,
                        risk_runs.c.request_id,
                        risk_runs.c.rule_id,
                        risk_runs.c.rule_name,
                        risk_runs.c.flight_no,
                        risk_runs.c.flight_date,
                        risk_runs.c.status,
                        risk_runs.c.http_status,
                        risk_runs.c.error_code,
                        risk_runs.c.retryable,
                        risk_runs.c.knowledge_truncated,
                        risk_runs.c.processing_duration_ms,
                        risk_runs.c.created_at,
                        comb_col,
                        factor_cnt_col,
                        point_cnt_col,
                        ref_cnt_col,
                    )
                    .order_by(risk_runs.c.created_at.desc())
                    .limit(capped)
                ).mappings().all()
                items = [_serialize_projected_risk_summary(row) for row in rows]
                return {'connected': True, 'items': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'detail': f'读取风险解读记录失败（{type(exc).__name__}）'}

    def get_risk_run_detail(self, run_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            if not self._has_table(conn, risk_runs.name):
                return None
            row = conn.execute(select(risk_runs).where(risk_runs.c.run_id == run_id)).mappings().one_or_none()
            if row is None:
                return None
            return _serialize_db_risk_run(row)

    def count_history(
        self,
        *,
        exclude_sop_ids: set[str] | None = None,
        exclude_qa_ids: set[str] | None = None,
        exclude_risk_ids: set[str] | None = None,
        cap: int = 200,
    ) -> dict[str, Any]:
        """Lightweight SQL count of non-archived DB history rows across SOP / QA / Risk."""
        ex_sop = exclude_sop_ids or set()
        ex_qa = exclude_qa_ids or set()
        ex_risk = exclude_risk_ids or set()
        counts = {'sop': 0, 'qa': 0, 'risk': 0, 'connected': True}
        try:
            with self._engine.connect() as conn:
                if (
                    self._has_table(conn, sop_meetings.name)
                    and self._has_table(conn, sop_segments.name)
                    and self._has_table(conn, sop_tasks.name)
                ):
                    stmt = select(func.count()).select_from(sop_meetings)
                    if ex_sop and len(ex_sop) <= 500:
                        stmt = stmt.where(~sop_meetings.c.id.in_(ex_sop))
                    counts['sop'] = min(cap, int(conn.scalar(stmt) or 0))
                if self._has_table(conn, qa_sessions.name) and self._has_table(conn, qa_turns.name):
                    stmt = select(func.count(func.distinct(qa_turns.c.session_id)))
                    if ex_qa and len(ex_qa) <= 500:
                        stmt = stmt.where(~qa_turns.c.session_id.in_(ex_qa))
                    counts['qa'] = min(cap, int(conn.scalar(stmt) or 0))
                if self._has_table(conn, risk_runs.name):
                    stmt = select(func.count()).select_from(risk_runs)
                    if ex_risk and len(ex_risk) <= 500:
                        stmt = stmt.where(~risk_runs.c.run_id.in_(ex_risk))
                    counts['risk'] = min(cap, int(conn.scalar(stmt) or 0))
            return counts
        except SQLAlchemyError as exc:
            return {'sop': 0, 'qa': 0, 'risk': 0, 'connected': False, 'detail': f'统计数据库记录失败（{type(exc).__name__}）'}


def _resolve_dialect(dialect: str | bool | None) -> str:
    if isinstance(dialect, bool):
        return 'sqlite' if dialect else 'mysql'
    return str(dialect or 'mysql').lower()


def _build_chunk_search_where(
    document_id: str,
    version_str: str,
    ver_num: int,
    query_text: str,
    *,
    dialect: str,
):
    like_pat = '%' + query_text.replace('/', '//').replace('%', '/%').replace('_', '/_') + '%'
    if _resolve_dialect(dialect) == 'sqlite':
        chunk_id_expr = literal(f'{document_id}/{version_str}/') + cast(chunks.c.position + 1, String)
    else:
        chunk_id_expr = func.concat(
            literal(f'{document_id}/{version_str}/'),
            cast(chunks.c.position + 1, String(32)),
        )
    return (
        (chunks.c.document_id == document_id)
        & (chunks.c.version == ver_num)
        & or_(
            func.lower(chunks.c.quote).like(like_pat, escape='/'),
            func.lower(cast(chunks.c.locator, Text)).like(like_pat, escape='/'),
            func.lower(chunk_id_expr).like(like_pat, escape='/'),
        )
    )


def _sop_task_result_projection_cols(dialect: str | bool) -> list[Any]:
    """SQL JSON projections for stage task coverage counts without fetching full minutes/citations JSON."""
    resolved = _resolve_dialect(dialect)
    if resolved == 'sqlite':
        r = sop_tasks.c.result
        return [
            case((func.json_type(r) == 'object', 1), else_=0).label('has_result_obj'),
            func.coalesce(
                func.json_extract(r, '$.final_sop_coverage.covered_rule_count'),
                func.json_extract(r, '$.sop_coverage.covered_rule_count'),
                func.json_extract(r, '$.sop_review.covered_rule_count'),
                func.json_extract(r, '$.covered_rule_count'),
            ).label('cov_covered'),
            func.coalesce(
                func.json_extract(r, '$.final_sop_coverage.total_rule_count'),
                func.json_extract(r, '$.sop_coverage.total_rule_count'),
                func.json_extract(r, '$.sop_review.total_rule_count'),
                func.json_extract(r, '$.total_rule_count'),
            ).label('cov_total'),
            case(
                (
                    func.coalesce(
                        func.json_extract(r, '$.final_sop_coverage.total_rule_count'),
                        func.json_extract(r, '$.sop_coverage.total_rule_count'),
                        func.json_extract(r, '$.sop_review.total_rule_count'),
                        func.json_extract(r, '$.total_rule_count'),
                    ).is_(None),
                    r,
                ),
                else_=None,
            ).label('fallback_result'),
        ]

    if resolved == 'mysql':
        return [
            literal_column(
                "CASE WHEN sop_v07_tasks.result IS NOT NULL "
                "AND JSON_TYPE(sop_v07_tasks.result) = 'OBJECT' "
                "AND JSON_LENGTH(sop_v07_tasks.result) > 0 THEN 1 ELSE 0 END"
            ).label('has_result_obj'),
            literal_column(
                "COALESCE("
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.final_sop_coverage.covered_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.sop_coverage.covered_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.sop_review.covered_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.covered_rule_count')), 'null')"
                ")"
            ).label('cov_covered'),
            literal_column(
                "COALESCE("
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.final_sop_coverage.total_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.sop_coverage.total_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.sop_review.total_rule_count')), 'null'), "
                "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(sop_v07_tasks.result, '$.total_rule_count')), 'null')"
                ")"
            ).label('cov_total'),
            literal_column("NULL").label('fallback_result'),
        ]

    # PostgreSQL JSONB projections using literal_column(...).label(...) so SQLAlchemy registers
    # every column on subquery.c (outer SELECT over ranked_sq preserves all projected columns).
    return [
        literal_column(
            "CASE WHEN sop_v07_tasks.result IS NOT NULL "
            "AND jsonb_typeof(sop_v07_tasks.result::jsonb) = 'object' "
            "AND sop_v07_tasks.result::jsonb <> '{}'::jsonb THEN 1 ELSE 0 END"
        ).label('has_result_obj'),
        literal_column(
            "COALESCE("
            "sop_v07_tasks.result::jsonb -> 'final_sop_coverage' ->> 'covered_rule_count', "
            "sop_v07_tasks.result::jsonb -> 'sop_coverage' ->> 'covered_rule_count', "
            "sop_v07_tasks.result::jsonb -> 'sop_review' ->> 'covered_rule_count', "
            "sop_v07_tasks.result::jsonb ->> 'covered_rule_count'"
            ")"
        ).label('cov_covered'),
        literal_column(
            "COALESCE("
            "sop_v07_tasks.result::jsonb -> 'final_sop_coverage' ->> 'total_rule_count', "
            "sop_v07_tasks.result::jsonb -> 'sop_coverage' ->> 'total_rule_count', "
            "sop_v07_tasks.result::jsonb -> 'sop_review' ->> 'total_rule_count', "
            "sop_v07_tasks.result::jsonb ->> 'total_rule_count'"
            ")"
        ).label('cov_total'),
        literal_column("NULL").label('fallback_result'),
    ]


def _build_sop_stage_query(
    meeting_ids: list[str],
    *,
    dialect: str | None = None,
    is_sqlite: bool = False,
):
    resolved = _resolve_dialect(dialect if dialect is not None else is_sqlite)
    stage_priority = case(
        ((sop_tasks.c.kind == 'supplement_review') & (sop_tasks.c.phase_final != 0), 1),
        else_=0,
    )
    succeeded_priority = case((sop_tasks.c.status == 'succeeded', 1), else_=0)
    rn_col = (
        func.row_number()
        .over(
            partition_by=(sop_tasks.c.meeting_id, sop_tasks.c.kind),
            order_by=(
                stage_priority.desc(),
                succeeded_priority.desc(),
                sop_tasks.c.position.desc(),
            ),
        )
        .label('rn')
    )
    ranked_sq = (
        select(
            sop_tasks.c.id,
            sop_tasks.c.meeting_id,
            sop_tasks.c.kind,
            sop_tasks.c.status,
            sop_tasks.c.created_at,
            sop_tasks.c.started_at,
            sop_tasks.c.ended_at,
            sop_tasks.c.error_code,
            sop_tasks.c.retryable,
            *_sop_task_result_projection_cols(resolved),
            rn_col,
        )
        .where(
            sop_tasks.c.meeting_id.in_(meeting_ids),
            sop_tasks.c.kind.in_(_STAGE_KINDS),
        )
        .subquery()
    )
    return select(ranked_sq).where(ranked_sq.c.rn == 1)


def _build_qa_edge_turns_query(
    top_sids: list[str],
    *,
    dialect: str | None = None,
    is_sqlite: bool = False,
):
    resolved = _resolve_dialect(dialect if dialect is not None else is_sqlite)
    rn_asc = (
        func.row_number()
        .over(
            partition_by=qa_turns.c.session_id,
            order_by=(qa_turns.c.created_at.asc(), qa_turns.c.position.asc()),
        )
        .label('rn_asc')
    )
    rn_desc = (
        func.row_number()
        .over(
            partition_by=qa_turns.c.session_id,
            order_by=(qa_turns.c.created_at.desc(), qa_turns.c.position.desc()),
        )
        .label('rn_desc')
    )
    done_status_col, done_sources_col = _qa_turn_done_projection_cols(resolved)
    ranked_turns = (
        select(
            qa_turns.c.session_id,
            qa_turns.c.question,
            qa_turns.c.status,
            done_status_col,
            rn_asc,
            rn_desc,
        )
        .where(qa_turns.c.session_id.in_(top_sids))
        .subquery()
    )
    edge_stmt = select(ranked_turns).where((ranked_turns.c.rn_asc == 1) | (ranked_turns.c.rn_desc == 1))
    return edge_stmt, done_sources_col


def _serialize_projected_stage_task(row: Any) -> dict[str, Any]:
    started_at = row['started_at']
    ended_at = row['ended_at']
    duration_ms: int | None = None
    if (
        isinstance(started_at, (int, float))
        and not isinstance(started_at, bool)
        and isinstance(ended_at, (int, float))
        and not isinstance(ended_at, bool)
    ):
        duration_ms = max(0, round((float(ended_at) - float(started_at)) * 1000))

    cov_covered = row['cov_covered']
    cov_total = row['cov_total']
    result_summary: dict[str, Any] | None = None
    if cov_covered is not None and cov_total is not None:
        try:
            cov_obj = {
                'covered_rule_count': int(cov_covered),
                'total_rule_count': int(cov_total),
            }
            if row['kind'] == 'minutes_generate':
                result_summary = {'final_sop_coverage': cov_obj}
            else:
                result_summary = cov_obj
        except (TypeError, ValueError):
            result_summary = None
    elif isinstance(row['fallback_result'], dict):
        result_summary = row['fallback_result']
    elif row['has_result_obj']:
        result_summary = {'_present': True}

    task_dict: dict[str, Any] = {
        'task_id': row['id'],
        'kind': row['kind'],
        'status': row['status'],
        'processing_duration_ms': duration_ms,
        'created_at': format_utc_iso(row['created_at']),
        'started_at': format_utc_iso(started_at),
        'ended_at': format_utc_iso(ended_at),
        'result': result_summary,
    }
    if row.get('error_code'):
        task_dict['error_code'] = row['error_code']
    if row.get('retryable') is not None:
        task_dict['retryable'] = bool(row['retryable'])
    return task_dict


def _qa_turn_done_projection_cols(dialect: str | bool) -> tuple[Any, Any]:
    """SQL JSON projections for QA turn done status & source count without transferring `events`."""
    resolved = _resolve_dialect(dialect)
    if resolved == 'sqlite':
        ev = qa_turns.c.events
        done_status = case(
            (
                (func.json_type(ev) == 'array') & (func.json_extract(ev, '$[#-1][0]') == 'done'),
                func.json_extract(ev, '$[#-1][1].status'),
            ),
            else_=None,
        ).label('done_status')
        done_sources = case(
            (
                (func.json_type(ev) == 'array')
                & (func.json_extract(ev, '$[#-1][0]') == 'done')
                & (func.json_type(ev, '$[#-1][1].sources') == 'array'),
                func.json_array_length(ev, '$[#-1][1].sources'),
            ),
            else_=0,
        ).label('done_sources')
        return done_status, done_sources

    if resolved == 'mysql':
        done_status = literal_column(
            "CASE WHEN qa_turns.events IS NOT NULL "
            "AND JSON_TYPE(qa_turns.events) = 'ARRAY' "
            "AND JSON_LENGTH(qa_turns.events) > 0 "
            "THEN CASE WHEN JSON_UNQUOTE(JSON_EXTRACT(qa_turns.events, CONCAT('$[', JSON_LENGTH(qa_turns.events) - 1, '][0]'))) = 'done' "
            "THEN NULLIF(JSON_UNQUOTE(JSON_EXTRACT(qa_turns.events, CONCAT('$[', JSON_LENGTH(qa_turns.events) - 1, '][1].status'))), 'null') "
            "ELSE NULL END "
            "ELSE NULL END"
        ).label('done_status')
        done_sources = literal_column(
            "CASE WHEN qa_turns.events IS NOT NULL "
            "AND JSON_TYPE(qa_turns.events) = 'ARRAY' "
            "AND JSON_LENGTH(qa_turns.events) > 0 "
            "THEN CASE WHEN JSON_UNQUOTE(JSON_EXTRACT(qa_turns.events, CONCAT('$[', JSON_LENGTH(qa_turns.events) - 1, '][0]'))) = 'done' "
            "AND JSON_TYPE(JSON_EXTRACT(qa_turns.events, CONCAT('$[', JSON_LENGTH(qa_turns.events) - 1, '][1].sources'))) = 'ARRAY' "
            "THEN JSON_LENGTH(JSON_EXTRACT(qa_turns.events, CONCAT('$[', JSON_LENGTH(qa_turns.events) - 1, '][1].sources'))) "
            "ELSE 0 END "
            "ELSE 0 END"
        )
        return done_status, done_sources

    done_status = literal_column(
        "CASE WHEN qa_turns.events IS NOT NULL "
        "AND jsonb_typeof(qa_turns.events::jsonb) = 'array' "
        "AND jsonb_array_length(qa_turns.events::jsonb) > 0 "
        "AND (qa_turns.events::jsonb -> -1 ->> 0) = 'done' "
        "THEN qa_turns.events::jsonb -> -1 -> 1 ->> 'status' ELSE NULL END"
    ).label('done_status')
    done_sources = literal_column(
        "CASE WHEN qa_turns.events IS NOT NULL "
        "AND jsonb_typeof(qa_turns.events::jsonb) = 'array' "
        "AND jsonb_array_length(qa_turns.events::jsonb) > 0 "
        "AND (qa_turns.events::jsonb -> -1 ->> 0) = 'done' "
        "AND jsonb_typeof(qa_turns.events::jsonb -> -1 -> 1 -> 'sources') = 'array' "
        "THEN jsonb_array_length(qa_turns.events::jsonb -> -1 -> 1 -> 'sources') ELSE 0 END"
    )
    return done_status, done_sources


def _risk_summary_projection_cols(dialect: str | bool) -> tuple[Any, Any, Any, Any]:
    """SQL JSON projections for risk run list summaries without transferring 256KB request/response payloads."""
    resolved = _resolve_dialect(dialect)
    if resolved == 'sqlite':
        req = risk_runs.c.request_payload
        resp = risk_runs.c.response_payload
        comb = func.json_extract(req, '$.rule.combination_logic').label('combination_logic')
        factor_cnt = case(
            (func.json_type(req, '$.factors') == 'array', func.json_array_length(req, '$.factors')),
            else_=0,
        ).label('factor_count')
        point_cnt = case(
            (func.json_type(resp, '$.briefing_points') == 'array', func.json_array_length(resp, '$.briefing_points')),
            else_=0,
        ).label('point_count')
        ref_cnt = case(
            (func.json_type(resp, '$.references') == 'array', func.json_array_length(resp, '$.references')),
            else_=0,
        ).label('reference_count')
        return comb, factor_cnt, point_cnt, ref_cnt

    if resolved == 'mysql':
        comb = literal_column(
            "CASE WHEN risk_interpretation_runs.request_payload IS NOT NULL "
            "AND JSON_TYPE(risk_interpretation_runs.request_payload) = 'OBJECT' "
            "THEN NULLIF(JSON_UNQUOTE(JSON_EXTRACT(risk_interpretation_runs.request_payload, '$.rule.combination_logic')), 'null') "
            "ELSE NULL END"
        ).label('combination_logic')
        factor_cnt = literal_column(
            "CASE WHEN risk_interpretation_runs.request_payload IS NOT NULL "
            "AND JSON_TYPE(JSON_EXTRACT(risk_interpretation_runs.request_payload, '$.factors')) = 'ARRAY' "
            "THEN JSON_LENGTH(JSON_EXTRACT(risk_interpretation_runs.request_payload, '$.factors')) "
            "ELSE 0 END"
        ).label('factor_count')
        point_cnt = literal_column(
            "CASE WHEN risk_interpretation_runs.response_payload IS NOT NULL "
            "AND JSON_TYPE(JSON_EXTRACT(risk_interpretation_runs.response_payload, '$.briefing_points')) = 'ARRAY' "
            "THEN JSON_LENGTH(JSON_EXTRACT(risk_interpretation_runs.response_payload, '$.briefing_points')) "
            "ELSE 0 END"
        ).label('point_count')
        ref_cnt = literal_column(
            "CASE WHEN risk_interpretation_runs.response_payload IS NOT NULL "
            "AND JSON_TYPE(JSON_EXTRACT(risk_interpretation_runs.response_payload, '$.references')) = 'ARRAY' "
            "THEN JSON_LENGTH(JSON_EXTRACT(risk_interpretation_runs.response_payload, '$.references')) "
            "ELSE 0 END"
        ).label('reference_count')
        return comb, factor_cnt, point_cnt, ref_cnt

    comb = literal_column(
        "CASE WHEN risk_interpretation_runs.request_payload IS NOT NULL "
        "AND jsonb_typeof(risk_interpretation_runs.request_payload::jsonb) = 'object' "
        "THEN risk_interpretation_runs.request_payload::jsonb -> 'rule' ->> 'combination_logic' "
        "ELSE NULL END"
    ).label('combination_logic')
    factor_cnt = literal_column(
        "CASE WHEN risk_interpretation_runs.request_payload IS NOT NULL "
        "AND jsonb_typeof(risk_interpretation_runs.request_payload::jsonb -> 'factors') = 'array' "
        "THEN jsonb_array_length(risk_interpretation_runs.request_payload::jsonb -> 'factors') "
        "ELSE 0 END"
    ).label('factor_count')
    point_cnt = literal_column(
        "CASE WHEN risk_interpretation_runs.response_payload IS NOT NULL "
        "AND jsonb_typeof(risk_interpretation_runs.response_payload::jsonb -> 'briefing_points') = 'array' "
        "THEN jsonb_array_length(risk_interpretation_runs.response_payload::jsonb -> 'briefing_points') "
        "ELSE 0 END"
    ).label('point_count')
    ref_cnt = literal_column(
        "CASE WHEN risk_interpretation_runs.response_payload IS NOT NULL "
        "AND jsonb_typeof(risk_interpretation_runs.response_payload::jsonb -> 'references') = 'array' "
        "THEN jsonb_array_length(risk_interpretation_runs.response_payload::jsonb -> 'references') "
        "ELSE 0 END"
    ).label('reference_count')
    return comb, factor_cnt, point_cnt, ref_cnt


def _serialize_projected_risk_summary(row: Any) -> dict[str, Any]:
    created_iso = format_utc_iso(row['created_at'])
    rule_name = str(row['rule_name'] or '')
    rule_id = str(row['rule_id'] or '')
    flight_no = str(row['flight_no'] or '')
    label = rule_name or rule_id or 'AI 风险解读'
    title = f'{flight_no} · {label}' if flight_no else label
    return {
        'module': 'risk',
        'record_id': f"db:{row['run_id']}",
        'run_id': str(row['run_id']),
        'request_id': str(row['request_id']),
        'source': 'db',
        'pinned': False,
        'title': title,
        'notes': '',
        'rule_id': rule_id,
        'rule_name': rule_name,
        'combination_logic': row['combination_logic'],
        'flight_no': flight_no,
        'flight_date': str(row['flight_date'] or ''),
        'factor_count': int(row['factor_count'] or 0),
        'status': str(row['status'] or 'failed'),
        'http_status': int(row['http_status'] or 0),
        'error_code': row['error_code'],
        'retryable': row['retryable'],
        'knowledge_truncated': bool(row['knowledge_truncated']),
        'processing_duration_ms': row['processing_duration_ms'],
        'point_count': int(row['point_count'] or 0),
        'reference_count': int(row['reference_count'] or 0),
        'updated_at': created_iso,
    }


def _extract_db_meeting_info(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        return normalize_meeting_info({})
    merged: dict[str, Any] = {}
    ops = state.get('operations')
    if isinstance(ops, dict):
        minutes_op = ops.get('minutes_generate')
        if isinstance(minutes_op, dict) and isinstance(minutes_op.get('params'), dict):
            for key, val in minutes_op['params'].items():
                if key != 'supplement_used':
                    merged[key] = val
    raw_info = state.get('meeting_info')
    if isinstance(raw_info, dict):
        merged.update(raw_info)
    return normalize_meeting_info(merged)


def _serialize_db_task(row: Any) -> dict[str, Any]:
    started_at = row['started_at']
    ended_at = row['ended_at']
    duration_ms: int | None = None
    if (
        isinstance(started_at, (int, float))
        and not isinstance(started_at, bool)
        and isinstance(ended_at, (int, float))
        and not isinstance(ended_at, bool)
    ):
        duration_ms = max(0, round((float(ended_at) - float(started_at)) * 1000))
    task_dict: dict[str, Any] = {
        'task_id': row['id'],
        'kind': row['kind'],
        'status': row['status'],
        'processing_duration_ms': duration_ms,
        'created_at': format_utc_iso(row['created_at']),
        'started_at': format_utc_iso(started_at),
        'ended_at': format_utc_iso(ended_at),
        'result': row['result'] if isinstance(row['result'], dict) else row['result'],
    }
    if row.get('error_code'):
        task_dict['error_code'] = row['error_code']
    if row.get('retryable') is not None:
        task_dict['retryable'] = bool(row['retryable'])
    return task_dict


def _pick_stage_tasks(rows: list[Any]) -> tuple[dict[str, dict[str, Any] | None], float | None, float | None]:
    selected: dict[str, dict[str, Any] | None] = {
        'main_final': None,
        'supplement_final': None,
        'minutes_generate': None,
    }
    buckets: dict[str, list[Any]] = {k: [] for k in selected}
    timestamps: list[float] = []

    for row in rows:
        for col in ('created_at', 'started_at', 'ended_at'):
            val = row[col]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                timestamps.append(float(val))
        stage = _KIND_TO_STAGE.get(row['kind'])
        if stage is not None:
            buckets[stage].append(row)

    for stage, stage_rows in buckets.items():
        if not stage_rows:
            continue
        pool = stage_rows
        if stage == 'supplement_final':
            final_rows = [r for r in stage_rows if r['phase_final']]
            if final_rows:
                pool = final_rows
        succeeded_rows = [r for r in pool if r['status'] == 'succeeded']
        chosen = succeeded_rows[-1] if succeeded_rows else pool[-1]
        selected[stage] = _serialize_db_task(chosen)

    min_ts = min(timestamps) if timestamps else None
    max_ts = max(timestamps) if timestamps else None
    return selected, min_ts, max_ts


def _serialize_db_qa_turn(row: Any) -> dict[str, Any]:
    raw_question = row['question']
    question = raw_question if isinstance(raw_question, str) else str(raw_question or '')
    events = row['events'] if isinstance(row['events'], list) else []
    done_data: dict[str, Any] = {}
    for ev in reversed(events):
        if isinstance(ev, (list, tuple)) and len(ev) == 2 and ev[0] == 'done' and isinstance(ev[1], dict):
            done_data = ev[1]
            break
    status = str(done_data.get('status') or row['status'] or 'pending')
    answer = str(done_data.get('answer') or '')
    sources = done_data.get('sources') if isinstance(done_data.get('sources'), list) else []
    uncovered = done_data.get('uncovered') if isinstance(done_data.get('uncovered'), list) else []
    error = done_data.get('error') if isinstance(done_data.get('error'), dict) else None
    return {
        'request_id': str(row['request_id']),
        'question': question,
        'status': status,
        'answer': answer,
        'sources': sources,
        'uncovered': uncovered,
        'error': error,
        'latency_ms': None,
        'created_at': format_utc_iso(row['created_at']),
    }


def _serialize_db_risk_run(row: Any) -> dict[str, Any]:
    created_iso = format_utc_iso(row['created_at'])
    rule_name = str(row['rule_name'] or '')
    rule_id = str(row['rule_id'] or '')
    flight_no = str(row['flight_no'] or '')
    label = rule_name or rule_id or 'AI 风险解读'
    title = f'{flight_no} · {label}' if flight_no else label
    return {
        'schema_version': 1,
        'module': 'risk',
        'record_id': f"db:{row['run_id']}",
        'source': 'db',
        'pinned': False,
        'title': title,
        'notes': '',
        'created_at': created_iso,
        'updated_at': created_iso,
        'run_id': str(row['run_id']),
        'request_id': str(row['request_id']),
        'rule_id': rule_id,
        'rule_name': rule_name,
        'flight_no': flight_no,
        'flight_date': str(row['flight_date'] or ''),
        'status': str(row['status'] or 'failed'),
        'http_status': int(row['http_status'] or 0),
        'error_code': row['error_code'],
        'retryable': row['retryable'],
        'knowledge_truncated': bool(row['knowledge_truncated']),
        'processing_duration_ms': row['processing_duration_ms'],
        'request_payload': row['request_payload'] if isinstance(row['request_payload'], dict) else {},
        'response_payload': row['response_payload'] if isinstance(row['response_payload'], dict) else None,
    }
