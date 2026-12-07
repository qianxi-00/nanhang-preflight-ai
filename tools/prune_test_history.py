"""Safe PostgreSQL/SQLite pruning utility for test-environment history tables.

Strictly deletes only old test run rows from:
- SOP meetings (`sop_v07_meetings` and its child tables in FK-safe order)
- QA sessions (`qa_turns` -> `qa_sessions`; NEVER touches FAQ or document index tables)
- AI risk interpretation runs (`risk_interpretation_runs`)

Defaults to dry-run mode; pass `--apply` to commit deletions in a single transaction.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.engine import Engine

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


def _normalize_db_url(raw: str) -> str:
    url = (raw or '').strip()
    if url.startswith('postgres://'):
        return 'postgresql+psycopg://' + url[len('postgres://') :]
    if url.startswith('postgresql://'):
        return 'postgresql+psycopg://' + url[len('postgresql://') :]
    return url


def prune_history(
    engine: Engine,
    *,
    sop_keep: int | None = None,
    qa_keep: int | None = None,
    risk_keep: int | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Plan or execute FK-safe pruning of historical test rows."""
    report: dict[str, Any] = {'apply': bool(apply), 'sop': None, 'qa': None, 'risk': None}

    with engine.begin() as conn:
        inspector = inspect(conn)

        if sop_keep is not None:
            keep_n = max(0, int(sop_keep))
            if inspector.has_table(sop_meetings.name):
                all_ids = [str(r[0]) for r in conn.execute(select(sop_meetings.c.id)).all()]
                latest_ts: dict[str, float] = {mid: 0.0 for mid in all_ids}
                if inspector.has_table(sop_segments.name):
                    for mid, ts in conn.execute(select(sop_segments.c.meeting_id, sop_segments.c.received_at)).all():
                        key = str(mid)
                        if key in latest_ts and isinstance(ts, (int, float)):
                            latest_ts[key] = max(latest_ts[key], float(ts))
                if inspector.has_table(sop_tasks.name):
                    for mid, c_at, s_at, e_at in conn.execute(
                        select(sop_tasks.c.meeting_id, sop_tasks.c.created_at, sop_tasks.c.started_at, sop_tasks.c.ended_at)
                    ).all():
                        key = str(mid)
                        if key in latest_ts:
                            for val in (c_at, s_at, e_at):
                                if isinstance(val, (int, float)):
                                    latest_ts[key] = max(latest_ts[key], float(val))

                ordered = sorted(all_ids, key=lambda m: (latest_ts.get(m, 0.0), m), reverse=True)
                keep_ids = ordered[:keep_n]
                drop_ids = ordered[keep_n:]
                deleted_rows: dict[str, int] = {}

                if apply and drop_ids:
                    drop_task_ids: list[str] = []
                    if inspector.has_table(sop_tasks.name):
                        drop_task_ids = [
                            str(r[0])
                            for r in conn.execute(
                                select(sop_tasks.c.id).where(sop_tasks.c.meeting_id.in_(drop_ids))
                            ).all()
                        ]
                    if drop_task_ids and inspector.has_table(sop_artifacts.name):
                        deleted_rows['sop_v07_artifacts'] = conn.execute(
                            delete(sop_artifacts).where(sop_artifacts.c.task_id.in_(drop_task_ids))
                        ).rowcount
                    if drop_task_ids and inspector.has_table(sop_attempts.name):
                        deleted_rows['sop_v07_attempts'] = conn.execute(
                            delete(sop_attempts).where(sop_attempts.c.task_id.in_(drop_task_ids))
                        ).rowcount
                    if inspector.has_table(sop_outbox.name):
                        deleted_rows['sop_v08_outbox'] = conn.execute(
                            delete(sop_outbox).where(sop_outbox.c.meeting_id.in_(drop_ids))
                        ).rowcount
                    if inspector.has_table(sop_tasks.name):
                        deleted_rows['sop_v07_tasks'] = conn.execute(
                            delete(sop_tasks).where(sop_tasks.c.meeting_id.in_(drop_ids))
                        ).rowcount
                    if inspector.has_table(sop_segments.name):
                        deleted_rows['sop_v07_segments'] = conn.execute(
                            delete(sop_segments).where(sop_segments.c.meeting_id.in_(drop_ids))
                        ).rowcount
                    if inspector.has_table(sop_batches.name):
                        deleted_rows['sop_v07_batches'] = conn.execute(
                            delete(sop_batches).where(sop_batches.c.meeting_id.in_(drop_ids))
                        ).rowcount
                    deleted_rows['sop_v07_meetings'] = conn.execute(
                        delete(sop_meetings).where(sop_meetings.c.id.in_(drop_ids))
                    ).rowcount

                report['sop'] = {
                    'before': len(all_ids),
                    'keep': len(keep_ids),
                    'to_delete': len(drop_ids),
                    'deleted_rows': deleted_rows,
                }
            else:
                report['sop'] = {'skipped': 'table sop_v07_meetings not found'}

        if qa_keep is not None:
            keep_n = max(0, int(qa_keep))
            if inspector.has_table(qa_sessions.name) and inspector.has_table(qa_turns.name):
                all_sids = [str(r[0]) for r in conn.execute(select(qa_sessions.c.id)).all()]
                latest_qa_ts: dict[str, float] = {sid: 0.0 for sid in all_sids}
                for sid, ts in conn.execute(select(qa_turns.c.session_id, qa_turns.c.created_at)).all():
                    key = str(sid)
                    if key in latest_qa_ts and isinstance(ts, (int, float)):
                        latest_qa_ts[key] = max(latest_qa_ts[key], float(ts))
                ordered_sids = sorted(all_sids, key=lambda s: (latest_qa_ts.get(s, 0.0), s), reverse=True)
                keep_sids = ordered_sids[:keep_n]
                drop_sids = ordered_sids[keep_n:]
                deleted_qa: dict[str, int] = {}
                if apply and drop_sids:
                    deleted_qa['qa_turns'] = conn.execute(
                        delete(qa_turns).where(qa_turns.c.session_id.in_(drop_sids))
                    ).rowcount
                    deleted_qa['qa_sessions'] = conn.execute(
                        delete(qa_sessions).where(qa_sessions.c.id.in_(drop_sids))
                    ).rowcount
                report['qa'] = {
                    'before_sessions': len(all_sids),
                    'keep_sessions': len(keep_sids),
                    'to_delete_sessions': len(drop_sids),
                    'deleted_rows': deleted_qa,
                }
            else:
                report['qa'] = {'skipped': 'qa session tables not found'}

        if risk_keep is not None:
            keep_n = max(0, int(risk_keep))
            if inspector.has_table(risk_runs.name):
                ordered_runs = [
                    str(r[0])
                    for r in conn.execute(
                        select(risk_runs.c.run_id).order_by(risk_runs.c.created_at.desc(), risk_runs.c.run_id.desc())
                    ).all()
                ]
                keep_runs = ordered_runs[:keep_n]
                drop_runs = ordered_runs[keep_n:]
                deleted_risk = 0
                if apply and drop_runs:
                    deleted_risk = conn.execute(
                        delete(risk_runs).where(risk_runs.c.run_id.in_(drop_runs))
                    ).rowcount
                report['risk'] = {
                    'before': len(ordered_runs),
                    'keep': len(keep_runs),
                    'to_delete': len(drop_runs),
                    'deleted_rows': {'risk_interpretation_runs': deleted_risk} if apply else {},
                }
            else:
                report['risk'] = {'skipped': 'table risk_interpretation_runs not found'}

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

    engine = create_engine(db_url, pool_pre_ping=True, hide_parameters=True)
    try:
        summary = prune_history(
            engine,
            sop_keep=args.sop_keep,
            qa_keep=args.qa_keep,
            risk_keep=args.risk_keep,
            apply=args.apply,
        )
    finally:
        engine.dispose()

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
