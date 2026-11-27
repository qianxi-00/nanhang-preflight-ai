from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from os import getenv
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from preflight_ai.modules.qa.knowledge import Knowledge, KnowledgeError
from preflight_ai.platform.qa_index_store import IndexStore


class Provider:
    def __init__(self):
        self.files = {}
        self.notifications = []

    def publish(self, text, *, name='guide.txt'):
        data = text.encode()
        digest = sha256(data).hexdigest()
        url = f'https://files.example.test/{digest}'
        self.files[url] = data
        return {'file_name': name, 'file_url': url, 'sha256': digest}

    def file(self, url):
        return self.files[url]

    def document_status(self, payload):
        self.notifications.append(payload)


def parse(name, data):
    return [{'quote': line, 'locator': {'format': name.rsplit('.', 1)[1],
                                        'start_line': i, 'end_line': i}}
            for i, line in enumerate(data.decode().splitlines(), 1)]


@pytest.fixture
def index(tmp_path):
    pg_url = getenv('QA_TEST_INDEX_DATABASE_URL')
    if not pg_url:
        yield f'sqlite:///{(tmp_path / "index.sqlite").as_posix()}'
        return
    admin = create_engine(pg_url, hide_parameters=True)
    schema = f'qa_index_test_{uuid4().hex}'
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        url = make_url(pg_url).update_query_dict({'options': f'-csearch_path={schema}'})
        yield url.render_as_string(hide_password=False)
    finally:
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def make_knowledge(index, provider, *, initialize=True, parser=parse, **options):
    store = IndexStore(index, initialize=initialize)
    return Knowledge(store, provider=provider, parser=parser, **options)


def test_processing_is_persistent_and_only_published_index_can_be_found(index):
    provider = Provider()
    data = provider.publish('Release checklist\n演示流程见第二章节。')
    qa = make_knowledge(index, provider)
    processing = {'document_id': 'guide', 'version': 'v1', 'status': 'processing'}
    assert qa.submit('guide', 'v1', data) == (202, processing)
    assert qa.submit('guide', 'v1', data) == (202, processing)
    assert qa.snapshot() is None
    assert qa.notify_once() is False
    qa.store.close()

    qa = make_knowledge(index, provider, initialize=False)
    assert qa.once() is True
    assert qa.once() is False
    assert qa.submit('guide', 'v1', data) == (200, dict(processing, status='completed'))
    scope = json.loads(json.dumps(qa.snapshot()))
    hits = qa.search(scope, '演示流程在哪里')
    assert len(hits) == 1
    chunk_id = hits[0]['chunk_id']
    assert chunk_id
    assert hits == [{'chunk_id': chunk_id, 'document_id': 'guide', 'version': 'v1',
                     'file_name': 'guide.txt', 'preview_url': data['file_url'],
                     'quote': '演示流程见第二章节。',
                     'locator': {'format': 'txt', 'start_line': 2, 'end_line': 2}}]
    assert qa.search(scope, 'unrelated') == []
    assert qa.notify_once() is True
    assert qa.notify_once() is False
    assert provider.notifications == [dict(processing, status='completed')]
    qa.store.close()


def test_version_pin_survives_update_failure_switch_and_delete(index):
    provider = Provider()
    qa = make_knowledge(index, provider)
    first = provider.publish('checklist original')
    broken = provider.publish('checklist broken')
    final = provider.publish('checklist replacement')
    qa.submit('guide', 'v1', first)
    assert qa.once()
    pinned = qa.snapshot()
    qa.submit('guide', 'v2', broken)
    assert qa.snapshot() == pinned
    with pytest.raises(KnowledgeError) as busy:
        qa.submit('guide', 'v10', final)
    assert (busy.value.status, busy.value.code) == (409, 'DOCUMENT_BUSY')

    provider.files[broken['file_url']] = b'corrupt'
    assert qa.once()
    status, receipt = qa.submit('guide', 'v2', broken)
    assert (status, receipt['status'], receipt['error']['code']) == (200, 'failed', 'FILE_FETCH_FAILED')
    assert qa.snapshot() == pinned
    qa.submit('guide', 'v10', final)
    assert qa.once()
    latest = qa.snapshot()
    assert [hit['version'] for hit in qa.search(latest, 'checklist')] == ['v10']
    assert [hit['quote'] for hit in qa.search(pinned, 'checklist')] == ['checklist original']
    qa.disable('guide', 'v2')
    assert qa.snapshot() == latest
    qa.disable('guide', 'v10')
    qa.disable('guide', 'v10')
    assert qa.snapshot() is None
    assert [hit['quote'] for hit in qa.search(latest, 'checklist')] == ['checklist replacement']
    with pytest.raises(KnowledgeError) as disabled:
        qa.submit('guide', 'v10', final)
    assert (disabled.value.status, disabled.value.code) == (409, 'DOCUMENT_VERSION_CONFLICT')
    qa.store.close()


