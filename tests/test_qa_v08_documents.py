from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from threading import Barrier
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore, versions
from test_qa_knowledge import index  # shared isolated SQLite or PostgreSQL schema


URL = 'https://files.example.test/original'


class Files:
    def __init__(self):
        self.content = {URL: b'original checklist'}
        self.downloads = []
        self.notices = []

    def file(self, url):
        self.downloads.append(url)
        return self.content[url]

    def document_status(self, payload):
        self.notices.append(payload)


def change(op, version, *, url=URL, name='guide.txt', category='manual'):
    item = {'document_id': 'guide', 'operation': op, 'version': f'v{version}'}
    if op in ('create', 'update'):
        item.update(file_url=url, file_name=name, category=category)
    return item


def accept(qa, op, version, **fields):
    assert qa.sync_item(change(op, version, **fields)) == {
        'document_id': 'guide', 'version': f'v{version}', 'result': 'ok'}


def drain(qa):
    while qa.notify_once():
        pass


@pytest.fixture
def system(index):
    files = Files()
    store = IndexStore(index, initialize=True)
    qa = Knowledge(store, provider=files, parser=DocReader(''))
    try:
        yield qa, files
    finally:
        store.close()


def test_metadata_reuses_work_and_freezes_titles_in_new_and_legacy_scopes(system):
    qa, files = system
    batches = []

    def embed(texts):
        batches.append(texts)
        return [[1.0, 0.0] for _ in texts]

    qa.embed = embed
    accept(qa, 'create', 1)
    assert qa.once()
    assert qa.snapshot() is None
    accept(qa, 'enable', 2)
    pinned = json.loads(json.dumps(qa.snapshot()))
    hit, = qa.search(pinned, 'checklist')
    assert (hit['file_name'], hit['version']) == ('guide.txt', 'v1')
    drain(qa)
    notices = list(files.notices)
    for version, name, category in [(3, 'new.txt', 'manual'), (4, 'new.txt', 'guide'), (5, 'last.txt', 'other')]:
        accept(qa, 'update', version, name=name, category=category)
        accept(qa, 'update', version, name=name, category=category)
        assert not qa.once() and not qa.notify_once()
        current, = qa.search(qa.snapshot(), 'checklist')
        assert current == dict(hit, file_name=name)
    assert qa.search(pinned, 'checklist') == qa.search([['guide', 1]], 'checklist') == [hit]
    with qa.store.engine.connect() as conn:
        row, = conn.execute(select(versions.c.actual_format, versions.c.display_name, versions.c.category))
        assert tuple(row) == ('txt', 'last.txt', 'other')
    assert files.downloads == [URL] and batches.count(['[文档: guide.txt]\noriginal checklist']) == 1
    assert files.notices == notices
    accept(qa, 'delete', 6)
    accept(qa, 'enable', 2)
    assert qa.snapshot() is None
    assert qa.search(pinned, 'checklist') == [hit]


def test_same_url_requires_original_extension_without_consuming_version(system):
    qa, files = system
    accept(qa, 'create', 1)
    result = qa.sync_item(change('update', 2, name='guide.pdf'))
    assert result['result'] == 'error' and result['message']
    accept(qa, 'update', 2, name='guide.TXT')
    assert files.downloads == []
    assert qa.once() and not qa.once()
    assert files.downloads == [URL]


