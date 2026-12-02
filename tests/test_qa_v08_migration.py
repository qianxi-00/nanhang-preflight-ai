"""Exercise the real 0.7.3 schema. QA_TEST_INDEX_DATABASE_URL opts into a fresh PG schema."""
import json
from copy import deepcopy
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

# Frozen legacy definitions, independent of 0.8 runtime metadata.
DDL = '''
CREATE TABLE qa_faq_snapshots (etag VARCHAR PRIMARY KEY, items JSON NOT NULL);
CREATE TABLE qa_faq_head (id INTEGER PRIMARY KEY, etag VARCHAR, revision INTEGER NOT NULL);
CREATE TABLE qa_sessions (id VARCHAR(36) PRIMARY KEY, position INTEGER NOT NULL);
CREATE TABLE qa_turns (session_id VARCHAR(36) REFERENCES qa_sessions(id), request_id VARCHAR(128),
    question JSON NOT NULL, position INTEGER NOT NULL, status VARCHAR(24), created_at FLOAT NOT NULL,
    deadline FLOAT NOT NULL, lease VARCHAR(32), lease_until FLOAT, faq_etag VARCHAR REFERENCES qa_faq_snapshots(etag),
    inputs JSON, events JSON NOT NULL, PRIMARY KEY(session_id, request_id));
CREATE INDEX ix_qa_turns_session_position ON qa_turns(session_id,position);
CREATE TABLE qa_index_documents (document_id VARCHAR(128) PRIMARY KEY, latest_version INTEGER NOT NULL, disabled_through INTEGER NOT NULL, active_version INTEGER);
CREATE TABLE qa_index_versions (document_id VARCHAR(128), version INTEGER, body JSON NOT NULL, status VARCHAR(16) NOT NULL, error JSON, queued_at FLOAT NOT NULL, lease VARCHAR(32), lease_until FLOAT, embedding_id VARCHAR, dimensions INTEGER, PRIMARY KEY(document_id,version));
CREATE TABLE qa_index_chunks (document_id VARCHAR(128), version INTEGER, position INTEGER, quote TEXT NOT NULL, locator JSON NOT NULL, terms TEXT NOT NULL, embedding JSON, PRIMARY KEY(document_id,version,position));
CREATE TABLE qa_index_outbox (document_id VARCHAR(128), version INTEGER, payload JSON NOT NULL, ready_at FLOAT, attempts INTEGER NOT NULL, lease VARCHAR(32), lease_until FLOAT, PRIMARY KEY(document_id,version));
CREATE INDEX ix_qa_index_outbox_ready ON qa_index_outbox(ready_at);
INSERT INTO qa_faq_head (id,revision) VALUES (1,0);
'''


@pytest.fixture
def legacy_db(tmp_path):
    pg = os.getenv('QA_TEST_INDEX_DATABASE_URL')
    admin = None
    schema = 'qa_migration_test_' + uuid4().hex
    if pg:
        url = make_url(pg)
        assert url.host == '127.0.0.1' and url.get_backend_name() == 'postgresql'
        admin = create_engine(url, hide_parameters=True)
        with admin.begin() as c:
            c.execute(CreateSchema(schema))
        url = url.update_query_dict({'options': f'-csearch_path={schema}'})
    else:
        url = f'sqlite:///{(tmp_path / "copy.db").as_posix()}'
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.begin() as c:
            if pg:
                assert c.scalar(text('SELECT current_schema()')) == schema
            for stmt in DDL.split(';'):
                if stmt.strip():
                    c.exec_driver_sql(stmt)
        yield engine
    finally:
        engine.dispose()
        if admin:
            with admin.begin() as c:
                c.execute(DropSchema(schema, cascade=True))
            admin.dispose()


