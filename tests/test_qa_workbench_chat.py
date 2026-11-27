"""Exercise the public workbench routes against a synthetic local library."""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from preflight_ai.modules.qa.knowledge import _record
from preflight_ai.platform.qa_index_store import chunks, documents, metadata, versions
from preflight_ai.platform.qa_turn_store import TurnStore, sessions, turns
from test_qa_workbench import BROWSER, QA, frames, workbench
from tools.qa_workbench.server import create_app


DEMO = BROWSER | {'X-QA-Source': 'demo'}
QUESTION = '回纹是什么？'
QUOTE = '回纹是指线条沿边缘折返，形成首尾相连的纹样。'
SESSION = str(uuid4())


@pytest.fixture
def library(tmp_path):
    path = tmp_path / 'knowledge.db'
    url = 'sqlite:///' + path.as_posix()
    engine = create_engine(url)
    metadata.create_all(engine)  # Index-only databases need no FAQ or conversation tables.
    with engine.begin() as conn:
        for key, enabled, deleted, latest in [('guide', True, False, 2), ('disabled', False, False, 1),
                                               ('deleted', False, True, 1)]:
            conn.execute(documents.insert().values(document_id=key, latest_version=latest, active_version=1,
                                                   enabled=enabled, deleted=deleted, disabled_through=0))
            for version in range(1, latest + 1):
                quote = QUOTE if (key, version) == ('guide', 1) else '云纹是指形似云朵的纹样。'
                conn.execute(versions.insert().values(document_id=key, version=version, queued_at=1,
                    status='completed', display_name='纹样手册.txt',
                    body={'file_name': '原名.txt', 'file_url': 'https://files.invalid/guide.txt'}))
                record = _record({'quote': quote, 'locator': {'start_line': 7, 'end_line': 7}}, 'txt')
                conn.execute(chunks.insert().values(document_id=key, version=version, position=0, **record))
    engine.dispose()
    return path, url


def ask(client, question=QUESTION, request_id='case-1', headers=BROWSER):
    return frames(client.post(QA + '/ask', headers=headers,
                              json={'session_id': SESSION, 'request_id': request_id, 'question': question}))


def test_default_chat_reads_active_library_and_preserves_citation_and_receipt(library):
    path, url = library
    before = path.read_bytes()
    with workbench(create_app(library_url=url)) as client:
        original = ask(client)
        done = original[-1][1]
        assert done['status'] == 'supported', done
        assert done['answer'] == ''.join(data['text'] for event, data in original if event == 'delta')
        source, = done['sources']
        assert (source['document_id'], source['version'], source['title'], source['quote']) == (
            'guide', 'v1', '纹样手册.txt', QUOTE)
        assert (source['format'], source['start_line'], source['end_line']) == ('txt', 7, 7)
        assert [data['stage'] for event, data in original if event == 'progress'] == [
            'faq_match', 'document_search', 'answer_generation']
        assert client.get('/workbench/state', headers=BROWSER).json()['library_chat'] is True
        assert ask(client, '云纹是什么？', 'other')[-1][1]['status'] == 'unsupported'
        assert ask(client, 'xyzzy', 'no-match')[-1][1]['status'] == 'unsupported'
        assert ask(client) == original
    assert path.read_bytes() == before


def test_demo_and_persistent_receipts_history_and_faq_are_separate(library, monkeypatch):
    from tools.qa_workbench import library_chat

    model = library_chat.answer
    histories = []

    def capture(operation, payload, schema):
        histories.append(payload['history'])
        return model(operation, payload, schema)

    monkeypatch.setattr(library_chat, 'answer', capture)
    path, url = library
    store = TurnStore(url, initialize=True)
    faq = dict(faq_id='library-faq', version='v1', question='绣样存放在哪里？', answer='保存在纹样柜。',
               category='样本', keywords=['绣样'])
    store.replace_faq(0, '"synthetic"', [faq])
    # A receipt with the same keys already exists on disk. Only the workbench's local receipts count.
    with store.engine.begin() as conn:
        conn.execute(sessions.insert().values(id=SESSION, position=1))
        conn.execute(turns.insert().values(session_id=SESSION, request_id='case-1', question='旧问题',
                                           position=1, status='supported', created_at=0, deadline=1,
                                           events=[['done', {'answer': '历史资料的答复'}]]))
    store.close()
    before = path.read_bytes()
    with workbench(create_app(library_url=url)) as client:
        state = client.get('/workbench/state', headers=BROWSER).json()
        demo_faq, = state['faq']['items']
        for headers, item in [(BROWSER, faq), (DEMO, demo_faq)]:
            suggestion = client.post(QA + '/suggestions', headers=headers, json={'query': item['question']}).json()
            assert [row['faq_id'] for row in suggestion['items']] == [item['faq_id']]
            done = ask(client, item['question'], headers=headers)[-1][1]
            assert (done['status'], done['answer']) == ('faq_answered', item['answer'])
        assert ask(client, demo_faq['question'], 'cross-source')[-1][1]['status'] == 'unsupported'
        expected = [{'question': faq['question'], 'answer': faq['answer']}]
        assert histories and all(history == expected for history in histories)
        assert ask(client, 'xyzzy', 'demo-no-match', DEMO)[-1][1]['status'] == 'unsupported'
        receipt = state['faq']['receipt']
        item = {key: receipt[key] for key in ('faq_id', 'version')} | {'operation': 'enable'}
        assert client.post(QA + '/sync/faqs', headers=BROWSER, json={'items': [item]}).json() == {'items': [receipt]}
    assert path.read_bytes() == before


def test_existing_receipt_survives_disable_and_restart_discards_chat_history(library):
    _, url = library
    app = create_app(library_url=url)
    with workbench(app) as client:
        receipt = ask(client)
        assert receipt[-1][1]['status'] == 'supported'
        # Emulate an independent publisher turning off all visible documents.
        writer = create_engine(url)
        with writer.begin() as conn:
            conn.execute(documents.update().values(enabled=False, active_version=None))
        writer.dispose()
        assert ask(client) == receipt
        assert ask(client, request_id='after-disable')[-1][1]['status'] == 'unsupported'
    with workbench(app) as restarted:
        assert ask(restarted)[-1][1]['status'] == 'unsupported'


def test_explicit_demo_no_evidence_reaches_unsupported():
    with workbench(create_app()) as client:
        assert ask(client, 'xyzzy', headers=DEMO)[-1][1]['status'] == 'unsupported'
