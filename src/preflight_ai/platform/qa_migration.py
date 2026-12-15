"""Lightweight runtime schema check for standardized icc_ai_qa_* tables."""

from __future__ import annotations

from sqlalchemy import inspect, text


QA_TABLES: frozenset[str] = frozenset({
    'icc_ai_qa_document',
    'icc_ai_qa_version',
    'icc_ai_qa_chunk',
    'icc_ai_qa_posting',
    'icc_ai_qa_outbox',
    'icc_ai_qa_faq_snapshot',
    'icc_ai_qa_faq_head',
    'icc_ai_qa_faq_current',
    'icc_ai_qa_session',
    'icc_ai_qa_index_snapshot',
    'icc_ai_qa_turn',
    'icc_ai_qa_sync_head',
    'icc_ai_qa_sync_receipt',
})

REQUIRED_COLUMNS: dict[str, set[str]] = {
    'icc_ai_qa_document': {'qa_doc_id', 'document_id', 'enabled', 'deleted'},
    'icc_ai_qa_version': {'qa_version_id', 'document_id', 'version', 'category', 'display_name', 'actual_format'},
    'icc_ai_qa_chunk': {'qa_chunk_id', 'document_id', 'version', 'position'},
    'icc_ai_qa_posting': {'qa_posting_id', 'term', 'document_id', 'version', 'position'},
    'icc_ai_qa_outbox': {'qa_outbox_id', 'document_id', 'version', 'status'},
    'icc_ai_qa_faq_snapshot': {'qa_faq_snap_id', 'etag', 'items'},
    'icc_ai_qa_faq_head': {'qa_faq_head_id', 'head_slot', 'etag', 'revision'},
    'icc_ai_qa_faq_current': {'qa_faq_item_id', 'faq_id', 'content', 'enabled'},
    'icc_ai_qa_session': {'qa_session_id', 'session_code', 'position'},
    'icc_ai_qa_index_snapshot': {'qa_idx_snap_id', 'snapshot_id', 'scope'},
    'icc_ai_qa_turn': {'qa_turn_id', 'session_id', 'request_id'},
    'icc_ai_qa_sync_head': {'qa_sync_head_id', 'kind', 'resource_id', 'version', 'operation'},
    'icc_ai_qa_sync_receipt': {'qa_sync_receipt_id', 'kind', 'resource_id', 'version', 'payload'},
}

REQUIRED_PKS: dict[str, list[str]] = {
    'icc_ai_qa_document': ['qa_doc_id'],
    'icc_ai_qa_version': ['qa_version_id'],
    'icc_ai_qa_chunk': ['qa_chunk_id'],
    'icc_ai_qa_posting': ['qa_posting_id'],
    'icc_ai_qa_outbox': ['qa_outbox_id'],
    'icc_ai_qa_faq_snapshot': ['qa_faq_snap_id'],
    'icc_ai_qa_faq_head': ['qa_faq_head_id'],
    'icc_ai_qa_faq_current': ['qa_faq_item_id'],
    'icc_ai_qa_session': ['qa_session_id'],
    'icc_ai_qa_index_snapshot': ['qa_idx_snap_id'],
    'icc_ai_qa_turn': ['qa_turn_id'],
    'icc_ai_qa_sync_head': ['qa_sync_head_id'],
    'icc_ai_qa_sync_receipt': ['qa_sync_receipt_id'],
}

REQUIRED_UNIQUES: dict[str, tuple[str, ...]] = {
    'icc_ai_qa_document': ('document_id',),
    'icc_ai_qa_version': ('document_id', 'version'),
    'icc_ai_qa_chunk': ('document_id', 'version', 'position'),
    'icc_ai_qa_posting': ('term', 'document_id', 'version', 'position'),
    'icc_ai_qa_outbox': ('document_id', 'version', 'status'),
    'icc_ai_qa_faq_snapshot': ('etag',),
    'icc_ai_qa_faq_head': ('head_slot',),
    'icc_ai_qa_faq_current': ('faq_id',),
    'icc_ai_qa_session': ('session_code',),
    'icc_ai_qa_index_snapshot': ('snapshot_id',),
    'icc_ai_qa_turn': ('session_id', 'request_id'),
    'icc_ai_qa_sync_head': ('kind', 'resource_id'),
    'icc_ai_qa_sync_receipt': ('kind', 'resource_id', 'version'),
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _mysql_table_constraints(conn, table_name: str) -> tuple[list[str], set[tuple[str, ...]]] | None:
    """Query information_schema.STATISTICS on live MySQL/OceanBase to avoid SHOW CREATE TABLE SAWarnings."""
    dialect = getattr(conn, 'dialect', None)
    if getattr(dialect, 'name', '') != 'mysql' or getattr(dialect, 'server_version_info', None) is None:
        return None
    try:
        rows = conn.execute(
            text(
                'SELECT INDEX_NAME, COLUMN_NAME '
                'FROM information_schema.STATISTICS '
                'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name AND NON_UNIQUE = 0 '
                'ORDER BY INDEX_NAME, SEQ_IN_INDEX'
            ),
            {'table_name': table_name},
        ).fetchall()
    except Exception:
        return None
    pk_cols: list[str] = []
    uniques: dict[str, list[str]] = {}
    for idx_name, col_name in rows:
        if not idx_name or not col_name:
            continue
        key = str(idx_name).lower()
        col = str(col_name).lower()
        if key == 'primary':
            pk_cols.append(col)
        else:
            uniques.setdefault(key, []).append(col)
    return pk_cols, {tuple(cols) for cols in uniques.values()}


def _pk_and_uniques(conn, db, table_name: str) -> tuple[list[str], set[tuple[str, ...]]]:
    live_mysql = _mysql_table_constraints(conn, table_name)
    if live_mysql is not None:
        return live_mysql
    pk_cols = [str(c).lower() for c in (db.get_pk_constraint(table_name).get('constrained_columns') or ())]
    unique_sets: set[tuple[str, ...]] = set()
    for uc in db.get_unique_constraints(table_name):
        cols = tuple(str(c).lower() for c in (uc.get('column_names') or ()))
        if cols:
            unique_sets.add(cols)
    for idx in db.get_indexes(table_name):
        if idx.get('unique'):
            cols = tuple(str(c).lower() for c in (idx.get('column_names') or ()))
            if cols:
                unique_sets.add(cols)
    return pk_cols, unique_sets


def check_runtime_schema(engine, *, require_initialized: bool = False) -> None:
    """Verify expected icc_ai_qa_* tables, columns, surrogate primary keys, and unique constraints exist."""
    with engine.connect() as conn:
        db = inspect(conn)
        names = set(db.get_table_names())
        if require_initialized:
            _require(QA_TABLES <= names, 'QA init-db required')
        for name, columns in REQUIRED_COLUMNS.items():
            if name not in names:
                continue
            existing_cols = {str(x['name']).lower() for x in db.get_columns(name)}
            _require(columns <= existing_cols, 'QA schema mismatch')
            pk_cols, unique_sets = _pk_and_uniques(conn, db, name)
            _require(pk_cols == REQUIRED_PKS[name], 'QA schema mismatch')
            _require(REQUIRED_UNIQUES[name] in unique_sets, 'QA schema mismatch')
        if 'icc_ai_qa_faq_head' in names:
            _require('icc_ai_qa_faq_current' in names, 'QA schema mismatch')
