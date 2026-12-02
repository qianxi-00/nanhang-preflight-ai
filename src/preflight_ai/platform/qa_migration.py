"""Local QA 003 cutover. All changes, including DDL, share one transaction."""
import hashlib
import json
import re
from pathlib import Path
from time import time

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, func, inspect, select, text

from preflight_ai.platform import qa_sync_ledger as ledger


DDL = Path(__file__).resolve().parents[3] / 'migrations/003_qa_push.sql'
AUDIT = Table('qa_migration_003', MetaData(), Column('id', Integer, primary_key=True),
              Column('confirmation', String(64), nullable=False), Column('manifest', JSON, nullable=False),
              Column('baseline', JSON, nullable=False), Column('resources', JSON, nullable=False))
OLD = {'qa_index_documents', 'qa_index_versions', 'qa_index_chunks', 'qa_index_outbox',
       'qa_faq_snapshots', 'qa_faq_head', 'qa_turns', 'qa_sessions'}


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _table(c, name):
    return Table(name, MetaData(), autoload_with=c, resolve_fks=False)


def check_runtime_schema(engine, *, require_initialized=False):
    with engine.connect() as c:
        db = inspect(c)
        names = set(db.get_table_names())
        required = {'qa_index_documents': {'enabled', 'deleted'},
                    'qa_index_versions': {'category', 'display_name', 'actual_format'},
                    'qa_index_outbox': {'status'}}
        if require_initialized:
            required.update({'qa_sync_receipts': {'kind', 'resource_id', 'version', 'payload'},
                             'qa_sync_heads': {'kind', 'resource_id', 'version', 'operation'},
                             'qa_faq_current': {'faq_id', 'content', 'enabled'}})
            _require(OLD | required.keys() <= names, 'QA migration 003 / init-db required')
            for name, keys in [('qa_sync_receipts', ['kind', 'resource_id', 'version']),
                               ('qa_sync_heads', ['kind', 'resource_id'])]:
                _require(db.get_pk_constraint(name)['constrained_columns'] == keys, 'QA migration 003 required')
        for name, columns in required.items():
            if name in names:
                _require(columns <= {x['name'] for x in db.get_columns(name)}, 'QA migration 003 required')
        if 'qa_faq_head' in names:
            _require('qa_faq_current' in names, 'QA migration 003 required')
        if 'qa_index_outbox' in names:
            _require(db.get_pk_constraint('qa_index_outbox')['constrained_columns'] == ['document_id', 'version', 'status'],
                     'QA migration 003 required')


def _legacy(c):
    names = set(inspect(c).get_table_names())
    _require(AUDIT.name not in names, 'migration 003 already applied; use reconcile')
    _require(OLD <= names, 'expected the 0.7.3 QA tables in this database/schema')
    for name in ('qa_sync_heads', 'qa_sync_receipts', 'qa_faq_current'):
        if name in names:
            _require(not c.scalar(select(func.count()).select_from(_table(c, name))), 'target already has push data')
    _require(not c.scalar(text('SELECT count(*) FROM qa_faq_head WHERE id=2 AND etag IS NOT NULL')),
             'FAQ initialization is already complete')
    history = {'faq': {}, 'document': {}}
    snapshots = {}
    for row in _rows(c, 'qa_faq_snapshots'):
        snapshots[row['etag']] = _digest(row['items'])
        for item in row['items']:
            by_version = history['faq'].setdefault(item['faq_id'], {})
            _require(by_version.setdefault(item['version'], item) == item, 'ambiguous historical FAQ version')
    faq_heads = list(_rows(c, 'qa_faq_head'))
    _require(all(r['etag'] is None or r['etag'] in snapshots for r in faq_heads), 'missing head snapshot')
    documents = {r['document_id']: r for r in _rows(c, 'qa_index_documents')}
    versions = {}
    for row in _rows(c, 'qa_index_versions'):
        key, version = row['document_id'], f"v{row['version']}"
        _require(key in documents, 'document missing for historical version')
        history['document'].setdefault(key, {})[version] = row['body']
        versions.setdefault(key, {})[version] = row
    chunks = {}
    chunk_digest = hashlib.sha256()
    for row in _rows(c, 'qa_index_chunks'):
        key, version = row['document_id'], f"v{row['version']}"
        _require(version in versions.get(key, {}), 'orphan historical chunk')
        by_version = chunks.setdefault(key, {})
        by_version[version] = by_version.get(version, 0) + 1
        chunk_digest.update(bytes.fromhex(_digest(row)))
    for key, doc in documents.items():
        active = doc['active_version']
        if active is not None:
            tag = f'v{active}'
            _require(versions.get(key, {}).get(tag, {}).get('status') == 'completed' and chunks.get(key, {}).get(tag),
                     'historical active index is unresolved')
    notices = list(_rows(c, 'qa_index_outbox'))
    for r in notices:
        payload, key, version = r['payload'], r['document_id'], f"v{r['version']}"
        _require(payload.get('status') in ('processing', 'completed', 'failed') and payload.get('document_id') == key
                 and payload.get('version') == version and version in versions.get(key, {}), 'unresolved callback')
    turn_digest = hashlib.sha256()
    turns = 0
    for row in _rows(c, 'qa_turns'):
        turns += 1
        turn_digest.update(bytes.fromhex(_digest(row)))
        _require(row['faq_etag'] is None or row['faq_etag'] in snapshots, 'missing pinned snapshot')
        for scope in (row['inputs'] or {}).get('scope') or []:
            _require(chunks.get(scope[0], {}).get(f'v{scope[1]}'), 'missing pinned index')
        for event, data in row['events']:
            for ref in data.get('sources', []) if event == 'done' else []:
                kind = ref['type']
                original = history[kind].get(ref[kind + '_id'], {}).get(ref['version'])
                _require(original and (kind != 'document' or ref['preview_url'] == original['file_url']),
                         'unresolved historical source')
    return dict(history=history, versions=versions, documents=documents, notices=notices, snapshots=snapshots,
                faq_heads=faq_heads, chunks=chunks, chunk_digest=chunk_digest.hexdigest(),
                turn_count=turns, turn_digest=turn_digest.hexdigest())