def test_delete_before_submit_tombstones_through_version(index):
    provider = Provider()
    qa = make_knowledge(index, provider)
    qa.disable('guide', 'v10')
    qa.disable('guide', 'v1')
    data = provider.publish('replacement')
    for version in ('v1', 'v9', 'v10'):
        with pytest.raises(KnowledgeError) as disabled:
            qa.submit('guide', version, data)
        assert disabled.value.code == 'DOCUMENT_VERSION_CONFLICT'
    assert qa.once() is False
    assert qa.submit('guide', 'v11', data)[0] == 202
    assert qa.once()
    assert [hit['version'] for hit in qa.search(qa.snapshot(), 'replacement')] == ['v11']
    qa.store.close()


def test_parser_runs_outside_transaction_and_cannot_publish_after_delete(index):
    provider = Provider()
    other = make_knowledge(index, provider)
    data = provider.publish('checklist replacement')

    def parse_and_delete(name, data):
        other.disable('guide', 'v2')
        return parse(name, data)

    qa = make_knowledge(index, provider, initialize=False, parser=parse_and_delete)
    qa.submit('guide', 'v2', data)
    assert qa.once()
    assert qa.snapshot() is None
    assert qa.once() is False
    assert qa.notify_once() is False
    qa.store.close()
    other.store.close()


@pytest.fixture
def advance_clock(monkeypatch):
    tick = [100.0]
    monkeypatch.setattr(IndexStore, '_now', lambda self, conn: tick[0])

    def advance(seconds):
        tick[0] += seconds

    return advance


def test_expired_lease_cannot_override_reclaimed_job(index, advance_clock):
    provider = Provider()
    other = make_knowledge(index, provider, lease_seconds=10)

    def parse_and_lose_lease(name, data):
        assert other.once() is False
        advance_clock(10)
        assert other.once() is True
        return parse(name, b'stale checklist')

    qa = make_knowledge(index, provider, initialize=False, parser=parse_and_lose_lease, lease_seconds=10)
    qa.submit('guide', 'v1', provider.publish('fresh checklist'))
    assert qa.once()
    assert [hit['quote'] for hit in qa.search(qa.snapshot(), 'checklist')] == ['fresh checklist']
    assert qa.notify_once()
    assert qa.notify_once() is False
    assert len(provider.notifications) == 1
    qa.store.close()
    other.store.close()


def test_outbox_retries_original_status_after_restart_without_rebuilding(index, advance_clock):
    class RetryProvider(Provider):
        def document_status(self, payload):
            super().document_status(payload)
            if len(self.notifications) == 1:
                raise TimeoutError('simulated after provider commit')

    provider = RetryProvider()
    qa = make_knowledge(index, provider)
    body = provider.publish('checklist retry notification')
    qa.submit('guide', 'v1', body)
    assert qa.once()
    assert qa.notify_once()
    qa.store.close()

    qa = make_knowledge(index, provider, initialize=False)
    assert qa.once() is False
    assert qa.notify_once() is False
    assert qa.search(qa.snapshot(), 'checklist')
    advance_clock(1)
    assert qa.notify_once()
    assert qa.notify_once() is False
    assert provider.notifications == [qa.submit('guide', 'v1', body)[1]] * 2
    qa.store.close()


@pytest.mark.parametrize(('change', 'status', 'code'), [
    ({'file_name': 'guide.exe'}, 415, 'UNSUPPORTED_FILE_TYPE'),
    ({'file_url': 'http://files.example.test/guide'}, 422, 'INVALID_REQUEST'),
    ({'file_url': 'https:///guide'}, 422, 'INVALID_REQUEST'),
    ({'sha256': 'A' * 64}, 422, 'INVALID_REQUEST'),
    ({'extra': True}, 422, 'INVALID_REQUEST'),
])
def test_submit_rejects_invalid_contract_fields(index, change, status, code):
    provider = Provider()
    qa = make_knowledge(index, provider)
    body = provider.publish('checklist')
    with pytest.raises(KnowledgeError) as failure:
        qa.submit('guide', 'v1', dict(body, **change))
    assert (failure.value.status, failure.value.code) == (status, code)
    assert qa.once() is False
    qa.store.close()


def test_same_version_cannot_change_file_identity(index):
    provider = Provider()
    qa = make_knowledge(index, provider)
    body = provider.publish('checklist')
    qa.submit('guide', 'v1', body)
    with pytest.raises(KnowledgeError) as failure:
        qa.submit('guide', 'v1', dict(body, file_name='renamed.txt'))
    assert (failure.value.status, failure.value.code) == (409, 'DOCUMENT_VERSION_CONFLICT')
    with pytest.raises(KnowledgeError) as malformed:
        qa.disable('guide', 'v01')
    assert (malformed.value.status, malformed.value.code) == (422, 'INVALID_REQUEST')
    qa.store.close()