def test_legacy_init_guard_and_empty_confirmation(legacy_db):
    from preflight_ai.platform import qa_migration as migration
    empty = {'cutoff': 'snapshot-17', 'file_origin': 'https://files.test', 'history': {'faq': {}, 'document': {}},
             'faqs': [], 'documents': []}
    with pytest.raises(ValueError, match='003'):
        migration.check_runtime_schema(legacy_db)
    plan = migration.plan(legacy_db, empty)
    with pytest.raises(ValueError, match='empty'):
        migration.apply(legacy_db, empty, confirm=plan['confirmation'], writers_stopped=True)
    assert 'qa_migration_003' not in inspect(legacy_db).get_table_names()
    with pytest.raises(ValueError, match='writers'):
        migration.apply(legacy_db, empty, confirm=plan['confirmation'], confirm_empty=True)
    with pytest.raises(ValueError, match='confirmation'):
        migration.apply(legacy_db, empty, confirm='wrong', confirm_empty=True, writers_stopped=True)
    report = migration.apply(legacy_db, empty, confirm=plan['confirmation'], writers_stopped=True, confirm_empty=True)
    assert report['resources'] == []
    assert migration.reconcile(legacy_db, empty)['resources'] == []
    migration.check_runtime_schema(legacy_db)
    with legacy_db.connect() as c:
        assert c.scalar(text('SELECT etag FROM qa_faq_head WHERE id=2')) is not None
    with pytest.raises(ValueError, match='already'):
        migration.apply(legacy_db, empty, confirm=plan['confirmation'], writers_stopped=True, confirm_empty=True)


FAQ = {'faq_id': 'a', 'version': 'spring', 'question': 'Where?', 'answer': 'Old answer'}
BODY = {'file_name': 'old.pdf', 'file_url': 'https://files.test/immutable-2', 'sha256': 'a' * 64}
ASK = {'session_id': 'c2dabdf0-42fb-4e77-8edf-31100da5d800', 'request_id': 'r', 'question': 'Where?'}
EVENTS = [['progress', {'stage': 'retrieval'}], ['delta', {'text': 'First page.'}],
          ['done', {'request_id': 'r', 'status': 'supported', 'answer': 'First page.', 'uncovered': [],
                    'sources': [{'type': 'faq', 'faq_id': 'a', 'version': 'spring'},
                                {'type': 'document', 'document_id': 'd', 'version': 'v2', 'title': 'old.pdf',
                                 'format': 'pdf', 'page': 1, 'preview_url': BODY['file_url'], 'quote': 'first page'}]}]]


def _insert(c, name, **row):
    c.execute(Table(name, MetaData(), autoload_with=c).insert().values(**row))


@pytest.fixture
def populated(legacy_db):
    with legacy_db.begin() as c:
        _insert(c, 'qa_faq_snapshots', etag='old', items=[FAQ])
        _insert(c, 'qa_faq_snapshots', etag='older', items=[FAQ | {'version': 'v9'}])
        c.exec_driver_sql("UPDATE qa_faq_head SET etag='old', revision=2 WHERE id=1")
        _insert(c, 'qa_sessions', id=ASK['session_id'], position=1)
        _insert(c, 'qa_turns', **ASK, position=1, status='supported', created_at=1, deadline=2, events=EVENTS,
                inputs={'scope': [['d', 2]]}, faq_etag='old')
        _insert(c, 'qa_index_documents', document_id='d', latest_version=7, active_version=2, disabled_through=0)
        _insert(c, 'qa_index_versions', document_id='d', version=2, body=BODY, status='completed',
                queued_at=22, embedding_id='old-model', dimensions=2)
        _insert(c, 'qa_index_versions', document_id='d', version=7, body=BODY | {'file_url': 'https://files.test/7'},
                status='processing', lease='oldlease', lease_until=9999999999, queued_at=77)
        _insert(c, 'qa_index_chunks', document_id='d', version=2, position=0, quote='first page',
                locator={'format': 'pdf', 'page': 1}, terms=' first ', embedding=[0, 1])
        _insert(c, 'qa_index_outbox', document_id='d', version=2, attempts=3, ready_at=1234,
                payload={'document_id': 'd', 'version': 'v2', 'status': 'completed'}, lease='noticelease', lease_until=777)
    return {'cutoff': 'snapshot-17', 'file_origin': 'https://files.test',
            'history': {'faq': {'a': {'spring': FAQ, 'v9': FAQ | {'version': 'v9'}}},
                        'document': {'d': {'v2': BODY, 'v7': BODY | {'file_url': 'https://files.test/7'}}}},
            'faqs': [{'faq_id': 'a', 'create_version': 'v10', 'question': 'Where?', 'answer': 'New answer', 'enabled': True}],
            'documents': [{'document_id': 'd', 'create_version': 'v8', 'file_url': BODY['file_url'],
                           'file_name': 'renamed.pdf', 'category': 'Manual', 'enabled': True, 'reuse_version': 'v2',
                           'sha256': BODY['sha256']}]}