def _rows(c, name):
    table = _table(c, name)
    for row in c.execute(select(table).order_by(*table.primary_key.columns)).mappings():
        yield dict(row)


def inventory(engine):
    with engine.connect() as c:
        _target(c)
        return _legacy(c)


def _target(c):
    if c.dialect.name == 'sqlite':
        path = c.exec_driver_sql('PRAGMA database_list').fetchone()[2]
        _require(path, 'an explicitly named SQLite database file is required')
        return str(Path(path).resolve())
    _require(c.dialect.name == 'postgresql', 'expected SQLite or PostgreSQL')
    schema = c.scalar(text('SELECT current_schema()'))
    _require(schema and not schema.startswith('pg_') and schema != 'information_schema'
             and c.engine.url.query.get('options') == '-csearch_path=' + schema,
             'an explicit PostgreSQL target schema is required')
    server = c.execute(text('SELECT inet_server_addr()::text, inet_server_port(), current_database()')).one()
    _require(server[0] and server[1], 'an explicit PostgreSQL TCP target is required')
    return [server[0], server[1], server[2], schema]


def _plan(c, manifest):
    from preflight_ai.modules.qa.sync import validate_item
    from preflight_ai.platform.qa_provider import ProviderError, file_url
    target = _target(c)
    baseline = _legacy(c)
    required_fields = {'cutoff', 'file_origin', 'history', 'faqs', 'documents'}
    _require(isinstance(manifest, dict) and required_fields <= manifest.keys() <= required_fields | {'retired'},
             'invalid manifest fields')
    retired = manifest.get('retired', {'faq': [], 'document': []})
    _require(isinstance(retired, dict) and set(retired) == {'faq', 'document'}, 'invalid retirement list')
    _require(isinstance(manifest['cutoff'], str) and manifest['cutoff'].strip(), 'missing business cutoff')
    origin = manifest['file_origin']
    try:
        _require(isinstance(origin, str), 'invalid file_origin')
        file_url(origin, origin)
    except ProviderError:
        raise ValueError('invalid file_origin') from None
    _require(manifest['history'] == baseline['history'], 'history mapping differs from inventory')
    resources = []
    for kind, name in [('faq', 'faqs'), ('document', 'documents')]:
        rows, seen = manifest[name], set()
        _require(isinstance(rows, list), f'{name} must be an array')
        for row in rows:
            _require(isinstance(row, dict) and type(row.get('enabled')) is bool, 'explicit enabled state required')
            item = _create(kind, row)
            validate_item(kind, item, origin)
            key = item[kind + '_id']
            _require(key not in seen, 'duplicate resource in manifest')
            seen.add(key)
            floor = _floor(kind, key, baseline)
            version = int(item['version'][1:])
            _require(version == floor + 1 and version + row['enabled'] <= 999999999,
                     f'{kind} {key}: invalid create/enable reservation after {floor}')
            content, active, action = item['version'], None, 'create'
            if kind == 'document':
                content, active, action = _document_plan(key, row, baseline)
            elif row['enabled']:
                active = content
            resources.append(dict(kind=kind, id=key, seed=floor, create_version=version,
                                  operation_version=version + row['enabled'], content_version=content,
                                  active_version=active, enabled=row['enabled'], action=action))
        required = set(baseline['history'][kind])
        if kind == 'document':
            required.update(baseline['documents'])
        ids = retired[kind]
        _require(isinstance(ids, list) and all(isinstance(k, str) for k in ids) and len(ids) == len(set(ids))
                 and set(ids) <= required - seen, f'invalid or conflicting retired {kind} IDs')
        for key in ids:
            floor = _floor(kind, key, baseline)
            _require(floor < 999999999, 'retirement high watermark exhausted')
            resources.append(dict(kind=kind, id=key, seed=floor, create_version=None, operation_version=floor + 1,
                                  content_version=None, active_version=None, enabled=False, action='retire'))
        _require(required <= seen | set(ids), f'{kind}: historical IDs absent from manifest: {sorted(required - seen - set(ids))}')
    confirmation = _digest([target, manifest, baseline])
    return {'confirmation': confirmation, 'resources': resources}, baseline


