"""Read-only SQLAlchemy inspection for QA documents, chunks, and FAQs."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from typing import Any

from sqlalchemy import case, create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from preflight_ai.platform import qa_sync_ledger as ledger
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

_VERSION_RE = re.compile(r'^v([1-9][0-9]{0,8})$')
_PG_READONLY_OPT = '-cdefault_transaction_read_only=on'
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
    """Create a strictly read-only SQLAlchemy engine for PostgreSQL or file-backed SQLite."""
    raw = (database_url or '').strip()
    if not raw:
        raise ValueError('database URL is empty')
    if raw.startswith('postgres://'):
        raw = 'postgresql+psycopg://' + raw[len('postgres://') :]
    elif raw.startswith('postgresql://'):
        raw = 'postgresql+psycopg://' + raw[len('postgresql://') :]

    try:
        url = make_url(raw)
    except ArgumentError as exc:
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
        return create_engine(
            clean_url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={'options': options, 'connect_timeout': 3},
            isolation_level='REPEATABLE READ',
        )

    raise ValueError(f'unsupported database backend: {backend}')


class DatabaseReader:
    """Read-only QA database inspector supporting PostgreSQL and SQLite."""

    def __init__(self, database_url: str):
        self._engine = build_readonly_engine(database_url)
        self._is_sqlite = self._engine.dialect.name == 'sqlite'

    def close(self) -> None:
        self._engine.dispose()

    def check_health(self) -> dict[str, Any]:
        try:
            with self._engine.connect() as conn:
                conn.execute(text('SELECT 1'))
            return {'ok': True, 'detail': 'ok'}
        except SQLAlchemyError as exc:
            return {'ok': False, 'detail': f'数据库连接失败（{type(exc).__name__}）'}

    def list_documents(self) -> dict[str, Any]:
        try:
            with self._engine.connect() as conn:
                inspector = inspect(conn)
                if not (
                    inspector.has_table(documents.name)
                    and inspector.has_table(versions.name)
                    and inspector.has_table(chunks.name)
                ):
                    return {'connected': True, 'documents': [], 'detail': 'QA 知识库表尚未初始化'}

                has_heads = inspector.has_table(ledger.heads.name)
                chunk_stats = (
                    select(
                        chunks.c.document_id.label('doc_id'),
                        chunks.c.version.label('ver'),
                        func.count().label('chunk_count'),
                        func.max(func.length(chunks.c.quote)).label('max_chunk_chars'),
                        func.sum(case((func.length(chunks.c.quote) > 1000, 1), else_=0)).label('over_1000'),
                    )
                    .group_by(chunks.c.document_id, chunks.c.version)
                    .subquery()
                )

                join_expr = documents.join(
                    versions,
                    (versions.c.document_id == documents.c.document_id)
                    & (versions.c.version == documents.c.latest_version),
                ).outerjoin(
                    chunk_stats,
                    (chunk_stats.c.doc_id == versions.c.document_id)
                    & (chunk_stats.c.ver == versions.c.version),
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
                    chunk_stats.c.chunk_count,
                    chunk_stats.c.max_chunk_chars,
                    chunk_stats.c.over_1000,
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
                items: list[dict[str, Any]] = []
                for row in rows:
                    body = row['body'] if isinstance(row['body'], dict) else {}
                    file_name = body.get('file_name') or row['display_name'] or row['document_id']
                    display_name = row['display_name'] or file_name
                    op_ver = row.get('operation_version') if has_heads else None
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
                            'chunk_count': int(row['chunk_count'] or 0),
                            'max_chunk_chars': int(row['max_chunk_chars'] or 0),
                            'over_1000': int(row['over_1000'] or 0),
                            'updated_at': _format_ts(row['queued_at']),
                        }
                    )
                return {'connected': True, 'documents': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'documents': [], 'detail': f'读取文档库失败（{type(exc).__name__}）'}

    def list_chunks(
        self,
        document_id: str,
        version: str | None = None,
        *,
        page: int = 1,
        page_size: int = 20,
        q: str = '',
    ) -> dict[str, Any] | None:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        query_text = (q or '').strip().casefold()

        try:
            with self._engine.connect() as conn:
                if self._is_sqlite:
                    conn.exec_driver_sql('BEGIN')
                inspector = inspect(conn)
                if not (inspector.has_table(documents.name) and inspector.has_table(chunks.name)):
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
                stats = conn.execute(
                    select(
                        func.count().label('total'),
                        func.max(func.length(chunks.c.quote)).label('max_chars'),
                        func.sum(case((func.length(chunks.c.quote) > 1000, 1), else_=0)).label('over_1000'),
                    ).where(chunks.c.document_id == document_id, chunks.c.version == ver_num)
                ).mappings().one()

                total = int(stats['total'] or 0)
                max_chars = int(stats['max_chars'] or 0)
                over_1000 = int(stats['over_1000'] or 0)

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
                    all_rows = conn.execute(
                        select(chunks.c.position, chunks.c.quote, chunks.c.locator)
                        .where(chunks.c.document_id == document_id, chunks.c.version == ver_num)
                        .order_by(chunks.c.position.asc())
                    ).all()
                    matched: list[dict[str, Any]] = []
                    for row in all_rows:
                        locator = row.locator if isinstance(row.locator, dict) else {}
                        chunk_id = f'{document_id}/{version_str}/{row.position + 1}'
                        haystack = ' '.join(
                            str(part)
                            for part in (
                                chunk_id,
                                row.quote,
                                locator.get('section', ''),
                                locator.get('clause', ''),
                                locator.get('page', ''),
                            )
                            if part is not None
                        ).casefold()
                        if query_text in haystack:
                            matched.append(
                                {
                                    'chunk_id': chunk_id,
                                    'position': row.position,
                                    'quote': row.quote,
                                    'char_len': len(row.quote),
                                    'locator': locator,
                                }
                            )
                    filtered_total = len(matched)
                    start = (page - 1) * page_size
                    items = matched[start : start + page_size]

                return {
                    'connected': True,
                    'document_id': document_id,
                    'version': version_str,
                    'items': items,
                    'total': total,
                    'filtered_total': filtered_total,
                    'max_chars': max_chars,
                    'over_1000': over_1000,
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
                'over_1000': 0,
                'page': page,
                'page_size': page_size,
                'detail': f'读取切片失败（{type(exc).__name__}）',
            }

    def list_faqs(self) -> dict[str, Any]:
        try:
            with self._engine.connect() as conn:
                inspector = inspect(conn)
                has_current = inspector.has_table(faq_current.name)
                has_heads = inspector.has_table(ledger.heads.name)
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

                if not items and inspector.has_table(faq_head.name) and inspector.has_table(faq_snapshots.name):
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
                inspector = inspect(conn)
                if not (
                    inspector.has_table(sop_meetings.name)
                    and inspector.has_table(sop_segments.name)
                    and inspector.has_table(sop_tasks.name)
                ):
                    return {'connected': True, 'items': [], 'detail': 'SOP 会议表尚未初始化'}

                seg_agg = (
                    select(
                        sop_segments.c.meeting_id.label('meeting_id'),
                        func.max(sop_segments.c.received_at).label('seg_max_ts'),
                    )
                    .group_by(sop_segments.c.meeting_id)
                    .subquery()
                )
                task_agg = (
                    select(
                        sop_tasks.c.meeting_id.label('meeting_id'),
                        func.max(
                            func.coalesce(sop_tasks.c.ended_at, sop_tasks.c.started_at, sop_tasks.c.created_at)
                        ).label('task_max_ts'),
                    )
                    .group_by(sop_tasks.c.meeting_id)
                    .subquery()
                )
                t_ts = func.coalesce(task_agg.c.task_max_ts, 0.0)
                s_ts = func.coalesce(seg_agg.c.seg_max_ts, 0.0)
                sort_ts = case((t_ts >= s_ts, t_ts), else_=s_ts)

                meeting_rows = conn.execute(
                    select(sop_meetings.c.id, sop_meetings.c.state)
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

                tasks_by_meeting: dict[str, list[Any]] = {}
                task_rows = conn.execute(
                    select(
                        sop_tasks.c.id,
                        sop_tasks.c.meeting_id,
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
                    .where(sop_tasks.c.meeting_id.in_(meeting_ids))
                    .order_by(sop_tasks.c.meeting_id.asc(), sop_tasks.c.position.asc())
                ).mappings().all()
                for row in task_rows:
                    tasks_by_meeting.setdefault(row['meeting_id'], []).append(row)

                items: list[dict[str, Any]] = []
                for row in meeting_rows:
                    mid = row['id']
                    info = _extract_db_meeting_info(row['state'])
                    counts = seg_counts.get(mid, {})
                    selected_tasks, _, max_task_ts = _pick_stage_tasks(tasks_by_meeting.get(mid, []))
                    all_ts = list(seg_bounds.get(mid, []))
                    if max_task_ts is not None:
                        all_ts.append(max_task_ts)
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
            inspector = inspect(conn)
            if not (
                inspector.has_table(sop_meetings.name)
                and inspector.has_table(sop_segments.name)
                and inspector.has_table(sop_tasks.name)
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
                inspector = inspect(conn)
                if not (inspector.has_table(qa_sessions.name) and inspector.has_table(qa_turns.name)):
                    return {'connected': True, 'items': [], 'detail': 'QA 会话表尚未初始化'}

                rows = conn.execute(
                    select(
                        qa_turns.c.session_id,
                        qa_turns.c.request_id,
                        qa_turns.c.question,
                        qa_turns.c.position,
                        qa_turns.c.status,
                        qa_turns.c.created_at,
                        qa_turns.c.events,
                    ).order_by(qa_turns.c.created_at.asc(), qa_turns.c.position.asc())
                ).mappings().all()

                grouped: dict[str, list[dict[str, Any]]] = {}
                max_ts: dict[str, float] = {}
                min_ts: dict[str, float] = {}
                for row in rows:
                    sid = str(row['session_id'])
                    ts = float(row['created_at']) if isinstance(row['created_at'], (int, float)) else 0.0
                    max_ts[sid] = max(max_ts.get(sid, 0.0), ts)
                    min_ts[sid] = min(min_ts.get(sid, ts), ts) if sid in min_ts else ts
                    grouped.setdefault(sid, []).append(_serialize_db_qa_turn(row))

                ordered_sids = sorted(grouped.keys(), key=lambda s: max_ts.get(s, 0.0), reverse=True)[:capped]
                items: list[dict[str, Any]] = []
                for sid in ordered_sids:
                    turns = grouped[sid]
                    snap = {
                        'schema_version': 1,
                        'module': 'qa',
                        'record_id': f'db:{sid}',
                        'source': 'db',
                        'pinned': False,
                        'title': '',
                        'notes': '',
                        'created_at': format_utc_iso(min_ts.get(sid)),
                        'updated_at': format_utc_iso(max_ts.get(sid)),
                        'session_id': sid,
                        'turns': turns,
                    }
                    items.append(summarize_qa_snapshot(snap))
                return {'connected': True, 'items': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'detail': f'读取 QA 会话历史失败（{type(exc).__name__}）'}

    def get_qa_session_detail(self, session_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            inspector = inspect(conn)
            if not (inspector.has_table(qa_sessions.name) and inspector.has_table(qa_turns.name)):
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
                inspector = inspect(conn)
                if not inspector.has_table(risk_runs.name):
                    return {'connected': True, 'items': [], 'detail': '风险解读留痕表尚未初始化'}
                rows = conn.execute(
                    select(risk_runs).order_by(risk_runs.c.created_at.desc()).limit(capped)
                ).mappings().all()
                items = [summarize_risk_snapshot(_serialize_db_risk_run(row)) for row in rows]
                return {'connected': True, 'items': items}
        except SQLAlchemyError as exc:
            return {'connected': False, 'items': [], 'detail': f'读取风险解读记录失败（{type(exc).__name__}）'}

    def get_risk_run_detail(self, run_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            inspector = inspect(conn)
            if not inspector.has_table(risk_runs.name):
                return None
            row = conn.execute(select(risk_runs).where(risk_runs.c.run_id == run_id)).mappings().one_or_none()
            if row is None:
                return None
            return _serialize_db_risk_run(row)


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
