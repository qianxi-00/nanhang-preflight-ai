import json

import pytest
from sqlalchemy import select

from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_turn_store import TurnStore, faq_head
from test_qa_v08_faq import database, turns


FAQ = {'faq_id': 'f', 'version': 'v1', 'operation': 'create', 'question': '清单？', 'answer': '原文'}
DOC = {'document_id': 'd', 'version': 'v1', 'operation': 'create', 'file_name': 'demo.txt',
       'file_url': 'https://files.example/demo.txt', 'category': '演示'}
MANIFEST = {'faqs': [{'faq_id': 'f', 'content_version': 'v1', 'enabled': True}],
            'documents': [{'document_id': 'd', 'content_version': 'v1', 'enabled': False}]}


@pytest.fixture
def index(database, turns):
    store = IndexStore(database, initialize=True)
    try:
        yield store
    finally:
        store.close()


def test_business_manifest_matches_both_domains_and_publishes_once(turns, index):
    from tools.qa_confirm_faq import reconcile

    assert turns.sync_item(FAQ)['result'] == 'ok'
    assert turns.sync_item({'faq_id': 'f', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
    assert index.sync_item(DOC)['result'] == 'ok'
    assert index.sync_item(dict(DOC, operation='update', version='v2', file_name='renamed.txt'))['result'] == 'ok'
    engine = turns.store.engine
    for bad in (dict(MANIFEST, documents=[]), dict(MANIFEST, faqs=[]),
                dict(MANIFEST, documents=[dict(MANIFEST['documents'][0], content_version='v2')]),
                dict(MANIFEST, faqs=[dict(MANIFEST['faqs'][0], enabled=False)]),
                dict(MANIFEST, faqs=[dict(MANIFEST['faqs'][0], enabled=1)]),
                dict(MANIFEST, documents=MANIFEST['documents'] * 2)):
        with pytest.raises(ValueError):
            reconcile(engine, bad)
    assert turns.store.current_faq() is None
    token = reconcile(engine, MANIFEST)['confirmation']
    # Even a metadata-only change after planning invalidates the captured cutoff.
    assert index.sync_item(dict(DOC, operation='update', version='v3', category='新版'))['result'] == 'ok'
    with pytest.raises(ValueError, match='confirmation'):
        reconcile(engine, MANIFEST, confirm=token)
    assert turns.store.current_faq() is None
    fresh = reconcile(engine, MANIFEST)['confirmation']
    assert reconcile(engine, MANIFEST, confirm=fresh)['ready']
    assert turns.suggest('清单')['items'] == [{'faq_id': 'f', 'version': 'v1', 'question': '清单？'}]


def test_plan_and_confirm_empty_cli_require_explicit_target_and_empty_ack(tmp_path, capsys):
    from tools.qa_confirm_faq import main

    def init(name):
        path = tmp_path / name
        url = f'sqlite:///{path.as_posix()}'
        TurnStore(url, initialize=True).close()
        IndexStore(url, initialize=True).close()
        return path

    manifest = tmp_path / 'cutoff.json'
    manifest.write_text(json.dumps({'faqs': [], 'documents': []}), encoding='utf-8')
    args = ['--manifest', str(manifest), '--sqlite-copy', str(init('first.db'))]
    main(args)
    token = json.loads(capsys.readouterr().out)['confirmation']
    with pytest.raises(SystemExit):
        main(args + ['--confirm', token])
    with pytest.raises(SystemExit):
        main(args[:-1] + [str(init('second.db')), '--confirm', token, '--confirm-empty'])
    main(args + ['--confirm', token, '--confirm-empty'])
    assert json.loads(capsys.readouterr().out)['ready']


def test_confirm_rejects_legacy_schema_before_writing_head(database, turns, index):
    from tools.qa_confirm_faq import reconcile

    engine = turns.store.engine
    with engine.begin() as conn:
        conn.exec_driver_sql('DROP TABLE qa_faq_current')  # the 0.7.3 FAQ schema
    with pytest.raises(ValueError, match='003'):
        reconcile(engine, {'faqs': [], 'documents': []}, confirm='old', confirm_empty=True)
    with pytest.raises(ValueError, match='003'):
        turns.store.begin_faq_sync()
    with engine.connect() as conn:
        assert list(conn.scalars(select(faq_head.c.id))) == [1]