def _floor(kind, key, baseline):
    historical = baseline['history'][kind].get(key, {})
    numbers = [int(tag.lstrip('v')) for tag in historical if re.fullmatch('v?[0-9]+', tag)]
    doc = baseline['documents'].get(key, {}) if kind == 'document' else {}
    return max([0, doc.get('latest_version', 0), doc.get('disabled_through', 0), *numbers])


def _create(kind, row):
    special = {'enabled', 'create_version'}
    if kind == 'document':
        special |= {'reuse_version', 'sha256'}
    _require('create_version' in row and not row.keys() & {'operation', 'version'}, 'invalid create reservation')
    return {k: v for k, v in row.items() if k not in special} | {'operation': 'create', 'version': row['create_version']}


def _document_plan(key, row, baseline):
    versions = baseline['versions'].get(key, {})
    current = baseline['documents'].get(key, {}).get('active_version')
    active = f'v{current}' if current is not None and row['enabled'] else None
    reuse = row.get('reuse_version')
    digest = row.get('sha256')
    if digest is not None:
        _require(isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest), 'invalid SHA-256')
    for old in versions.values():
        if row['file_url'] == old['body'].get('file_url'):
            original_format = old.get('actual_format') or old['body']['file_name'].rpartition('.')[2].lower()
            _require(row['file_name'].rpartition('.')[2].lower() == original_format, 'immutable source format mismatch')
            if digest:
                _require(digest == old['body'].get('sha256'), 'immutable URL has conflicting digests')
    if reuse is None:
        return row['create_version'], active, 'enqueue'
    _require(isinstance(reuse, str) and reuse in versions and digest, 'reuse requires a known version and digest')
    old = versions[reuse]
    _require(old['body'].get('file_url') == row['file_url'] and old['body'].get('sha256') == digest,
             'reuse requires the same immutable URL and SHA-256')
    if old['status'] == 'completed' and baseline['chunks'].get(key, {}).get(reuse):
        return reuse, reuse if row['enabled'] else None, 'reuse'
    _require(old['status'] in ('processing', 'pending'), 'only ready indexes or unfinished jobs may be reused')
    return reuse, active, 'resume'


def plan(engine, manifest):
    with engine.connect() as c:
        return _plan(c, manifest)[0]


def _schema(c):
    if 'status' not in {x['name'] for x in inspect(c).get_columns('qa_index_outbox')}:
        for stmt in DDL.read_text(encoding='utf-8').split(';'):
            if stmt.strip():
                c.exec_driver_sql(stmt)
    ledger.metadata.create_all(c)
    from preflight_ai.platform.qa_turn_store import faq_current
    faq_current.create(c, checkfirst=True)
    AUDIT.create(c)