def test_claim_persists_processing_before_fetch_and_retries_it_independently(system, index, monkeypatch):
    qa, files = system
    accept(qa, 'create', 1)
    accept(qa, 'enable', 2)
    assert not qa.notify_once()
    clock = [100.0]
    monkeypatch.setattr(IndexStore, '_now', lambda self, conn: clock[0])
    peer = Knowledge(IndexStore(index), provider=files, parser=DocReader(''))
    original_parser = qa.parser
    attempts = []

    def fail_progress_once(payload):
        attempts.append(payload)
        if len(attempts) == 1:
            raise TimeoutError('response lost')

    download = files.file

    def receive_processing_then_download(url):
        assert peer.notify_once()
        return download(url)

    def rename_in_flight(name, data):
        assert name == 'guide.txt'
        accept(peer, 'update', 3, name='In Flight.TXT')
        accept(peer, 'create', 1)
        assert not peer.once()
        return original_parser(name, data)

    files.file = receive_processing_then_download
    files.document_status = fail_progress_once
    qa.parser = rename_in_flight
    try:
        assert qa.once()
        assert [p['status'] for p in attempts] == ['processing']
        assert peer.notify_once() and not peer.notify_once()
        assert attempts[-1] == {'document_id': 'guide', 'version': 'v1', 'status': 'completed'}
        clock[0] += 2
        assert peer.notify_once() and not peer.notify_once()
        assert attempts[0] == attempts[2] == dict(attempts[1], status='processing')
        assert qa.search(qa.snapshot(), 'checklist')[0]['file_name'] == 'In Flight.TXT'
        assert files.downloads == [URL]
    finally:
        peer.store.close()


@pytest.mark.parametrize(('name', 'content'), [
    ('bad.docx', b'PK\x03\x04arbitrary archive bytes'),
    ('bad.doc', b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + bytes(520)),
    ('bad.pdf', b'plain text document'), ('bad.txt', b'%PDF-1.7\nsecret'),
    ('bad.md', b'hello\x00world'), ('bad.txt', b'\xff\xfe'),
])
def test_mismatched_content_is_quarantined_before_parser(system, name, content):
    qa, files = system
    files.content[URL] = content
    parsed = []

    def permissive_parser(name, data):
        parsed.append(name)
        return [{'quote': 'sensitive', 'locator': {'page': 1, 'start_line': 1, 'end_line': 1}}]

    qa.parser = permissive_parser
    accept(qa, 'create', 1, name=name)
    accept(qa, 'enable', 2)
    assert qa.once()
    drain(qa)
    assert not parsed and qa.snapshot() is None
    assert files.notices[-1]['status'] == 'failed'
    assert 'sensitive' not in str(files.notices[-1]['error'])


def test_replacement_metadata_refers_to_latest_even_while_old_index_serves(system):
    qa, files = system
    accept(qa, 'create', 1)
    accept(qa, 'enable', 2)
    assert qa.once()
    pinned = qa.snapshot()
    old, = qa.search(pinned, 'checklist')
    accept(qa, 'update', 3, url=URL + '/missing', name='failed.txt')
    accept(qa, 'update', 4, url=URL + '/missing', name='new-title.txt')
    assert qa.search(qa.snapshot(), 'checklist') == [dict(old, file_name='new-title.txt')]
    assert qa.once() and not qa.once()
    assert qa.search(qa.snapshot(), 'checklist') == [dict(old, file_name='new-title.txt')]
    drain(qa)
    assert files.notices[-1]['error']['code'] == 'FILE_FETCH_FAILED'
    accept(qa, 'update', 5, url=URL + '/missing', category='updated')
    assert not qa.once() and not qa.notify_once()
    accept(qa, 'disable', 6)
    assert qa.snapshot() is None
    accept(qa, 'enable', 7)
    # Re-enabling restores the latest completed version instead of leaving a vacuum while v3 failed.
    assert qa.snapshot() == [['guide', 1, 'guide.txt']]
    # Switching back to the old URL is a replacement relative to the latest accepted one.
    accept(qa, 'update', 8, name='restored.txt')
    assert qa.snapshot() == [['guide', 1, 'guide.txt']]
    assert qa.once() and not qa.once()
    restored, = qa.search(qa.snapshot(), 'checklist')
    assert (restored['version'], restored['file_name']) == ('v8', 'restored.txt')
    assert files.downloads == [URL, URL + '/missing', URL]
    assert qa.search(pinned, 'checklist') == [old]


