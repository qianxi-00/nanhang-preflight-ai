"""Idempotent, crash-safe data migration from legacy 21 tables to standardized `icc_ai_*` tables.

Usage:
    python -m tools.migrate_tables_to_icc_ai [--database-url URL] [--batch-size 5000]
                                             [--dry-run] [--verify-only] [--drop-old]

Safety guarantees:
- Never prints or logs database URLs, host credentials, or passwords.
- Never modifies or drops any Java backend `icc_*` table.
- Uses `insert_ignore` in bounded short-transaction batches (and server-side 50-chunk
  `INSERT IGNORE ... SELECT` for `qa_index_postings` on MySQL/OceanBase).
- `--drop-old` executes ONLY when every existing legacy table reconciles exact
  `old_count == new_count`, dropping strictly in child-to-parent order.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import os
import sys
from typing import Any

from sqlalchemy import JSON, Column, MetaData, Table, create_engine, delete, inspect, select, text, update
from sqlalchemy.engine import Engine

from preflight_ai.platform import qa_index_store, qa_sync_ledger, qa_turn_store, risk_store, sop_v07_store
from preflight_ai.platform.db_compat import (
    AUDIT_COLUMN_NAMES,
    beijing_now,
    compact_json_serializer,
    ensure_index,
    insert_ignore,
    normalize_database_url,
    server_engine_kwargs,
)

DEFAULT_BATCH_SIZE = 5000
MAX_BATCH_SIZE = 5000
POSTINGS_MYSQL_CHUNK_SPAN = 50
AUDIT_DEFAULT_STAFF_NUM = 'system'
AUDIT_DEFAULT_STAFF_NAME = '算法服务'


@dataclass(frozen=True)
class TableMigrationSpec:
    old_name: str
    new_table: Table
    unique_cols: tuple[str, ...]
    column_renames: dict[str, str]  # old_col -> new_col
    preserve_deleted: bool = False
    stmt_batch_cap: int = 500


TABLE_SPECS: tuple[TableMigrationSpec, ...] = (
    # 1. SOP review & minutes (7 tables, parent -> child)
    TableMigrationSpec(
        'sop_v07_meetings',
        sop_v07_store.meetings,
        ('meeting_code',),
        {'id': 'meeting_code'},
        stmt_batch_cap=200,
    ),
    TableMigrationSpec(
        'sop_v07_segments',
        sop_v07_store.segments,
        ('meeting_id', 'phase', 'seq'),
        {},
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'sop_v07_batches',
        sop_v07_store.batches,
        ('meeting_id', 'phase', 'batch_id'),
        {},
        stmt_batch_cap=300,
    ),
    TableMigrationSpec(
        'sop_v07_tasks',
        sop_v07_store.tasks,
        ('task_code',),
        {'id': 'task_code'},
        stmt_batch_cap=100,
    ),
    TableMigrationSpec(
        'sop_v07_artifacts',
        sop_v07_store.artifacts,
        ('task_id', 'work_key'),
        {},
        stmt_batch_cap=200,
    ),
    TableMigrationSpec(
        'sop_v07_attempts',
        sop_v07_store.attempts,
        ('lease',),
        {},
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'sop_v08_outbox',
        sop_v07_store.outbox,
        ('event_code',),
        {'id': 'event_code'},
        stmt_batch_cap=200,
    ),
    # 2. QA knowledge & turns (13 tables, parent -> child)
    TableMigrationSpec(
        'qa_index_documents',
        qa_index_store.documents,
        ('document_id',),
        {},
        preserve_deleted=True,
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'qa_index_versions',
        qa_index_store.versions,
        ('document_id', 'version'),
        {},
        stmt_batch_cap=300,
    ),
    TableMigrationSpec(
        'qa_index_chunks',
        qa_index_store.chunks,
        ('document_id', 'version', 'position'),
        {},
        stmt_batch_cap=100,
    ),
    TableMigrationSpec(
        'qa_index_postings',
        qa_index_store.postings,
        ('term', 'document_id', 'version', 'position'),
        {},
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'qa_index_outbox',
        qa_index_store.outbox,
        ('document_id', 'version', 'status'),
        {},
        stmt_batch_cap=300,
    ),
    TableMigrationSpec(
        'qa_faq_snapshots',
        qa_turn_store.faq_snapshots,
        ('etag',),
        {},
        stmt_batch_cap=2,
    ),
    TableMigrationSpec(
        'qa_faq_head',
        qa_turn_store.faq_head,
        ('head_slot',),
        {'id': 'head_slot'},
        stmt_batch_cap=100,
    ),
    TableMigrationSpec(
        'qa_faq_current',
        qa_turn_store.faq_current,
        ('faq_id',),
        {},
        stmt_batch_cap=200,
    ),
    TableMigrationSpec(
        'qa_sessions',
        qa_turn_store.sessions,
        ('session_code',),
        {'id': 'session_code'},
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'qa_index_snapshots',
        qa_turn_store.index_snapshots,
        ('snapshot_id',),
        {},
        stmt_batch_cap=200,
    ),
    TableMigrationSpec(
        'qa_turns',
        qa_turn_store.turns,
        ('session_id', 'request_id'),
        {},
        stmt_batch_cap=100,
    ),
    TableMigrationSpec(
        'qa_sync_heads',
        qa_sync_ledger.heads,
        ('kind', 'resource_id'),
        {},
        stmt_batch_cap=500,
    ),
    TableMigrationSpec(
        'qa_sync_receipts',
        qa_sync_ledger.receipts,
        ('kind', 'resource_id', 'version'),
        {},
        stmt_batch_cap=200,
    ),
    # 3. AI risk interpretation (1 table)
    TableMigrationSpec(
        'risk_interpretation_runs',
        risk_store.risk_runs,
        ('run_id',),
        {},
        stmt_batch_cap=100,
    ),
)

# Strict child-to-parent drop order matching deploy/intranet/sql/drop_legacy_21_tables.sql.
LEGACY_DROP_ORDER: tuple[str, ...] = (
    # SOP (7)
    'sop_v08_outbox',
    'sop_v07_attempts',
    'sop_v07_artifacts',
    'sop_v07_tasks',
    'sop_v07_batches',
    'sop_v07_segments',
    'sop_v07_meetings',
    # QA (13)
    'qa_index_postings',
    'qa_index_chunks',
    'qa_index_outbox',
    'qa_index_versions',
    'qa_index_documents',
    'qa_turns',
    'qa_faq_head',
    'qa_sessions',
    'qa_faq_snapshots',
    'qa_faq_current',
    'qa_index_snapshots',
    'qa_sync_receipts',
    'qa_sync_heads',
    # Risk (1)
    'risk_interpretation_runs',
)

_ALLOWED_LEGACY_SET = frozenset(LEGACY_DROP_ORDER)
assert len(TABLE_SPECS) == 21
assert len(LEGACY_DROP_ORDER) == 21
assert _ALLOWED_LEGACY_SET == {s.old_name for s in TABLE_SPECS}
assert all(not name.startswith('icc_') for name in _ALLOWED_LEGACY_SET)


def _resolve_database_url(cli_url: str | None = None) -> str:
    candidate = (cli_url or '').strip()
    if not candidate:
        candidate = (os.environ.get('DATABASE_URL') or '').strip()
    if not candidate:
        try:
            from preflight_ai.platform.config import Settings

            candidate = (Settings().database_url or '').strip()
        except Exception:
            candidate = ''
    return normalize_database_url(candidate)


def _initialize_new_tables(engine: Engine, database_url: str) -> None:
    """Ensure all 21 `icc_ai_*` tables and runtime indexes exist via official stores."""
    in_memory_sqlite = engine.dialect.name == 'sqlite' and engine.url.database in (None, '', ':memory:')
    if in_memory_sqlite:
        with engine.begin() as conn:
            sop_v07_store.metadata.create_all(conn)
            ensure_index(
                conn,
                sop_v07_store.tasks.name,
                'IDX_AI_SOP_TASK_HEAD',
                'meeting_id, position',
                where_sql="status IN ('queued', 'running')",
                mysql_columns_sql='status, meeting_id, position',
            )
            ensure_index(
                conn,
                sop_v07_store.outbox.name,
                'IDX_AI_SOP_OB_UNCONF',
                'meeting_id, event_seq',
                where_sql="status != 'confirmed'",
                mysql_columns_sql='meeting_id, event_seq, status',
            )
    else:
        sop_store = sop_v07_store.Store(database_url)
        try:
            sop_store.setup()
        finally:
            sop_store.close()

    turn_store = qa_turn_store.TurnStore(database_url=database_url, engine=engine)
    try:
        turn_store.initialize()
    finally:
        turn_store.close()

    index_store = qa_index_store.IndexStore(database_url=database_url, engine=engine)
    try:
        index_store.initialize(backfill_postings=False)
    finally:
        index_store.close()

    r_store = risk_store.RiskRunStore(engine, dedicated_pool=False)
    try:
        r_store.setup()
    finally:
        r_store.close()


def _existing_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(inspect(conn).get_table_names())


def _table_columns(engine: Engine, table_name: str) -> set[str]:
    with engine.connect() as conn:
        return {str(col['name']).lower() for col in inspect(conn).get_columns(table_name)}


def _count_rows(engine: Engine, table_name: str) -> int:
    # Only called with validated table names from TABLE_SPECS.
    with engine.connect() as conn:
        return int(conn.scalar(text(f'SELECT COUNT(*) FROM {table_name}')) or 0)


def _static_column_default(col: Column[Any]) -> tuple[bool, Any]:
    if col.default is not None and not callable(col.default.arg):
        return True, col.default.arg
    return False, None


def _build_legacy_table_handle(spec: TableMigrationSpec, old_cols: set[str]) -> tuple[Table, list[tuple[str, str]]]:
    """Construct a typed SQLAlchemy Table for reading a legacy table without JSON double-encoding."""
    temp_meta = MetaData()
    reverse_renames = {new_name: old_name for old_name, new_name in spec.column_renames.items()}
    pk_names = {c.name for c in spec.new_table.primary_key.columns}
    audit_set = set(AUDIT_COLUMN_NAMES)

    select_cols: list[Column[Any]] = []
    col_mapping: list[tuple[str, str]] = []  # (old_col_name, new_col_name)

    for new_col in spec.new_table.columns:
        if new_col.name in pk_names:
            continue
        if new_col.name in audit_set:
            if new_col.name == 'deleted' and spec.preserve_deleted and 'deleted' in old_cols:
                select_cols.append(Column('deleted', new_col.type))
                col_mapping.append(('deleted', 'deleted'))
            continue
        old_col_name = reverse_renames.get(new_col.name, new_col.name)
        if old_col_name in old_cols:
            select_cols.append(Column(old_col_name, new_col.type))
            col_mapping.append((old_col_name, new_col.name))

    legacy_tbl = Table(spec.old_name, temp_meta, *select_cols)
    return legacy_tbl, col_mapping


def _build_target_write_table(spec: TableMigrationSpec) -> Table:
    """Build a write-side Table view with `JSON(none_as_null=True)` on nullable JSON columns.

    Ensures SQL `NULL` values in nullable JSON columns (`plan`, `result`, `error`, `inputs`,
    `request_payload`, `response_payload`) migrate losslessly as SQL `NULL` rather than JSON `'null'`.
    """
    needs_override = any(
        isinstance(col.type, JSON) and col.nullable and not getattr(col.type, 'none_as_null', False)
        for col in spec.new_table.columns
    )
    if not needs_override:
        return spec.new_table

    temp_meta = MetaData()
    cols: list[Column[Any]] = []
    for col in spec.new_table.columns:
        col_type = JSON(none_as_null=True) if (isinstance(col.type, JSON) and col.nullable) else col.type
        cols.append(
            Column(
                col.name,
                col_type,
                primary_key=col.primary_key,
                nullable=col.nullable,
            )
        )
    return Table(spec.new_table.name, temp_meta, *cols)


def _prepare_target_rows(
    spec: TableMigrationSpec,
    raw_rows: list[Any],
    col_mapping: list[tuple[str, str]],
    now: datetime,
) -> list[dict[str, Any]]:
    pk_names = {c.name for c in spec.new_table.primary_key.columns}
    audit_set = set(AUDIT_COLUMN_NAMES)
    mapped_new_names = {new_name for _, new_name in col_mapping}

    # Precompute static defaults for non-PK, non-audit columns (handles missing optional columns
    # or legacy NULLs in newly NOT NULL columns such as icc_ai_qa_version.postings_ready).
    static_defaults: dict[str, Any] = {}
    nullable_missing: list[str] = []
    for new_col in spec.new_table.columns:
        if new_col.name in pk_names or new_col.name in audit_set:
            continue
        has_def, def_val = _static_column_default(new_col)
        if has_def:
            static_defaults[new_col.name] = def_val
        elif new_col.name not in mapped_new_names and new_col.nullable:
            nullable_missing.append(new_col.name)

    prepared: list[dict[str, Any]] = []
    for row in raw_rows:
        item: dict[str, Any] = {}
        for old_name, new_name in col_mapping:
            val = row[old_name]
            if val is None and new_name in static_defaults and not spec.new_table.c[new_name].nullable:
                val = static_defaults[new_name]
            item[new_name] = val

        for new_name, def_val in static_defaults.items():
            if new_name not in item:
                item[new_name] = def_val
        for new_name in nullable_missing:
            item.setdefault(new_name, None)

        item['creator_staff_num'] = AUDIT_DEFAULT_STAFF_NUM
        item['creator_staff_name'] = AUDIT_DEFAULT_STAFF_NAME
        item['create_time'] = now
        item['update_staff_num'] = AUDIT_DEFAULT_STAFF_NUM
        item['update_staff_name'] = AUDIT_DEFAULT_STAFF_NAME
        item['update_time'] = now
        if spec.preserve_deleted and 'deleted' in item:
            item['deleted'] = bool(item['deleted']) if item['deleted'] is not None else False
        else:
            item['deleted'] = False
        prepared.append(item)
    return prepared


def _migrate_postings_mysql_fast(
    engine: Engine,
    old_cols: set[str],
    now: datetime,
    *,
    chunk_batch_span: int = POSTINGS_MYSQL_CHUNK_SPAN,
) -> int:
    """Fast server-side batched INSERT IGNORE ... SELECT for `qa_index_postings` on MySQL/OceanBase."""
    with engine.connect() as conn:
        groups = conn.execute(
            text(
                'SELECT document_id, version, MIN(position) AS min_pos, MAX(position) AS max_pos '
                'FROM qa_index_postings '
                'GROUP BY document_id, version '
                'ORDER BY document_id, version'
            )
        ).mappings().all()

    tf_expr = 'COALESCE(tf, 1)' if 'tf' in old_cols else '1'
    in_sec_expr = 'COALESCE(in_section, 0)' if 'in_section' in old_cols else '0'
    insert_sql = text(
        'INSERT IGNORE INTO icc_ai_qa_posting '
        '(term, document_id, version, position, tf, in_section, '
        'creator_staff_num, creator_staff_name, create_time, '
        'update_staff_num, update_staff_name, update_time, deleted) '
        f'SELECT term, document_id, version, position, {tf_expr}, {in_sec_expr}, '
        ':c_num, :c_name, :now_ts, :u_num, :u_name, :now_ts, 0 '
        'FROM qa_index_postings '
        'WHERE document_id = :d AND version = :v AND position >= :p0 AND position < :p1'
    )
    span = max(1, int(chunk_batch_span))
    total_inserted = 0
    for grp in groups:
        doc_id = grp['document_id']
        ver = int(grp['version'])
        min_pos = int(grp['min_pos'])
        max_pos = int(grp['max_pos'])
        for p0 in range(min_pos, max_pos + 1, span):
            p1 = p0 + span
            with engine.begin() as conn:
                res = conn.execute(
                    insert_sql,
                    {
                        'c_num': AUDIT_DEFAULT_STAFF_NUM,
                        'c_name': AUDIT_DEFAULT_STAFF_NAME,
                        'u_num': AUDIT_DEFAULT_STAFF_NUM,
                        'u_name': AUDIT_DEFAULT_STAFF_NAME,
                        'now_ts': now,
                        'd': doc_id,
                        'v': ver,
                        'p0': p0,
                        'p1': p1,
                    },
                )
                if res.rowcount and res.rowcount > 0:
                    total_inserted += int(res.rowcount)
    return total_inserted


def _reconcile_faq_head(
    engine: Engine,
    spec: TableMigrationSpec,
    old_cols: set[str],
    now: datetime,
) -> int:
    """Migrate `qa_faq_head` while reconciling the placeholder slot-1 row seeded by TurnStore.initialize()."""
    legacy_tbl, col_mapping = _build_legacy_table_handle(spec, old_cols)
    with engine.connect() as conn:
        raw_rows = conn.execute(select(legacy_tbl).order_by(legacy_tbl.c.id.asc())).mappings().all()

    rows = _prepare_target_rows(spec, raw_rows, col_mapping, now)
    legacy_slots = {int(r['head_slot']) for r in rows}
    inserted = 0
    faq_head = qa_turn_store.faq_head

    with engine.begin() as conn:
        for row in rows:
            res = conn.execute(
                insert_ignore(conn, faq_head, row, index_elements=[faq_head.c.head_slot])
            )
            if res.rowcount and res.rowcount > 0:
                inserted += int(res.rowcount)
            elif int(row['head_slot']) == 1:
                # Only overwrite the empty slot-1 placeholder seeded by TurnStore.initialize();
                # never overwrite an already populated slot-1 or live slot-2 head pointer.
                conn.execute(
                    update(faq_head)
                    .where(
                        faq_head.c.head_slot == 1,
                        faq_head.c.etag.is_(None),
                        faq_head.c.revision == 0,
                    )
                    .values(
                        etag=row['etag'],
                        revision=row['revision'],
                        update_staff_num=AUDIT_DEFAULT_STAFF_NUM,
                        update_staff_name=AUDIT_DEFAULT_STAFF_NAME,
                        update_time=now,
                    )
                )

        if 1 not in legacy_slots:
            conn.execute(
                delete(faq_head).where(
                    faq_head.c.head_slot == 1,
                    faq_head.c.etag.is_(None),
                    faq_head.c.revision == 0,
                )
            )
    return inserted


def _migrate_table_batched(
    engine: Engine,
    spec: TableMigrationSpec,
    old_cols: set[str],
    now: datetime,
    *,
    batch_size: int,
) -> int:
    legacy_tbl, col_mapping = _build_legacy_table_handle(spec, old_cols)
    target_tbl = _build_target_write_table(spec)
    reverse_renames = {new_name: old_name for old_name, new_name in spec.column_renames.items()}
    order_cols = [
        legacy_tbl.c[reverse_renames.get(uk_col, uk_col)]
        for uk_col in spec.unique_cols
        if reverse_renames.get(uk_col, uk_col) in legacy_tbl.c
    ]
    index_elements = [target_tbl.c[uk_col] for uk_col in spec.unique_cols]

    num_insert_cols = max(1, len(target_tbl.columns) - len(target_tbl.primary_key.columns))
    stmt_cap = min(batch_size, spec.stmt_batch_cap)
    if engine.dialect.name == 'sqlite':
        # Stay safely below SQLite's bind-parameter limit (SQLITE_MAX_VARIABLE_NUMBER=999 on older builds).
        stmt_cap = min(stmt_cap, max(1, 900 // num_insert_cols))

    total_inserted = 0
    offset = 0
    while True:
        stmt = select(legacy_tbl)
        if order_cols:
            stmt = stmt.order_by(*order_cols)
        stmt = stmt.offset(offset).limit(batch_size)
        with engine.connect() as conn:
            raw_rows = conn.execute(stmt).mappings().all()
        if not raw_rows:
            break

        rows = _prepare_target_rows(spec, raw_rows, col_mapping, now)
        with engine.begin() as conn:
            for start in range(0, len(rows), stmt_cap):
                chunk = rows[start : start + stmt_cap]
                res = conn.execute(
                    insert_ignore(conn, target_tbl, chunk, index_elements=index_elements)
                )
                if res.rowcount and res.rowcount > 0:
                    total_inserted += int(res.rowcount)

        offset += len(raw_rows)
        if len(raw_rows) < batch_size:
            break
    return total_inserted


def _drop_legacy_tables(engine: Engine, existing: set[str]) -> list[str]:
    dropped: list[str] = []
    for table_name in LEGACY_DROP_ORDER:
        if table_name not in existing:
            continue
        if table_name.startswith('icc_') or table_name not in _ALLOWED_LEGACY_SET:
            raise RuntimeError(f'Refusing to drop non-legacy table: {table_name!r}')
        with engine.begin() as conn:
            conn.execute(text(f'DROP TABLE IF EXISTS {table_name}'))
        dropped.append(table_name)
    return dropped


def migrate_database(
    engine: Engine,
    *,
    database_url: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    dry_run: bool = False,
    verify_only: bool = False,
    drop_old: bool = False,
) -> dict[str, Any]:
    """Migrate and/or verify all 21 legacy algorithm tables -> `icc_ai_*` tables."""
    eff_batch = max(1, min(MAX_BATCH_SIZE, int(batch_size)))
    resolved_url = (
        normalize_database_url(database_url)
        if database_url
        else engine.url.render_as_string(hide_password=False)
    )
    dialect = engine.dialect.name
    now = beijing_now()

    mode = 'dry_run' if dry_run else ('verify_only' if verify_only else 'migrate')
    inserted_by_table: dict[str, int] = {}

    if not dry_run and not verify_only:
        _initialize_new_tables(engine, resolved_url)
        existing_now = _existing_tables(engine)
        for spec in TABLE_SPECS:
            if spec.old_name not in existing_now:
                continue
            old_cols = _table_columns(engine, spec.old_name)
            if spec.old_name == 'qa_faq_head':
                inserted_by_table[spec.old_name] = _reconcile_faq_head(engine, spec, old_cols, now)
            elif spec.old_name == 'qa_index_postings' and dialect == 'mysql':
                inserted_by_table[spec.old_name] = _migrate_postings_mysql_fast(engine, old_cols, now)
            else:
                inserted_by_table[spec.old_name] = _migrate_table_batched(
                    engine, spec, old_cols, now, batch_size=eff_batch
                )

    existing_after = _existing_tables(engine)
    table_reports: list[dict[str, Any]] = []
    mismatches: list[str] = []
    legacy_present = 0

    for spec in TABLE_SPECS:
        old_exists = spec.old_name in existing_after
        new_exists = spec.new_table.name in existing_after
        old_count = _count_rows(engine, spec.old_name) if old_exists else None
        new_count = _count_rows(engine, spec.new_table.name) if new_exists else None

        if old_exists:
            legacy_present += 1
            matched = bool(new_exists and old_count == new_count)
            if not matched:
                mismatches.append(spec.old_name)
            status = 'matched' if matched else ('missing_new_table' if not new_exists else 'count_mismatch')
        else:
            matched = True
            status = 'legacy_absent'

        table_reports.append(
            {
                'old_table': spec.old_name,
                'new_table': spec.new_table.name,
                'old_exists': old_exists,
                'new_exists': new_exists,
                'old_count': old_count,
                'new_count': new_count,
                'inserted': inserted_by_table.get(spec.old_name, 0),
                'matched': matched,
                'status': status,
            }
        )

    all_matched = len(mismatches) == 0
    dropped_tables: list[str] = []
    drop_refused_reason: str | None = None

    if drop_old:
        if dry_run:
            drop_refused_reason = 'dry_run_enabled'
        elif not all_matched:
            drop_refused_reason = f'reconciliation_mismatch: {", ".join(mismatches)}'
        else:
            dropped_tables = _drop_legacy_tables(engine, existing_after)

    return {
        'mode': mode,
        'dialect': dialect,
        'batch_size': eff_batch,
        'total_tables': len(TABLE_SPECS),
        'legacy_tables_present': legacy_present,
        'all_matched': all_matched,
        'mismatches': mismatches,
        'drop_old_requested': bool(drop_old),
        'dropped_tables': dropped_tables,
        'drop_refused_reason': drop_refused_reason,
        'tables': table_reports,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='幂等、分批迁移旧 21 张算法表至 icc_ai_* 规范表（默认不删旧表，零密钥输出）'
    )
    parser.add_argument(
        '--database-url',
        default='',
        help='数据库连接串（默认依次读取 DATABASE_URL 环境变量或 Settings().database_url）',
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f'单次事务最大迁移行数（1..{MAX_BATCH_SIZE}，默认 {DEFAULT_BATCH_SIZE}）',
    )
    parser.add_argument('--dry-run', action='store_true', help='仅只读巡检旧/新表存在性与行数，不做任何写操作')
    parser.add_argument('--verify-only', action='store_true', help='仅做 21 表逐表行数对账校验（不执行迁移写入）')
    parser.add_argument(
        '--drop-old',
        action='store_true',
        help='仅当全部已存在旧表完成 old_count == new_count 精确对账后，按子表->父表顺序删除旧表',
    )
    args = parser.parse_args(argv)

    db_url = _resolve_database_url(args.database_url)
    if not db_url:
        print('ERROR: 请通过 --database-url、DATABASE_URL 环境变量或配置提供数据库连接串。', file=sys.stderr)
        return 2

    engine = create_engine(
        db_url,
        **server_engine_kwargs(db_url, pool_size=3, max_overflow=2, json_serializer=compact_json_serializer),
    )
    try:
        summary = migrate_database(
            engine,
            database_url=db_url,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            verify_only=args.verify_only,
            drop_old=args.drop_old,
        )
    except Exception as exc:
        print(f'ERROR: migration failed ({type(exc).__name__})', file=sys.stderr)
        return 1
    finally:
        engine.dispose()

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary['all_matched'] and not args.dry_run:
        return 1
    if args.drop_old and not args.dry_run and summary['drop_refused_reason']:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