def apply(engine, manifest, *, confirm, writers_stopped=False, confirm_empty=False):
    _require(writers_stopped is True, 'confirm writers and workers are stopped')
    _require(manifest.get('faqs') or manifest.get('documents') or confirm_empty is True, 'confirm empty inventory')
    with engine.begin() as c:
        if c.dialect.name == 'sqlite':
            c.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            _target(c)
            c.exec_driver_sql('LOCK TABLE ' + ','.join(sorted(OLD)) + ' IN SHARE ROW EXCLUSIVE MODE')
        report, baseline = _plan(c, manifest)
        _require(confirm == report['confirmation'], 'confirmation mismatch: regenerate plan')
        _schema(c)
        from preflight_ai.platform.qa_turn_store import begin_faq_sync, complete_faq_sync, sync_faq_item
        begin_faq_sync(c)
        _retire(c, report['resources'])
        for kind, row, resource in _entries(manifest, report['resources']):
            if resource['seed']:
                ledger.seed_head(c, kind, resource['id'], resource['seed'], 'seed')
            for item in _operations(kind, row):
                if kind == 'faq':
                    result = sync_faq_item(c, item)
                else:
                    def apply_document(conn, payload, previous):
                        _register_document(conn, payload, resource, row)
                    result = ledger.apply_item(c, item, kind, apply_document)
                _require(result['result'] == 'ok', 'migration operation was not accepted')
        complete_faq_sync(c)
        c.execute(AUDIT.insert().values(id=3, manifest=manifest, baseline=baseline, **report))
        return _reconcile(c, manifest)


def _retire(c, resources):
    from preflight_ai.platform.qa_index_store import documents, versions
    for r in resources:
        if r['action'] != 'retire':
            continue
        key = r['id']
        ledger.seed_head(c, r['kind'], key, r['operation_version'], 'delete')
        if r['kind'] == 'document':
            c.execute(documents.update().where(documents.c.document_id == key)
                      .values(enabled=False, deleted=True, active_version=None))
            c.execute(versions.update().where(versions.c.document_id == key, versions.c.status.in_(('processing', 'pending')))
                      .values(status='superseded', lease=None, lease_until=None))


def _entries(manifest, resources):
    by_key = {(r['kind'], r['id']): r for r in resources}
    for kind in ('faq', 'document'):
        for row in manifest[kind + 's']:
            yield kind, row, by_key[kind, row[kind + '_id']]


def _operations(kind, row):
    yield _create(kind, row)
    if row['enabled']:
        yield {kind + '_id': row[kind + '_id'], 'version': f"v{int(row['create_version'][1:]) + 1}",
               'operation': 'enable'}


def _register_document(c, item, resource, row):
    from preflight_ai.platform.qa_index_store import documents, versions
    key = item['document_id']
    doc = documents.update().where(documents.c.document_id == key)
    if item['operation'] == 'enable':
        tag = resource['active_version']
        c.execute(doc.values(enabled=True, active_version=int(tag[1:]) if tag else None))
        return
    version = int(resource['content_version'][1:])
    values = dict(enabled=False, deleted=False, latest_version=version, active_version=None)
    if not c.execute(doc.values(**values)).rowcount:
        c.execute(documents.insert().values(document_id=key, disabled_through=0, **values))
    existing = versions.update().where(versions.c.document_id == key)
    c.execute(existing.where(versions.c.status.in_(('pending', 'processing')), versions.c.version != version)
              .values(status='superseded', lease=None, lease_until=None))
    metadata = dict(display_name=item['file_name'], category=item['category'])
    if resource['action'] == 'enqueue':
        body = {k: row[k] for k in ('file_name', 'file_url', 'sha256') if k in row}
        c.execute(versions.insert().values(document_id=key, version=version, body=body, queued_at=time(),
                                           status='pending', **metadata))
    else:
        if resource['action'] == 'resume':
            metadata.update(status='pending', lease=None, lease_until=None)
        c.execute(existing.where(versions.c.version == version).values(**metadata))