def test_cutover_keeps_history_reuses_index_fences_tasks_and_reconciles(legacy_db, populated):
    from preflight_ai.platform import qa_migration as migration
    from preflight_ai.platform.qa_sync_ledger import apply_item
    manifest = populated
    plan = migration.plan(legacy_db, manifest)
    report = migration.apply(legacy_db, manifest, confirm=plan['confirmation'], writers_stopped=True)
    assert report == migration.reconcile(legacy_db, manifest)
    assert [(r['kind'], r['id'], r['operation_version'], r['content_version'], r['active_version'])
            for r in report['resources']] == [('faq', 'a', 11, 'v10', 'v10'), ('document', 'd', 9, 'v2', 'v2')]
    with legacy_db.begin() as c:
        def rows(name):
            return c.execute(select(Table(name, MetaData(), autoload_with=c))).mappings().all()
        assert rows('qa_turns')[0]['events'] == EVENTS
        assert rows('qa_turns')[0]['inputs'] == {'scope': [['d', 2]]}
        assert {r['etag']: r['items'] for r in rows('qa_faq_snapshots')}['old'] == [FAQ]
        assert rows('qa_faq_current')[0]['content']['answer'] == 'New answer'
        versions = {r['version']: r for r in rows('qa_index_versions')}
        assert set(versions) == {2, 7}
        assert (versions[2]['body'], versions[2]['display_name'], versions[2]['dimensions']) == (BODY, 'renamed.pdf', 2)
        assert (versions[7]['status'], versions[7]['lease']) == ('superseded', None)
        assert rows('qa_index_chunks')[0]['embedding'] == [0, 1]
        notice = rows('qa_index_outbox')[0]
        assert (notice['status'], notice['ready_at'], notice['attempts'], notice['lease']) == ('completed', 1234, 3, 'noticelease')
        audit = rows('qa_migration_003')[0]
        assert audit['manifest'] == manifest and audit['baseline']['versions']['d']['v7']['lease'] == 'oldlease'
        assert apply_item(c, {'faq_id': 'a', 'version': 'v11', 'operation': 'enable'}, 'faq', None)['result'] == 'ok'
        assert apply_item(c, {'faq_id': 'a', 'version': 'v9', 'operation': 'enable'}, 'faq', None)['result'] == 'error'
        assert sorted((r['kind'], r['version']) for r in rows('qa_sync_receipts')) == [('document', 8), ('document', 9), ('faq', 10), ('faq', 11)]
        c.exec_driver_sql('UPDATE qa_index_documents SET active_version=NULL')
    with pytest.raises(ValueError, match='reconciliation'):
        migration.reconcile(legacy_db, manifest)


