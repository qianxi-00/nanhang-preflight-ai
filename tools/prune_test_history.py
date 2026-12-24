"""Safe MySQL/PostgreSQL/SQLite pruning utility for test-environment history tables.

Strictly deletes only old test run rows from:
- SOP meetings (`icc_ai_sop_meeting` and its child tables in child-to-parent order)
- QA sessions (`icc_ai_qa_turn` -> `icc_ai_qa_session`; NEVER touches FAQ or document index tables)
- AI risk interpretation runs (`icc_ai_risk_run`)

Defaults to dry-run mode; pass `--apply` to commit deletions in bounded short-transaction batches
while strictly excluding active (`queued`/`running`) SOP meetings and QA sessions.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Iterable, TypeVar

from sqlalchemy import case, create_engine, delete, func, inspect, or_, select
from sqlalchemy.engine import Engine

from preflight_ai.platform.db_compat import is_server_dialect, normalize_database_url, server_engine_kwargs
from preflight_ai.platform.qa_turn_store import sessions as qa_sessions, turns as qa_turns
from preflight_ai.platform.risk_store import risk_runs
from preflight_ai.platform.sop_v07_store import (
    artifacts as sop_artifacts,
    attempts as sop_attempts,
    batches as sop_batches,
    meetings as sop_meetings,
    outbox as sop_outbox,
    segments as sop_segments,
    tasks as sop_tasks,
)

_T = TypeVar('_T')
DEFAULT_BATCH_SIZE = 500
_ACTIVE_STATUSES = ('queued', 'running')


def _chunked(items: list[_T], size: int) -> Iterable[list[_T]]:
    step = max(1, int(size))
    for i in range(0, len(items), step):
        yield items[i : i + step]


def _normalize_db_url(raw: str) -> str:
    return normalize_database_url(raw)


def _add_count(totals: dict[str, int], table_name: str, count: int) -> None:
    if count >= 0:
        totals[table_name] = totals.get(table_name, 0) + count


def prune_history(
    engine: Engine,
    *,
    sop_keep: int | None = None,
    qa_keep: int | None = None,
    risk_keep: int | None = None,
    apply: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Plan or execute FK-safe batched pruning of historical test rows."""
    effective_batch = max(1, min(1000, int(batch_size)))
    report: dict[str, Any] = {'apply': bool(apply), 'sop': None, 'qa': None, 'risk': None}

    with engine.connect() as conn:
        inspector = inspect(conn)
        has_sop_meetings = inspector.has_table(sop_meetings.name)
        has_sop_segments = inspector.has_table(sop_segments.name)
        has_sop_tasks = inspector.has_table(sop_tasks.name)
        has_sop_artifacts = inspector.has_table(sop_artifacts.name)
        has_sop_attempts = inspector.has_table(sop_attempts.name)
        has_sop_outbox = inspector.has_table(sop_outbox.name)
        has_sop_batches = inspector.has_table(sop_batches.name)
        has_qa_sessions = inspector.has_table(qa_sessions.name)
        has_qa_turns = inspector.has_table(qa_turns.name)
        has_risk_runs = inspector.has_table(risk_runs.name)

        sop_plan: tuple[int, list[str], list[str], int] | None = None
        if sop_keep is not None and has_sop_meetings:
            keep_n = max(0, int(sop_keep))
            active_meeting_ids: set[str] = set()
            if has_sop_tasks:
                active_meeting_ids = {
                    str(r[0])
                    for r in conn.execute(
                        select(sop_tasks.c.meeting_id)
                        .where(sop_tasks.c.status.in_(_ACTIVE_STATUSES))
                        .distinct()
                    ).all()
                }

            join_src = sop_meetings
            ts_exprs: list[Any] = []
            if has_sop_segments:
                seg_agg = (
                    select(
                        sop_segments.c.meeting_id.label('meeting_id'),
                        func.max(sop_segments.c.received_at).label('seg_max_ts'),
                    )
                    .group_by(sop_segments.c.meeting_id)
                    .subquery()
                )
                join_src = join_src.outerjoin(seg_agg, seg_agg.c.meeting_id == sop_meetings.c.meeting_code)
                ts_exprs.append(func.coalesce(seg_agg.c.seg_max_ts, 0.0))
            if has_sop_tasks:
                task_max_col = func.coalesce(sop_tasks.c.ended_at, sop_tasks.c.started_at, sop_tasks.c.created_at)
                task_agg = (
                    select(
                        sop_tasks.c.meeting_id.label('meeting_id'),
                        func.max(task_max_col).label('task_max_ts'),
                        func.max(sop_tasks.c.created_at).label('task_created_ts'),
                        func.max(sop_tasks.c.started_at).label('task_started_ts'),
                    )
                    .group_by(sop_tasks.c.meeting_id)
                    .subquery()
                )
                join_src = join_src.outerjoin(task_agg, task_agg.c.meeting_id == sop_meetings.c.meeting_code)
                t_a = func.coalesce(task_agg.c.task_max_ts, 0.0)
                t_b = func.coalesce(task_agg.c.task_created_ts, 0.0)
                t_c = func.coalesce(task_agg.c.task_started_ts, 0.0)
                t_ab = case((t_a >= t_b, t_a), else_=t_b)
                ts_exprs.append(case((t_ab >= t_c, t_ab), else_=t_c))

            if len(ts_exprs) == 2:
                sort_ts = case((ts_exprs[0] >= ts_exprs[1], ts_exprs[0]), else_=ts_exprs[1])
            elif len(ts_exprs) == 1:
                sort_ts = ts_exprs[0]
            else:
                sort_ts = func.coalesce(None, 0.0)

            ordered = [
                str(r[0])
                for r in conn.execute(
                    select(sop_meetings.c.meeting_code)
                    .select_from(join_src)
                    .order_by(sort_ts.desc(), sop_meetings.c.meeting_code.desc())
                ).all()
            ]
            candidate_keep = ordered[:keep_n]
            candidate_drop = ordered[keep_n:]
            skipped_active = sum(1 for mid in candidate_drop if mid in active_meeting_ids)
            keep_ids = candidate_keep + [mid for mid in candidate_drop if mid in active_meeting_ids]
            drop_ids = [mid for mid in candidate_drop if mid not in active_meeting_ids]
            sop_plan = (len(ordered), keep_ids, drop_ids, skipped_active)

        qa_plan: tuple[int, list[str], list[str], int] | None = None
        if qa_keep is not None and has_qa_sessions and has_qa_turns:
            keep_n = max(0, int(qa_keep))
            active_session_ids = {
                str(r[0])
                for r in conn.execute(
                    select(qa_turns.c.session_id)
                    .where(or_(qa_turns.c.status.is_(None), qa_turns.c.status.in_(_ACTIVE_STATUSES)))
                    .distinct()
                ).all()
            }
            turn_agg = (
                select(
                    qa_turns.c.session_id.label('session_id'),
                    func.max(qa_turns.c.created_at).label('max_ts'),
                )
                .group_by(qa_turns.c.session_id)
                .subquery()
            )
            ordered_sids = [
                str(r[0])
                for r in conn.execute(
                    select(qa_sessions.c.session_code)
                    .outerjoin(turn_agg, turn_agg.c.session_id == qa_sessions.c.session_code)
                    .order_by(func.coalesce(turn_agg.c.max_ts, 0.0).desc(), qa_sessions.c.session_code.desc())
                ).all()
            ]
            candidate_keep = ordered_sids[:keep_n]
            candidate_drop = ordered_sids[keep_n:]
            skipped_active = sum(1 for sid in candidate_drop if sid in active_session_ids)
            keep_sids = candidate_keep + [sid for sid in candidate_drop if sid in active_session_ids]
            drop_sids = [sid for sid in candidate_drop if sid not in active_session_ids]
            qa_plan = (len(ordered_sids), keep_sids, drop_sids, skipped_active)

        risk_plan: tuple[int, list[str], list[str]] | None = None
        if risk_keep is not None and has_risk_runs:
            keep_n = max(0, int(risk_keep))
            ordered_runs = [
                str(r[0])
                for r in conn.execute(
                    select(risk_runs.c.run_id).order_by(risk_runs.c.created_at.desc(), risk_runs.c.run_id.desc())
                ).all()
            ]
            risk_plan = (len(ordered_runs), ordered_runs[:keep_n], ordered_runs[keep_n:])

    if sop_keep is not None:
        if sop_plan is None:
            report['sop'] = {'skipped': f'table {sop_meetings.name} not found'}
        else:
            total_before, keep_ids, drop_ids, skipped_active = sop_plan
            deleted_rows: dict[str, int] = {}
            if apply and drop_ids:
                for batch_ids in _chunked(drop_ids, effective_batch):
                    ordered_batch = sorted(batch_ids)
                    with engine.begin() as tx:
                        # Lock parent meeting rows FOR UPDATE in deterministic order before checking active tasks
                        # and deleting children, preventing concurrent ingest() from creating orphan child rows
                        # after physical FK constraints were removed.
                        if is_server_dialect(tx):
                            tx.execute(
                                select(sop_meetings.c.meeting_code)
                                .where(sop_meetings.c.meeting_code.in_(ordered_batch))
                                .order_by(sop_meetings.c.meeting_code)
                                .with_for_update()
                            ).all()
                        # Re-check active meetings inside the batch transaction to prevent TOCTOU races.
                        safe_batch = ordered_batch
                        if has_sop_tasks:
                            now_active = {
                                str(r[0])
                                for r in tx.execute(
                                    select(sop_tasks.c.meeting_id)
                                    .where(
                                        sop_tasks.c.meeting_id.in_(ordered_batch),
                                        sop_tasks.c.status.in_(_ACTIVE_STATUSES),
                                    )
                                    .distinct()
                                ).all()
                            }
                            if now_active:
                                safe_batch = [mid for mid in ordered_batch if mid not in now_active]
                                skipped_active += len(now_active)
                        if not safe_batch:
                            continue

                        drop_task_ids: list[str] = []
                        if has_sop_tasks:
                            drop_task_ids = [
                                str(r[0])
                                for r in tx.execute(
                                    select(sop_tasks.c.task_code).where(sop_tasks.c.meeting_id.in_(safe_batch))
                                ).all()
                            ]
                        if drop_task_ids and has_sop_artifacts:
                            for task_chunk in _chunked(drop_task_ids, effective_batch):
                                _add_count(
                                    deleted_rows,
                                    sop_artifacts.name,
                                    tx.execute(
                                        delete(sop_artifacts).where(sop_artifacts.c.task_id.in_(task_chunk))
                                    ).rowcount,
                                )
                        if drop_task_ids and has_sop_attempts:
                            for task_chunk in _chunked(drop_task_ids, effective_batch):
                                _add_count(
                                    deleted_rows,
                                    sop_attempts.name,
                                    tx.execute(
                                        delete(sop_attempts).where(sop_attempts.c.task_id.in_(task_chunk))
                                    ).rowcount,
                                )
                        if has_sop_outbox:
                            _add_count(
                                deleted_rows,
                                sop_outbox.name,
                                tx.execute(delete(sop_outbox).where(sop_outbox.c.meeting_id.in_(safe_batch))).rowcount,
                            )
                        if has_sop_tasks:
                            _add_count(
                                deleted_rows,
                                sop_tasks.name,
                                tx.execute(delete(sop_tasks).where(sop_tasks.c.meeting_id.in_(safe_batch))).rowcount,
                            )
                        if has_sop_segments:
                            _add_count(
                                deleted_rows,
                                sop_segments.name,
                                tx.execute(
                                    delete(sop_segments).where(sop_segments.c.meeting_id.in_(safe_batch))
                                ).rowcount,
                            )
                        if has_sop_batches:
                            _add_count(
                                deleted_rows,
                                sop_batches.name,
                                tx.execute(
                                    delete(sop_batches).where(sop_batches.c.meeting_id.in_(safe_batch))
                                ).rowcount,
                            )
                        _add_count(
                            deleted_rows,
                            sop_meetings.name,
                            tx.execute(delete(sop_meetings).where(sop_meetings.c.meeting_code.in_(safe_batch))).rowcount,
                        )

            report['sop'] = {
                'before': total_before,
                'keep': len(keep_ids),
                'to_delete': len(drop_ids),
                'skipped_active': skipped_active,
                'deleted_rows': deleted_rows,
            }

    if qa_keep is not None:
        if qa_plan is None:
            report['qa'] = {'skipped': 'qa session tables not found'}
        else:
            total_before, keep_sids, drop_sids, skipped_active = qa_plan
            deleted_qa: dict[str, int] = {}
            if apply and drop_sids:
                for batch_sids in _chunked(drop_sids, effective_batch):
                    ordered_sids = sorted(batch_sids)
                    with engine.begin() as tx:
                        # Lock parent session rows FOR UPDATE before checking active turns and deleting children,
                        # matching TurnStore.submit() lock order to prevent orphan turns without physical FKs.
                        if is_server_dialect(tx):
                            tx.execute(
                                select(qa_sessions.c.session_code)
                                .where(qa_sessions.c.session_code.in_(ordered_sids))
                                .order_by(qa_sessions.c.session_code)
                                .with_for_update()
                            ).all()
                        now_active = {
                            str(r[0])
                            for r in tx.execute(
                                select(qa_turns.c.session_id)
                                .where(
                                    qa_turns.c.session_id.in_(ordered_sids),
                                    or_(qa_turns.c.status.is_(None), qa_turns.c.status.in_(_ACTIVE_STATUSES)),
                                )
                                .distinct()
                            ).all()
                        }
                        safe_batch = [sid for sid in ordered_sids if sid not in now_active]
                        if now_active:
                            skipped_active += len(now_active)
                        if not safe_batch:
                            continue
                        _add_count(
                            deleted_qa,
                            qa_turns.name,
                            tx.execute(delete(qa_turns).where(qa_turns.c.session_id.in_(safe_batch))).rowcount,
                        )
                        _add_count(
                            deleted_qa,
                            qa_sessions.name,
                            tx.execute(delete(qa_sessions).where(qa_sessions.c.session_code.in_(safe_batch))).rowcount,
                        )
            report['qa'] = {
                'before_sessions': total_before,
                'keep_sessions': len(keep_sids),
                'to_delete_sessions': len(drop_sids),
                'skipped_active': skipped_active,
                'deleted_rows': deleted_qa,
            }

    if risk_keep is not None:
        if risk_plan is None:
            report['risk'] = {'skipped': f'table {risk_runs.name} not found'}
        else:
            total_before, keep_runs, drop_runs = risk_plan
            deleted_risk = 0
            if apply and drop_runs:
                for batch_runs in _chunked(drop_runs, effective_batch):
                    with engine.begin() as tx:
                        deleted_risk += tx.execute(
                            delete(risk_runs).where(risk_runs.c.run_id.in_(batch_runs))
                        ).rowcount
            report['risk'] = {
                'before': total_before,
                'keep': len(keep_runs),
                'to_delete': len(drop_runs),
                'deleted_rows': {risk_runs.name: deleted_risk} if apply else {},
            }

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='安全清理测试环境历史运行记录（默认 dry-run）')
    parser.add_argument('--database-url', default=os.environ.get('DATABASE_URL', ''), help='数据库连接串（默认读 DATABASE_URL）')
    parser.add_argument('--sop-keep', type=int, default=None, help='SOP 实时库保留最新 N 条会议')
    parser.add_argument('--qa-keep', type=int, default=None, help='QA 实时库保留最新 N 个会话（不触碰知识库/FAQ）')
    parser.add_argument('--risk-keep', type=int, default=None, help='AI 风险解读留痕表保留最新 N 条记录')
    parser.add_argument('--apply', action='store_true', help='执行实际删除（默认仅 dry-run 预览）')
    args = parser.parse_args(argv)

    db_url = _normalize_db_url(args.database_url)
    if not db_url:
        print('ERROR: 请通过 --database-url 或 DATABASE_URL 提供数据库连接串。', file=sys.stderr)
        return 2
    if args.sop_keep is None and args.qa_keep is None and args.risk_keep is None:
        print('ERROR: 请至少指定 --sop-keep、--qa-keep 或 --risk-keep 之一。', file=sys.stderr)
        return 2

    engine: Engine | None = None
    try:
        engine = create_engine(db_url, **server_engine_kwargs(db_url, pool_size=2, max_overflow=2))
        summary = prune_history(
            engine,
            sop_keep=args.sop_keep,
            qa_keep=args.qa_keep,
            risk_keep=args.risk_keep,
            apply=args.apply,
        )
    except Exception as exc:
        print(
            f'ERROR: 历史清理执行失败（{type(exc).__name__}），请核对数据库连接与权限配置。',
            file=sys.stderr,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
