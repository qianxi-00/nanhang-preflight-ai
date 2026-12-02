"""Per-resource ordering and durable receipts, in the same transaction as domain changes."""
import json

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


metadata = MetaData()
heads = Table(
    'qa_sync_heads', metadata,
    Column('kind', String(16), primary_key=True), Column('resource_id', String(128), primary_key=True),
    Column('version', Integer, nullable=False), Column('operation', String(16)),
)
receipts = Table(
    'qa_sync_receipts', metadata,
    Column('kind', String(16), primary_key=True), Column('resource_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True), Column('payload', JSON, nullable=False),
)


def json_text(value):
    """JSON serializer for the engines of the QA stores. FAQ snapshots and turn frames are mostly Chinese,
    which \\u escapes would store at about twice the UTF-8 size."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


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
    insert = pg_insert if conn.dialect.name == 'postgresql' else sqlite_insert
    if version == 1 and operation == 'create':
        conn.execute(insert(heads).values(**key, version=0).on_conflict_do_nothing())
    head = conn.execute(select(heads).filter_by(**key).with_for_update()).mappings().one_or_none()
    current = head['version'] if head else 0
    if version <= current:
        original = conn.scalar(select(receipts.c.payload).filter_by(**key, version=version))
        if original == item:
            return identity | {'result': 'ok'}
        return identity | {'result': 'error', 'message': '该版本已有其他内容，或属于迁移前的版本。'}
    if validate_new is not None:
        validate_new()
    if version != current + 1:
        return identity | {'result': 'retry', 'expected_version': f'v{current + 1}'}
    exists = head is not None and head['operation'] not in (None, 'seed')
    if (head and head['operation'] == 'delete') or ((operation == 'create') == exists):
        return identity | {'result': 'error', 'message': '操作与记录当前状态不符。'}
    previous = conn.scalar(select(receipts.c.payload).filter_by(**key, version=current)) if current else None
    apply(conn, item, previous)
    conn.execute(receipts.insert().values(**key, version=version, payload=item))
    conn.execute(heads.update().filter_by(**key).values(version=version, operation=operation))
    return identity | {'result': 'ok'}