def test_original_request_replays_identical_sse_before_and_after_003(legacy_db, populated):
    from fastapi.testclient import TestClient
    from preflight_ai.app.qa_api import create_qa_app
    from preflight_ai.app.qa_worker import api_services
    from preflight_ai.platform import qa_migration as migration
    from preflight_ai.platform.config import Settings

    settings = Settings(_env_file=None, qa_database_url=legacy_db.url.render_as_string(hide_password=False),
                        qa_service_token='migration-replay', qa_file_origin=populated['file_origin'])
    expected = ''.join(f'event: {name}\ndata: {json.dumps(data, separators=(",", ":"))}\n\n'
                       for name, data in EVENTS).encode()

    def replay():
        turns, knowledge = api_services(settings)
        try:
            with TestClient(create_qa_app(settings, turns, knowledge)) as api:
                response = api.post('/ask', json=ASK, headers={'Authorization': 'Bearer migration-replay'})
                assert response.status_code == 200
                assert response.headers['content-type'].startswith('text/event-stream')
                return response.content
        finally:
            knowledge.store.close()
            turns.store.close()

    before = replay()
    assert before == expected
    token = migration.plan(legacy_db, populated)['confirmation']
    migration.apply(legacy_db, populated, confirm=token, writers_stopped=True)
    assert replay() == before


@pytest.mark.parametrize('mistake', ['history', 'absent', 'floor', 'reuse', 'category'])
def test_differences_block_before_writes(legacy_db, populated, mistake):
    from preflight_ai.platform import qa_migration as migration
    invalid = deepcopy(populated)
    if mistake == 'history':
        del invalid['history']['faq']['a']['spring']
    elif mistake == 'absent':
        invalid['faqs'] = []
    elif mistake == 'floor':
        invalid['faqs'][0]['create_version'] = 'v9'
    elif mistake == 'reuse':
        invalid['documents'][0]['sha256'] = 'b' * 64
    else:
        invalid['documents'][0]['category'] = ' '
    with pytest.raises(ValueError):
        migration.plan(legacy_db, invalid)
    assert not inspect(legacy_db).has_table('qa_migration_003')


def test_retired_ids_need_business_confirmation_and_can_never_revive(legacy_db, populated):
    from preflight_ai.platform import qa_migration as m
    from preflight_ai.platform.qa_sync_ledger import apply_item
    populated.update(faqs=[], documents=[], retired={'faq': ['a'], 'document': ['d']})
    with pytest.raises(ValueError, match='empty'):
        m.apply(legacy_db, populated, confirm=m.plan(legacy_db, populated)['confirmation'], writers_stopped=True)
    report = m.apply(legacy_db, populated, confirm=m.plan(legacy_db, populated)['confirmation'],
                     writers_stopped=True, confirm_empty=True)
    assert {r['action'] for r in report['resources']} == {'retire'}
    with legacy_db.begin() as c:
        assert apply_item(c, {'document_id': 'd', 'operation': 'create', 'version': 'v9'}, 'document', None)['result'] == 'error'
        assert c.scalar(text('SELECT active_version FROM qa_index_documents')) is None
        assert c.scalar(text('SELECT count(*) FROM qa_index_chunks')) == 1


@pytest.mark.parametrize('tampering', ['body', 'status', 'extra', 'missing', 'latest', 'lease'])
def test_reconcile_checks_every_retired_version_and_watermark(legacy_db, populated, tampering):
    from preflight_ai.platform import qa_migration as migration
    from preflight_ai.platform.qa_index_store import documents, versions

    populated.update(faqs=[], documents=[], retired={'faq': ['a'], 'document': ['d']})
    token = migration.plan(legacy_db, populated)['confirmation']
    migration.apply(legacy_db, populated, confirm=token, writers_stopped=True, confirm_empty=True)
    with legacy_db.begin() as conn:
        version = versions.c.version == 7
        if tampering == 'body':
            conn.execute(versions.update().where(version).values(body=BODY | {'file_name': 'changed.pdf'}))
        elif tampering == 'status':
            conn.execute(versions.update().where(version).values(status='processing'))
        elif tampering == 'extra':
            conn.execute(versions.insert().values(document_id='d', version=9, body=BODY,
                                                  status='processing', queued_at=99))
        elif tampering == 'missing':
            conn.execute(versions.delete().where(version))
        elif tampering == 'latest':
            conn.execute(documents.update().values(latest_version=9))
        else:
            conn.execute(versions.update().where(version).values(lease='rogue-writer', lease_until=9999999999))

    with pytest.raises(ValueError, match='reconciliation difference'):
        migration.reconcile(legacy_db, populated)