@pytest.mark.parametrize('during_parse', ['disable', 'delete', 'update'])
def test_disable_completes_but_deleted_or_replaced_work_cannot_publish(system, index, during_parse):
    qa, files = system
    accept(qa, 'create', 1)
    accept(qa, 'enable', 2)
    assert qa.once()
    pinned = qa.snapshot()
    second, third = URL + '/2', URL + '/3'
    files.content.update({second: b'second checklist', third: b'third checklist'})
    accept(qa, 'update', 3, url=second, name='second.txt')
    original_parser = qa.parser
    peer = Knowledge(IndexStore(index), provider=files, parser=original_parser)

    def interrupt(name, data):
        accept(peer, during_parse, 4, url=third, name='third.txt')
        if during_parse == 'update':
            assert peer.snapshot() == pinned
            assert peer.once()
        else:
            assert peer.snapshot() is None
        return original_parser(name, data)

    qa.parser = interrupt
    try:
        assert qa.once() and not peer.once()
        drain(peer)
        statuses = [p['status'] for p in files.notices if p['version'] == 'v3']
        if during_parse == 'disable':
            assert qa.snapshot() is None and statuses == ['processing', 'completed']
            accept(qa, 'enable', 5)
            assert qa.search(qa.snapshot(), 'checklist')[0]['quote'] == 'second checklist'
        elif during_parse == 'delete':
            assert qa.snapshot() is None and statuses == ['processing']
            assert qa.sync_item(change('enable', 5))['result'] == 'error'
        else:
            assert statuses == ['processing']
            assert qa.search(qa.snapshot(), 'checklist')[0]['version'] == 'v4'
        assert qa.search(pinned, 'checklist')[0]['version'] == 'v1'
    finally:
        peer.store.close()


def test_concurrent_create_then_late_identical_replay_after_restart(system, index):
    qa, files = system
    start = Barrier(4, timeout=10)

    def create(_):
        start.wait()
        accept(qa, 'create', 1)

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(create, range(4)))
    accept(qa, 'enable', 2)
    assert qa.once()
    accept(qa, 'delete', 3)
    qa.store.close()
    peer = Knowledge(IndexStore(index), provider=files, parser=DocReader(''))
    try:
        accept(peer, 'create', 1)
        assert peer.sync_item(change('create', 1, category='different'))['result'] == 'error'
        assert not peer.once() and peer.snapshot() is None
        drain(peer)
        assert [p['status'] for p in files.notices] == ['processing', 'completed']
        assert files.downloads == [URL]
    finally:
        peer.store.close()


def test_metadata_rename_updates_fallback_title_without_changing_pinned_turn(system):
    qa, files = system
    accept(qa, 'create', 1)
    accept(qa, 'enable', 2)
    assert qa.once()
    pinned = json.loads(json.dumps(qa.snapshot()))
    replacement = URL + '/replacement'
    files.content[replacement] = b'replacement checklist'
    accept(qa, 'update', 3, url=replacement, name='pending.txt')
    accept(qa, 'update', 4, url=replacement, name='renamed.txt', category='updated')

    current, = qa.search(qa.snapshot(), 'checklist')
    original, = qa.search(pinned, 'checklist')

    assert (current['version'], current['file_name']) == ('v1', 'renamed.txt')
    assert (original['version'], original['file_name']) == ('v1', 'guide.txt')
    with qa.store.engine.connect() as conn:
        titles = dict(conn.execute(select(versions.c.version, versions.c.display_name)).all())
    assert titles == {1: 'renamed.txt', 3: 'renamed.txt'}


def test_office_container_requires_docx_main_part_type(system):
    qa, files = system
    archive = BytesIO()
    with ZipFile(archive, 'w') as package:
        package.writestr('[Content_Types].xml', '<Types><Override ContentType="word-template"/></Types>')
        package.writestr('word/document.xml', '<w:document/>')
    files.content[URL] = archive.getvalue()
    accepted = []

    def parse(name, data):
        accepted.append(name)
        return [{'quote': 'wrong type', 'locator': {}}]

    qa.parser = parse
    accept(qa, 'create', 1, name='fake.docx')
    assert qa.once()
    drain(qa)
    assert accepted == [] and files.notices[-1]['status'] == 'failed'