def _reconcile(c, manifest):
    _require(inspect(c).has_table(AUDIT.name), 'migration 003 has not been applied')
    record = c.execute(select(AUDIT)).mappings().one()
    _require(record['manifest'] == manifest, 'manifest differs from confirmed cutoff')
    baseline = record['baseline']
    def check(condition, detail):
        _require(condition, 'reconciliation difference: ' + detail)

    heads = {(r['kind'], r['resource_id']): r for r in _rows(c, 'qa_sync_heads')}
    receipts = {(r['kind'], r['resource_id'], r['version']): r['payload'] for r in _rows(c, 'qa_sync_receipts')}
    faq = {r['faq_id']: r for r in _rows(c, 'qa_faq_current')}
    docs = {r['document_id']: r for r in _rows(c, 'qa_index_documents')}
    versions = {(r['document_id'], r['version']): r for r in _rows(c, 'qa_index_versions')}
    retired = manifest.get('retired', {'faq': [], 'document': []})
    check(len(faq) == len(manifest['faqs']) and len(docs) == len(manifest['documents']) + len(retired['document']),
          'inventory counts')
    check(len(heads) == len(record['resources']), 'resource heads')
    for r in record['resources']:
        if r['action'] == 'retire':
            h = heads.get((r['kind'], r['id']), {})
            check(h.get('version') == r['operation_version'] and h.get('operation') == 'delete', 'retired head')
            if r['kind'] == 'document':
                doc = docs.get(r['id'], {})
                old = baseline['documents'][r['id']]
                check(doc.get('deleted') and not doc['enabled'] and doc['active_version'] is None
                      and all(doc.get(k) == old[k] for k in ('latest_version', 'disabled_through')), 'retired document')
    for kind, row, resource in _entries(manifest, record['resources']):
        key = resource['id']
        ops = list(_operations(kind, row))
        for item in ops:
            check(receipts.pop((kind, key, int(item['version'][1:])), None) == item, 'receipt for ' + key)
        head = heads.get((kind, key), {})
        check(head.get('version') == resource['operation_version'] and head.get('operation') == ops[-1]['operation'],
              'operation head for ' + key)
        if kind == 'faq':
            content = {k: v for k, v in ops[0].items() if k != 'operation'}
            check(faq.get(key) == dict(faq_id=key, content=content, enabled=row['enabled']), 'FAQ ' + key)
        else:
            doc = docs.get(key, {})
            v = int(resource['content_version'][1:])
            active = resource['active_version']
            check(doc.get('latest_version') == v and doc['active_version'] == (int(active[1:]) if active else None)
                  and doc['enabled'] == row['enabled'] and not doc['deleted'], 'pointers for ' + key)
            current = versions.get((key, v), {})
            check(current.get('display_name') == row['file_name'] and current['category'] == row['category']
                  and current['body']['file_url'] == row['file_url'] and current['status'] ==
                  ('completed' if resource['action'] == 'reuse' else 'pending'), 'current index for ' + key)
    resources = {r['id']: r for r in record['resources'] if r['kind'] == 'document'}
    expected_versions = {(key, int(tag[1:])) for key, rows in baseline['versions'].items() for tag in rows}
    expected_versions.update((key, int(r['content_version'][1:])) for key, r in resources.items()
                             if r['content_version'] is not None)
    check(versions.keys() == expected_versions, 'content version inventory')
    for key, rows in baseline['versions'].items():
        resource = resources[key]
        for tag, old in rows.items():
            actual = versions[key, int(tag[1:])]
            check(all(actual.get(k) == old[k] for k in ('body', 'error', 'queued_at', 'dimensions', 'embedding_id')),
                  'immutable version for ' + key)
            resumed = tag == resource['content_version'] and resource['action'] == 'resume'
            superseded = tag != resource['content_version'] and old['status'] in ('pending', 'processing')
            status = 'pending' if resumed else 'superseded' if superseded else old['status']
            check(actual['status'] == status, 'historical job for ' + key)
            check(all(actual.get(k) == (None if resumed or superseded else old[k]) for k in ('lease', 'lease_until')),
                  'historical lease for ' + key)
    check(not receipts, 'unexpected operation receipts')
    check([{k: v for k, v in r.items() if k != 'status'} for r in _rows(c, 'qa_index_outbox')] == baseline['notices'],
          'callback payload or delivery state')
    snapshots = {r['etag']: r['items'] for r in _rows(c, 'qa_faq_snapshots')}
    faq_heads = {r['id']: r for r in _rows(c, 'qa_faq_head')}
    enabled = [faq[k]['content'] for k in sorted(faq) if faq[k]['enabled']]
    check(snapshots.get(faq_heads.get(2, {}).get('etag')) == enabled, 'published FAQ snapshot')
    check(all(faq_heads.get(r['id']) == r for r in baseline['faq_heads'] if r['id'] != 2), 'legacy FAQ head')
    check(all(tag in snapshots and _digest(snapshots[tag]) == digest for tag, digest in baseline['snapshots'].items()),
          'legacy snapshots')
    for name, digest in [('qa_turns', 'turn_digest'), ('qa_index_chunks', 'chunk_digest')]:
        fingerprint = hashlib.sha256()
        for row in _rows(c, name):
            fingerprint.update(bytes.fromhex(_digest(row)))
        check(fingerprint.hexdigest() == baseline[digest], name)
    return {'confirmation': record['confirmation'], 'resources': record['resources']}


def reconcile(engine, manifest):
    with engine.connect() as c:
        return _reconcile(c, manifest)
