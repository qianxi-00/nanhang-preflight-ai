from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event
from os import getenv
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from preflight_ai.modules.qa.turns import TurnError, Turns
from preflight_ai.platform.qa_turn_store import TurnStore, begin_faq_sync, complete_faq_sync, sync_faq_item
from test_qa_turns import FAQ, SESSION, Knowledge, ask, no_model, snapshot


@pytest.fixture
def database(tmp_path):
    url = getenv('QA_TEST_INDEX_DATABASE_URL')
    if not url:
        yield f'sqlite:///{(tmp_path / "faq.sqlite").as_posix()}'
        return
    admin = create_engine(url, hide_parameters=True)
    schema = f'qa_faq_test_{uuid4().hex}'
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        yield make_url(url).update_query_dict({'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    finally:
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


@pytest.fixture
def turns(database):
    store = TurnStore(database, initialize=True)
    try:
        yield Turns(store, knowledge=Knowledge(), model=no_model)
    finally:
        store.close()


def test_cutover_pins_legacy_turn_and_requires_confirmation_even_for_empty_inventory(turns):
    legacy = dict(FAQ, version='pilot-2019')
    turns.refresh_faq(snapshot(legacy))
    turns.submit(ask())

    turns.store.begin_faq_sync()
    with pytest.raises(TurnError) as missing:
        turns.suggest('手册')
    assert missing.value.status == 503
    assert turns.once()
    events = turns.events(SESSION, 'ask-01')
    assert events[-1][1]['sources'] == [{'type': 'faq', 'faq_id': FAQ['faq_id'], 'version': 'pilot-2019'}]
    assert events[-1][1]['answer'] == FAQ['answer']

    turns.submit(ask('during-reconciliation'))
    turns.store.complete_faq_sync()
    turns.store.begin_faq_sync()
    assert turns.once()
    assert turns.events(SESSION, 'during-reconciliation')[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'
    assert turns.suggest('手册') == {'items': []}
    turns.submit(ask())
    assert turns.events(SESSION, 'ask-01') == events


def test_pushed_faq_visibility_and_answers_follow_content_versions(turns):
    create = dict(FAQ, version='v1', operation='create', category='演示')

    def push(operation, version, **fields):
        item = dict(faq_id=FAQ['faq_id'], operation=operation, version=version, **fields)
        assert turns.sync_item(item) == {'faq_id': FAQ['faq_id'], 'version': version, 'result': 'ok'}

    # Under explicit 003 cutover isolation, initial create holds back publishing until complete_faq_sync().
    turns.store.legacy_cutover = True
    push(**{key: value for key, value in create.items() if key != 'faq_id'})
    with pytest.raises(TurnError):
        turns.suggest('手册')
    turns.store.complete_faq_sync()
    turns.store.legacy_cutover = False
    assert turns.suggest('手册') == {'items': []}

    push('enable', 'v2')
    assert turns.suggest('手册')['items'] == [dict(faq_id=FAQ['faq_id'], version='v1', question=FAQ['question'])]
    turns.submit(ask())
    push('update', 'v3', question='新版示例？', answer=' 新内容。\n')
    assert turns.suggest('手册')['items'] == []
    assert turns.suggest('新版示例')['items'][0]['version'] == 'v3'
    assert turns.once()
    old_events = turns.events(SESSION, 'ask-01')
    assert old_events[1] == ('delta', {'text': FAQ['answer']})
    assert old_events[-1][1]['sources'] == [{'type': 'faq', 'faq_id': FAQ['faq_id'], 'version': 'v1'}]

    turns.submit(ask('new', '新版示例？'))
    push('disable', 'v4')
    push('update', 'v5', question='更新了什么？', answer='仅供演示。')
    assert turns.suggest('更新了什么')['items'] == []
    push('enable', 'v6')
    assert turns.suggest('更新了什么')['items'][0]['version'] == 'v5'
    push('delete', 'v7')
    assert turns.once()
    final = turns.events(SESSION, 'new')[-1][1]
    assert (final['answer'], final['sources']) == (' 新内容。\n', [{'type': 'faq', 'faq_id': FAQ['faq_id'], 'version': 'v3'}])
    assert turns.sync_item(create)['result'] == 'ok'
    assert turns.sync_item(dict(create, answer='冲突'))['result'] == 'error'
    assert turns.sync_item(dict(create, version='v8'))['result'] == 'error'
    assert turns.suggest('更新了什么')['items'] == []
    turns.submit(ask())
    assert turns.events(SESSION, 'ask-01') == old_events


def test_failed_inventory_import_rolls_back_snapshot_and_receipts(turns):
    turns.refresh_faq(snapshot(FAQ))
    create = dict(FAQ, version='v1', operation='create', question='导入的问题？')
    enable = dict(faq_id=FAQ['faq_id'], version='v2', operation='enable')
    with pytest.raises(RuntimeError, match='abort import'), turns.store.engine.begin() as conn:
        begin_faq_sync(conn)
        assert sync_faq_item(conn, create)['result'] == 'ok'
        assert sync_faq_item(conn, enable)['result'] == 'ok'
        complete_faq_sync(conn)
        raise RuntimeError('abort import')
    assert turns.suggest('手册')['items'][0]['version'] == FAQ['version']
    # Enable 003 cutover isolation explicitly to verify pre-confirmation holdback.
    turns.store.legacy_cutover = True
    assert turns.sync_item(dict(create, answer='修正导入内容'))['result'] == 'ok'
    assert turns.sync_item(enable)['result'] == 'ok'
    with pytest.raises(TurnError):
        turns.suggest('导入')
    turns.store.complete_faq_sync()
    turns.submit(ask(question='导入的问题？'))
    assert turns.once()
    assert turns.events(SESSION, 'ask-01')[-1][1]['answer'] == '修正导入内容'


def test_concurrent_enable_publishes_both_ids_in_new_turns(database, turns):
    ids = ['faq-a', 'faq-b']
    turns.store.complete_faq_sync()
    start = Barrier(len(ids))

    def enable(faq_id):
        writer = TurnStore(database)
        try:
            assert writer.sync_item(dict(FAQ, faq_id=faq_id, version='v1', operation='create',
                                         question=f'如何查看手册 {faq_id}？'))['result'] == 'ok'
            start.wait(timeout=10)
            return writer.sync_item(dict(faq_id=faq_id, version='v2', operation='enable'))
        finally:
            writer.close()

    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        receipts = list(pool.map(enable, ids))
    assert [r['result'] for r in receipts] == ['ok', 'ok']
    assert {faq['faq_id'] for faq in turns.suggest('手册')['items']} == set(ids)
    for faq_id in ids:
        turns.submit(ask(faq_id, f'如何查看手册 {faq_id}？'))
        assert turns.once()
        assert turns.events(SESSION, faq_id)[-1][1]['sources'] == [{'type': 'faq', 'faq_id': faq_id, 'version': 'v1'}]


@pytest.mark.parametrize('operation', ['suggest', 'turn', 'scoped-turn'])
def test_snapshot_collection_cannot_remove_a_snapshot_between_read_and_pin(database, turns, operation):
    from preflight_ai.modules.qa.knowledge import Knowledge as IndexedKnowledge
    from preflight_ai.platform.qa_index_store import IndexStore

    index = IndexStore(database, initialize=True)
    try:
        if operation == 'scoped-turn':
            turns.knowledge = IndexedKnowledge(index, provider=None, parser=None)
        assert turns.sync_item(dict(FAQ, version='v1', operation='create'))['result'] == 'ok'
        assert turns.sync_item(dict(faq_id=FAQ['faq_id'], version='v2', operation='enable'))['result'] == 'ok'
        turns.store.complete_faq_sync()
        interleaved = []

        def publish_twice(conn, cursor, statement, parameters, context, executemany):
            if (interleaved or not statement.lstrip().startswith('SELECT')
                    or 'icc_ai_qa_faq_head.etag' not in statement or 'icc_ai_qa_faq_snapshot' in statement):
                return
            interleaved.append(True)
            # Publish 6 versions (> recent-5 GC retention) so the initial v2 snapshot is actually collected.
            for version in ('v3', 'v4', 'v5', 'v6', 'v7', 'v8'):
                result = sync_faq_item(conn, dict(FAQ, version=version, operation='update', answer=version))
                assert result['result'] == 'ok'

        event.listen(turns.store.engine, 'after_cursor_execute', publish_twice)
        try:
            if operation == 'suggest':
                assert turns.store.current_faq()[0]['answer'] == 'v8'
            else:
                turns.submit(ask())
                assert turns.once()
                assert turns.events(SESSION, 'ask-01')[-1][1]['answer'] == 'v8'
            assert interleaved == [True]
        finally:
            event.remove(turns.store.engine, 'after_cursor_execute', publish_twice)
    finally:
        index.close()


def test_missing_published_snapshot_rejects_submission_without_waiting_forever(turns):
    from preflight_ai.platform.qa_turn_store import faq_head

    with turns.store.engine.begin() as conn:
        conn.execute(faq_head.update().values(etag='missing-snapshot'))
    with pytest.raises(TurnError) as failure:
        turns.submit(ask())
    assert failure.value.status == 503
    assert turns.store.recorded_question(SESSION, 'ask-01') is None


def test_postgres_gc_waits_for_the_turn_snapshot_reference(database, turns):
    if not turns.store.postgres:
        pytest.skip('QA_TEST_INDEX_DATABASE_URL selects PostgreSQL snapshot pin regression')
    peer = TurnStore(database)
    pinned, release, collecting = Event(), Event(), Event()
    updating = []

    def pause_pin(conn, cursor, statement, parameters, context, executemany):
        if 'FOR KEY SHARE' in statement and not pinned.is_set():
            pinned.set()
            assert release.wait(5)

    def record_collection(conn, cursor, statement, parameters, context, executemany):
        if updating == ['v4'] and statement.startswith('DELETE FROM icc_ai_qa_faq_snapshot'):
            collecting.set()

    def publish():
        for version in ('v3', 'v4'):
            updating[:] = [version]
            assert peer.sync_item(dict(FAQ, version=version, operation='update', answer=version))['result'] == 'ok'

    try:
        turns.sync_item(dict(FAQ, version='v1', operation='create'))
        turns.sync_item(dict(faq_id=FAQ['faq_id'], version='v2', operation='enable'))
        turns.store.complete_faq_sync()
        event.listen(turns.store.engine, 'after_cursor_execute', pause_pin)
        event.listen(peer.engine, 'before_cursor_execute', record_collection)
        with ThreadPoolExecutor(max_workers=2) as pool:
            accepting = pool.submit(turns.submit, ask())
            try:
                assert pinned.wait(5)
                publishing = pool.submit(publish)
                assert collecting.wait(5)
                with pytest.raises(FutureTimeout):
                    publishing.result(0.1)
            finally:
                release.set()
            accepting.result(5)
            publishing.result(5)
        assert turns.once()
        assert turns.events(SESSION, 'ask-01')[-1][1]['answer'] == FAQ['answer']
        assert turns.store.current_faq()[0]['answer'] == 'v4'
    finally:
        release.set()
        event.remove(turns.store.engine, 'after_cursor_execute', pause_pin)
        event.remove(peer.engine, 'before_cursor_execute', record_collection)
        peer.close()
