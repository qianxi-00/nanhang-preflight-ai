"""Confirm a new 0.8 database's first pushed inventory against the business cutoff."""
import argparse
import json
from pathlib import Path

from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.platform.qa_index_store import documents
from preflight_ai.platform.qa_migration import _digest, _target, check_runtime_schema
from preflight_ai.platform.qa_sync_ledger import heads
from preflight_ai.platform.qa_turn_store import complete_faq_sync, faq_current, faq_snapshots


def _expected(manifest):
    if not isinstance(manifest, dict) or manifest.keys() != {'faqs', 'documents'}:
        raise ValueError('manifest must contain faqs and documents')
    inventory = {}
    for kind in ('faq', 'document'):
        key = f'{kind}_id'
        rows = manifest[f'{kind}s']
        if not isinstance(rows, list):
            raise ValueError(f'{kind} inventory must be an array')
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != {key, 'content_version', 'enabled'}
                    or not isinstance(row[key], str) or not isinstance(row['content_version'], str)
                    or type(row['enabled']) is not bool):
                raise ValueError(f'expected {key}, content_version and a boolean enabled')
            identity = (kind, row[key])
            if identity in inventory:
                raise ValueError(f'duplicate {kind} ID')
            inventory[identity] = (row['content_version'], row['enabled'])
    return inventory


def reconcile(engine, manifest, *, confirm=None, confirm_empty=False):
    expected = _expected(manifest)
    check_runtime_schema(engine, require_initialized=True)
    with engine.begin() as conn:
        target = _target(conn)
        if conn.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            # Every HTTP push locks its ledger row before any domain writes.
            conn.exec_driver_sql('LOCK TABLE qa_sync_heads, qa_faq_head IN EXCLUSIVE MODE')
        if inspect(conn).has_table('qa_migration_003'):
            raise ValueError('use migration 003 reconcile for a migrated database')
        if conn.scalar(select(faq_snapshots.c.etag).limit(1)) is not None:
            raise ValueError('existing FAQ snapshot: use migration 003 for legacy data or check initialization')
        watermarks = conn.execute(select(heads).order_by(heads.c.kind, heads.c.resource_id)).mappings().all()
        deleted = {(h['kind'], h['resource_id']) for h in watermarks if h['operation'] == 'delete'}
        actual = {('faq', row.faq_id): (row.content['version'], row.enabled) for row in conn.execute(select(faq_current))}
        for row in conn.execute(select(documents)):
            if row.deleted != (('document', row.document_id) in deleted):
                raise ValueError('document tombstone differs from the push ledger')
            actual['document', row.document_id] = (f'v{row.latest_version}', row.enabled)
        if actual.keys() != {(h['kind'], h['resource_id']) for h in watermarks}:
            raise ValueError('stored IDs differ from push ledger: use migration 003 for legacy data')
        for identity in deleted:
            del actual[identity]
        if expected != actual:
            mismatched = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
            raise ValueError(f'business inventory differs for IDs {mismatched}')
        token = _digest([target, sorted(expected.items()), [dict(h) for h in watermarks]])
        if confirm is not None:
            if token != confirm:
                raise ValueError('confirmation mismatch: plan again for the same target and cutoff')
            if not manifest['faqs'] and not confirm_empty:
                raise ValueError('empty FAQ inventory requires --confirm-empty')
            complete_faq_sync(conn)
        return {'confirmation': token, 'faqs': len(manifest['faqs']), 'documents': len(manifest['documents']),
                'ready': confirm is not None}


def main(argv=None):
    from tools.qa_migrate import _unique, target_engine

    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--sqlite-copy', type=Path)
    target.add_argument('--postgres-schema')
    parser.add_argument('--manifest', required=True, type=Path, help='business inventory JSON at the push cutoff')
    parser.add_argument('--confirm', help='publish using the confirmation returned by a matching plan')
    parser.add_argument('--confirm-empty', action='store_true', help='acknowledge an empty FAQ inventory')
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding='utf-8-sig'), object_pairs_hook=_unique)
        engine = target_engine(sqlite_copy=args.sqlite_copy, postgres_schema=args.postgres_schema)
        try:
            result = reconcile(engine, manifest, confirm=args.confirm, confirm_empty=args.confirm_empty)
        finally:
            engine.dispose()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    except SQLAlchemyError as exc:
        parser.error(f'database operation failed ({type(exc).__name__}), check target and schema')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