def test_format_and_strict_init_gate(legacy_db, populated):
    from preflight_ai.platform import qa_migration as m
    populated['documents'][0]['file_name'] = 'renamed.doc'
    with pytest.raises(ValueError, match='format'):
        m.plan(legacy_db, populated)
    with pytest.raises(ValueError, match='003'):
        m.check_runtime_schema(legacy_db, require_initialized=True)


def test_cli_plan_apply_reconcile_and_target_guard(tmp_path, monkeypatch, capsys):
    from tools import qa_migrate
    path = tmp_path / 'target.sqlite'
    monkeypatch.setenv('QA_MIGRATION_DATABASE_URL', 'sqlite:///wrong.db')
    monkeypatch.setenv('QA_FILE_ORIGIN', 'https://files.test')
    with pytest.raises(ValueError):
        qa_migrate.target_engine(sqlite_copy=path)
    assert not path.exists()
    from sqlalchemy import create_engine
    engine = create_engine(f'sqlite:///{path.as_posix()}')
    with engine.begin() as c:
        for stmt in DDL.split(';'):
            if stmt.strip():
                c.exec_driver_sql(stmt)
    engine.dispose()
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'file_origin': 'https://files.test', 'faqs': [], 'documents': [], 'history':
                                   {'faq': {}, 'document': {}}, 'cutoff': 'empty-0'}), encoding='utf-8')
    args = ['--sqlite-copy', str(path), '--manifest', str(manifest)]
    qa_migrate.main(['plan', *args])
    token = json.loads(capsys.readouterr().out)['confirmation']
    qa_migrate.main(['apply', *args, '--confirm', token, '--writers-stopped', '--confirm-empty'])
    qa_migrate.main(['reconcile', *args])
    assert token in capsys.readouterr().out


def test_cli_rejects_a_manifest_for_another_deployed_file_origin(legacy_db, populated, tmp_path, monkeypatch):
    if legacy_db.dialect.name != 'sqlite':
        pytest.skip('CLI SQLite target check')
    from tools import qa_migrate

    manifest = tmp_path / 'cutoff.json'
    manifest.write_text(json.dumps(populated), encoding='utf-8')
    monkeypatch.setenv('QA_FILE_ORIGIN', 'http://other-files.test')
    with pytest.raises(SystemExit) as failure:
        qa_migrate.main(['plan', '--sqlite-copy', legacy_db.url.database, '--manifest', str(manifest)])
    assert failure.value.code == 2
    assert not inspect(legacy_db).has_table('qa_migration_003')


@pytest.mark.parametrize('port', [None, 5544])
def test_migration_postgres_connection_does_not_inherit_hostaddr_or_port(monkeypatch, port):
    from tools import qa_migrate

    monkeypatch.setenv('PGHOSTADDR', '192.0.2.1')
    monkeypatch.setenv('PGPORT', '9999')
    suffix = f':{port}' if port else ''
    monkeypatch.setenv('QA_MIGRATION_DATABASE_URL', f'postgresql://operator@127.0.0.1{suffix}/synthetic')
    captured = {}

    def engine(url, **kwargs):
        captured.update(url=url, **kwargs)
        return captured

    monkeypatch.setattr(qa_migrate, 'create_engine', engine)
    qa_migrate.target_engine(postgres_schema='qa_synthetic')

    assert captured['url'].port == (port or 5432)
    assert captured['connect_args']['hostaddr'] == '127.0.0.1'
