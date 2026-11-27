from concurrent.futures import ThreadPoolExecutor
from threading import Event

from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore
from test_qa_turns import FAQ, SESSION, ask, no_model
from test_qa_v08_documents import Files, accept
from test_qa_v08_faq import database, turns


def test_turn_does_not_combine_withdrawn_document_with_later_faq_snapshot(database, turns, monkeypatch):
    store = IndexStore(database, initialize=True)
    pending, released = Event(), Event()
    submit = turns.store.submit

    def pause_at_acceptance(*args, **kwargs):
        pending.set()
        assert released.wait(10)
        return submit(*args, **kwargs)

    try:
        knowledge = Knowledge(store, provider=Files(), parser=DocReader(''))
        service = Turns(turns.store, knowledge=knowledge, model=no_model)
        accept(knowledge, 'create', 1)
        assert knowledge.once()
        accept(knowledge, 'enable', 2)
        assert knowledge.snapshot() == [['guide', 1, 'guide.txt']]
        faq = dict(FAQ, version='v1', operation='create')
        assert service.sync_item(faq)['result'] == 'ok'
        assert service.sync_item(dict(faq_id=FAQ['faq_id'], version='v2', operation='enable'))['result'] == 'ok'
        service.store.complete_faq_sync()
        monkeypatch.setattr(service.store, 'submit', pause_at_acceptance)
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(service.submit, ask())
            try:
                assert pending.wait(10)
                accept(knowledge, 'disable', 3)
                assert service.sync_item(dict(faq_id=FAQ['faq_id'], version='v3', operation='disable'))['result'] == 'ok'
            finally:
                released.set()
            task.result(10)
        assert service.once()
        final = service.events(SESSION, 'ask-01')[-1][1]
        assert final.get('error', {}).get('code') == 'KNOWLEDGE_NOT_READY', final
    finally:
        store.close()
