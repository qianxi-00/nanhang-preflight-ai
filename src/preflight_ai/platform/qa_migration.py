"""Lightweight runtime schema check for QA tables."""

from __future__ import annotations

from sqlalchemy import inspect


OLD = {
    'qa_index_documents',
    'qa_index_versions',
    'qa_index_chunks',
    'qa_index_outbox',
    'qa_faq_snapshots',
    'qa_faq_head',
    'qa_turns',
    'qa_sessions',
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check_runtime_schema(engine, *, require_initialized: bool = False) -> None:
    """Verify expected QA tables, columns, and primary keys exist on the target database."""
    with engine.connect() as conn:
        db = inspect(conn)
        names = set(db.get_table_names())
        required = {
            'qa_index_documents': {'enabled', 'deleted'},
            'qa_index_versions': {'category', 'display_name', 'actual_format'},
            'qa_index_outbox': {'status'},
        }
        if require_initialized:
            required.update({
                'qa_sync_receipts': {'kind', 'resource_id', 'version', 'payload'},
                'qa_sync_heads': {'kind', 'resource_id', 'version', 'operation'},
                'qa_faq_current': {'faq_id', 'content', 'enabled'},
            })
            _require(OLD | required.keys() <= names, 'QA init-db required')
            for name, keys in (
                ('qa_sync_receipts', ['kind', 'resource_id', 'version']),
                ('qa_sync_heads', ['kind', 'resource_id']),
            ):
                _require(db.get_pk_constraint(name)['constrained_columns'] == keys, 'QA schema mismatch')
        for name, columns in required.items():
            if name in names:
                _require(columns <= {x['name'] for x in db.get_columns(name)}, 'QA schema mismatch')
        if 'qa_faq_head' in names:
            _require('qa_faq_current' in names, 'QA schema mismatch')
        if 'qa_index_outbox' in names:
            _require(
                db.get_pk_constraint('qa_index_outbox')['constrained_columns'] == ['document_id', 'version', 'status'],
                'QA schema mismatch',
            )