def test_query_can_find_verifiable_pdf_clause_and_page(index):
    provider = Provider()

    def parse_pdf(name, data):
        return [{'quote': data.decode(), 'locator': {'page': 5, 'section': '应急处置', 'clause': '6.1.2'}}]

    qa = make_knowledge(index, provider, parser=parse_pdf)
    qa.submit('guide', 'v1', provider.publish('%PDF-1.4\nUse a dedicated form.\n%%EOF', name='guide.PDF'))
    assert qa.once()
    hits = qa.search(qa.snapshot(), '6.1.2在哪里？')
    assert [r['locator'] for r in hits] == [{'format': 'pdf', 'page': 5, 'section': '应急处置', 'clause': '6.1.2'}]
    qa.store.close()


def test_bad_locator_and_embedding_are_reported_by_stage(index):
    provider = Provider()
    qa = make_knowledge(index, provider, embed=lambda texts: [[float('nan')]] * len(texts))
    body = provider.publish('%PDF-1.4\nGuide\n%%EOF', name='guide.pdf')
    qa.submit('guide', 'v1', body)
    assert qa.once()
    assert qa.notify_once()
    assert provider.notifications[-1]['error']['code'] == 'PARSE_FAILED'
    body = provider.publish('Guide')
    qa.submit('guide', 'v2', body)
    assert qa.once()
    assert qa.notify_once()
    assert provider.notifications[-1]['error']['code'] == 'INDEX_FAILED'
    assert qa.snapshot() is None
    qa.store.close()


def test_hybrid_search_merges_and_bounds_hits_without_cross_model_scoring(index):
    provider = Provider()

    def vectors(texts):
        return [[1.0, 0.0] if text == 'mask' or text.startswith('oxygen') else [0.0, 1.0] for text in texts]

    qa = make_knowledge(index, provider, embed=vectors, embedding_id='model-a')
    text = '\n'.join(['mask label'] * 20 + ['oxygen equipment'])
    qa.submit('guide', 'v1', provider.publish(text))
    assert qa.once()
    scope = qa.snapshot()
    hits = qa.search(scope, 'mask')
    assert len(hits) == len({hit['chunk_id'] for hit in hits}) == 8
    assert hits[0]['quote'] == 'mask label'
    assert 'oxygen equipment' in [hit['quote'] for hit in hits]

    other = make_knowledge(index, provider, initialize=False, embed=vectors, embedding_id='model-b')
    hits = other.search(scope, 'mask')
    assert len(hits) == 8
    assert all(hit['quote'] == 'mask label' for hit in hits)
    qa.store.close()
    other.store.close()


def test_lexical_scope_without_matching_vectors_does_not_call_embed(index):
    provider = Provider()
    published = make_knowledge(index, provider)
    published.submit('guide', 'v1', provider.publish('release checklist'))
    assert published.once()

    def offline(texts):
        raise RuntimeError('embedding service unavailable')

    qa = make_knowledge(index, provider, initialize=False, embed=offline, embedding_id='new-model')
    assert [hit['quote'] for hit in qa.search(qa.snapshot(), 'checklist')] == ['release checklist']
    qa.store.close()
    published.store.close()


@pytest.mark.parametrize('in_memory', [False, True])
def test_parallel_workers_create_one_version_and_deliver_one_callback(index, in_memory):
    provider = Provider()
    qa = make_knowledge('sqlite:///:memory:' if in_memory else index, provider)
    data = provider.publish('parallel checklist')
    start = Barrier(4, timeout=10)

    def submit_and_work(_):
        start.wait()
        receipt = qa.submit('guide', 'v1', data)
        start.wait()
        return receipt, qa.once(), qa.notify_once()

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(submit_and_work, range(4)))
    qa.store.close()
    assert {receipt[0] for receipt, _, _ in results} == {202}
    assert sum(indexed for _, indexed, _ in results) == 1
    assert sum(notified for _, _, notified in results) == 1
    assert len(provider.notifications) == 1


def test_expired_callback_worker_cannot_reschedule_delivered_notice(index, advance_clock):
    provider = Provider()
    other = make_knowledge(index, provider, lease_seconds=10)

    class StaleProvider:
        def document_status(self, payload):
            assert other.notify_once() is False
            advance_clock(10)
            assert other.notify_once() is True
            raise TimeoutError('original worker finished after renewed delivery')

    qa = make_knowledge(index, StaleProvider(), initialize=False, lease_seconds=10)
    other.submit('guide', 'v1', provider.publish('release checklist'))
    assert other.once()
    assert qa.notify_once()
    advance_clock(60)
    assert other.notify_once() is False
    assert len(provider.notifications) == 1
    qa.store.close()
    other.store.close()
