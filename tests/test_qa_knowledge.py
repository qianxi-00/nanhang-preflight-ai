from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from os import getenv
from threading import Barrier, Event, current_thread
from time import sleep
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.schema import CreateSchema, DropSchema

from preflight_ai.modules.qa.knowledge import Knowledge, KnowledgeError
from preflight_ai.platform.qa_docreader import ReaderUnavailable
from preflight_ai.platform.qa_index_store import IndexStore, documents, versions
from preflight_ai.platform.qa_provider import ProviderUnavailable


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


def test_callback_logs_task_attempt_and_error_type_without_sensitive_details(index, advance_clock, caplog):
    class OfflineProvider(Provider):
        def document_status(self, payload):
            raise TimeoutError('secret URL token body')

    provider = OfflineProvider()
    qa = make_knowledge(index, provider)
    try:
        qa.submit('guide', 'v1', provider.publish('synthetic checklist'))
        assert qa.once()
        for delay in (1, 2, 4):
            assert qa.notify_once() and not qa.notify_once()
            advance_clock(delay)
        messages = [record.getMessage() for record in caplog.records]
        assert len(messages) == 3
        assert all('document_id=guide' in message and 'version=v1' in message and 'TimeoutError' in message
                   and 'secret' not in message for message in messages)
        assert 'attempt=1' in messages[0] and 'attempt=3' in messages[2]
        assert caplog.records[-1].levelname == 'ERROR'
    finally:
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


def test_bad_locator_fails_parsing_but_bad_embeddings_keep_the_lexical_index(index):
    provider = Provider()
    qa = make_knowledge(index, provider, embed=lambda texts: [[float('nan')]] * len(texts), embedding_id='model-a')
    body = provider.publish('%PDF-1.4\nGuide\n%%EOF', name='guide.pdf')
    qa.submit('guide', 'v1', body)
    assert qa.once()
    assert qa.notify_once()
    assert provider.notifications[-1]['error']['code'] == 'PARSE_FAILED'
    body = provider.publish('Guide')
    qa.submit('guide', 'v2', body)
    assert qa.once()
    assert qa.notify_once()
    assert provider.notifications[-1] == {'document_id': 'guide', 'version': 'v2', 'status': 'completed'}
    with qa.store.engine.connect() as conn:
        assert tuple(conn.execute(select(versions.c.embedding_id, versions.c.dimensions)
                                  .where(versions.c.version == 2)).one()) == (None, None)
    assert [hit['quote'] for hit in qa.search(qa.snapshot(), 'guide')] == ['Guide']
    qa.store.close()


def test_query_embedding_failure_falls_back_to_lexical_hits(index):
    provider = Provider()
    qa = make_knowledge(index, provider, embed=lambda texts: [[1.0, 0.0]] * len(texts), embedding_id='model-a')
    qa.submit('guide', 'v1', provider.publish('release checklist\noxygen mask'))
    assert qa.once()
    scope = qa.snapshot()
    assert len(qa.search(scope, 'checklist')) == 2  # the vector route also returns the other chunk

    def offline(texts):
        raise RuntimeError('embedding service unavailable')

    qa.embed = offline
    assert [hit['quote'] for hit in qa.search(scope, 'checklist')] == ['release checklist']
    qa.store.close()


def test_reranker_orders_a_wider_pool_and_failures_keep_the_fused_ranks(index):
    provider = Provider()
    published = make_knowledge(index, provider)
    published.submit('guide', 'v1', provider.publish('\n'.join(f'checklist item {i}' for i in range(30))))
    assert published.once()
    scope = published.snapshot()
    baseline = published.search(scope, 'checklist')
    assert [hit['quote'] for hit in baseline] == [f'checklist item {i}' for i in range(8)]
    calls = []

    def rerank(query, documents):
        calls.append((query, documents))
        return [float(i) for i in range(len(documents))]  # later candidates score higher

    qa = make_knowledge(index, provider, initialize=False, rerank=rerank)
    hits = qa.search(scope, 'checklist')
    (query, documents), = calls
    assert query == 'checklist' and documents == [f'checklist item {i}' for i in range(24)]
    assert [hit['quote'] for hit in hits] == [f'checklist item {i}' for i in range(23, 15, -1)]
    assert qa.search(scope, 'unrelated') == [] and len(calls) == 1
    for broken in (lambda query, documents: 1 / 0, lambda query, documents: [1.0],
                   lambda query, documents: [float('nan')] * len(documents)):
        qa.rerank = broken
        assert qa.search(scope, 'checklist') == baseline
    qa.store.close()
    published.store.close()


def test_backfill_embeds_searchable_versions_once_without_new_work(index):
    provider = Provider()
    lexical = make_knowledge(index, provider)
    for document_id, version, text in [('gone', 'v1', 'gone checklist'), ('guide', 'v1', 'old checklist'),
                                       ('guide', 'v2', 'guide checklist\nshared line')]:
        lexical.submit(document_id, version, provider.publish(text))
        assert lexical.once()
    with lexical.store.engine.begin() as conn:
        conn.execute(update(documents).where(documents.c.document_id == 'gone')
                     .values(deleted=True, enabled=False, active_version=None))
    while lexical.notify_once():
        pass
    notices = list(provider.notifications)
    batches = []

    def embed(texts):
        batches.append(list(texts))
        return [[1.0, float(i)] for i in range(len(texts))]

    qa = make_knowledge(index, provider, initialize=False, embed=embed, embedding_id='model-a')
    assert qa.store.embedding_backlog_count('model-a') == 1
    assert [hit['quote'] for hit in qa.search(qa.snapshot(), 'shared')] == ['shared line'] and batches == []
    assert qa.backfill_embeddings() == {'embedded': 1, 'skipped': 0, 'failed': []}
    assert batches == [['guide checklist', 'shared line']]
    assert qa.backfill_embeddings() == {'embedded': 0, 'skipped': 0, 'failed': []}
    assert qa.store.embedding_backlog_count('model-a') == 0
    assert qa.store.embedding_backlog_count('model-b') == 1
    assert qa.store.set_embeddings('guide', 2, None, 'model-b', [(0, [1.0]), (1, [1.0])]) is False
    with qa.store.engine.connect() as conn:
        rows = conn.execute(select(versions.c.document_id, versions.c.version, versions.c.status,
                                   versions.c.embedding_id, versions.c.dimensions)
                            .order_by(versions.c.document_id, versions.c.version)).all()
    assert [tuple(row) for row in rows] == [('gone', 1, 'completed', None, None), ('guide', 1, 'completed', None, None),
                                            ('guide', 2, 'completed', 'model-a', 2)]
    # The query vector [1, 0] now also finds the first chunk; text, locators and callbacks are unchanged.
    assert [hit['quote'] for hit in qa.search(qa.snapshot(), 'shared')] == ['shared line', 'guide checklist']
    assert provider.notifications == notices and not qa.once() and not qa.notify_once()

    broken = make_knowledge(index, provider, initialize=False, embed=lambda texts: 1 / 0, embedding_id='model-b')
    assert broken.backfill_embeddings() == {'embedded': 0, 'skipped': 0, 'failed': ['guide/v2']}
    for store in (broken.store, qa.store, lexical.store):
        store.close()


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


def test_long_jobs_renew_their_lease_between_steps(index, advance_clock):
    provider = Provider()

    def slow_embed(texts):
        advance_clock(8)  # Each batch takes most of the 10 s lease.
        return [[1.0, 0.0] for _ in texts]

    qa = make_knowledge(index, provider, lease_seconds=10, embed=slow_embed, embedding_id='synthetic')
    qa.submit('guide', 'v1', provider.publish('\n'.join(f'checklist line {i}' for i in range(70))))
    assert qa.once()
    assert qa.once() is False
    with qa.store.engine.connect() as conn:
        assert conn.execute(select(versions.c.status, versions.c.embedding_id)).one() == ('completed', 'synthetic')
    assert len(qa.search(qa.snapshot(), 'checklist line 69')) == 8
    qa.store.close()


def test_job_that_can_no_longer_become_current_is_ended_not_reclaimed(index, advance_clock):
    provider = Provider()
    qa = make_knowledge(index, provider, lease_seconds=10)
    original = {key: value for key, value in provider.publish('old checklist').items() if key != 'sha256'}
    assert qa.sync_item({'document_id': 'guide', 'operation': 'create', 'version': 'v1', 'category': '演示',
                         **original})['result'] == 'ok'
    assert qa.sync_item({'document_id': 'guide', 'operation': 'delete', 'version': 'v2'})['result'] == 'ok'
    # A leftover 0.7.3 writer can still queue work for the deleted document.
    assert qa.store.submit('guide', 3, provider.publish('late checklist')) == ('processing', None)
    assert qa.once()
    advance_clock(11)
    assert qa.once() is False
    with qa.store.engine.connect() as conn:
        assert dict(conn.execute(select(versions.c.version, versions.c.status)).all()) == {
            1: 'superseded', 3: 'superseded'}
    assert qa.snapshot() is None
    qa.store.close()


def test_temporary_outages_are_retried_before_a_version_fails(index, advance_clock):
    class FlakyFiles(Provider):
        flaky, outages = None, 1

        def file(self, url):
            if url == self.flaky and self.outages:
                self.outages -= 1
                raise ProviderUnavailable('文档原件暂不可用。')
            return super().file(url)

    attempts = []

    def reader(name, data):
        attempts.append(name)
        if name == 'broken.txt':
            raise ReaderUnavailable('文档解析请求失败。')
        return parse(name, data)

    provider = FlakyFiles()
    qa = make_knowledge(index, provider, parser=reader)
    guide = provider.publish('checklist recovered')
    provider.flaky = guide['file_url']
    qa.submit('guide', 'v1', guide)
    qa.submit('broken', 'v1', provider.publish('checklist unreadable', name='broken.txt'))

    def states():
        with qa.store.engine.connect() as conn:
            return {row.document_id: (row.status, row.error) for row in conn.execute(
                select(versions.c.document_id, versions.c.status, versions.c.error))}

    assert qa.once() and qa.once()
    assert qa.once() is False  # Both wait 30 s before their next attempt.
    assert states() == {
        'guide': ('processing', {'code': 'FILE_FETCH_FAILED', 'message': '未能读取或校验文件原件。', 'attempts': 1}),
        'broken': ('processing', {'code': 'PARSE_FAILED', 'message': '未能从文件读取可用正文。', 'attempts': 1}),
    }
    for delay in (30, 60, 120):
        advance_clock(delay)
        while qa.once():
            pass
    assert states() == {'guide': ('completed', None),
                        'broken': ('failed', {'code': 'PARSE_FAILED', 'message': '未能从文件读取可用正文。'})}
    assert (attempts.count('broken.txt'), attempts.count('guide.txt')) == (4, 1)
    assert [hit['document_id'] for hit in qa.search(qa.snapshot(), 'checklist')] == ['guide']
    qa.store.close()


def test_index_lease_is_renewed_while_one_parser_call_is_still_running(index):
    started, released = Event(), Event()
    provider = Provider()

    def blocked_parser(name, data):
        started.set()
        assert released.wait(5)
        return parse(name, data)

    qa = make_knowledge(index, provider, parser=blocked_parser, lease_seconds=0.3)
    peer = make_knowledge(index, provider, initialize=False, lease_seconds=0.3)
    try:
        qa.submit('first', 'v1', provider.publish('first checklist'))
        qa.submit('later', 'v1', provider.publish('later checklist'))
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(qa.once)
            try:
                assert started.wait(5)
                sleep(0.5)
                assert peer.once()
                with peer.store.engine.connect() as conn:
                    assert conn.scalar(select(versions.c.status).where(
                        versions.c.document_id == 'later')) == 'completed'
            finally:
                released.set()
            assert task.result(5)
        with qa.store.engine.connect() as conn:
            assert set(conn.scalars(select(versions.c.status))) == {'completed'}
    finally:
        released.set()
        peer.store.close()
        qa.store.close()


@pytest.mark.parametrize('operation', ['snapshot', 'retrieval', 'backfill'])
def test_formal_retrieval_and_backfill_exclude_workbench_originals(index, operation):
    from preflight_ai.modules.qa.knowledge import _record
    from preflight_ai.platform.qa_index_store import WORKBENCH_FILE_ORIGIN, chunks
    from tools.qa_workbench.library_chat import LibraryIndex

    qa = make_knowledge(index, Provider())
    try:
        with qa.store.engine.begin() as conn:
            for document_id, origin in [('formal', 'https://files.test'), ('local', WORKBENCH_FILE_ORIGIN)]:
                conn.execute(documents.insert().values(document_id=document_id, latest_version=1,
                    disabled_through=0, active_version=1, enabled=True))
                conn.execute(versions.insert().values(document_id=document_id, version=1, status='completed',
                    queued_at=0, body={'file_name': 'synthetic.txt', 'file_url': origin + '/synthetic.txt'}))
                record = _record({'quote': document_id + ' checklist',
                                  'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1}}, 'txt')
                conn.execute(chunks.insert().values(document_id=document_id, version=1, position=0, **record))

        local = Knowledge(LibraryIndex(qa.store.engine), provider=None, parser=None)
        assert {row[0] for row in local.snapshot()} == {'formal', 'local'}
        if operation == 'snapshot':
            assert [row[0] for row in qa.snapshot()] == ['formal']
            with qa.store.engine.connect() as conn:
                assert list(conn.scalars(qa.snapshot_query())) == ['formal']
        elif operation == 'retrieval':
            hits = qa.search([['formal', 1], ['local', 1]], 'checklist')
            assert [row['document_id'] for row in hits] == ['formal']
            assert len(local.search(local.snapshot(), 'checklist')) == 2
        else:
            assert qa.store.embedding_backlog_count('synthetic-model') == 1
    finally:
        qa.store.close()


def test_finished_index_does_not_wait_forever_for_a_blocked_heartbeat(index, monkeypatch):
    blocked, released, ended = Event(), Event(), Event()
    provider = Provider()

    def parser(name, data):
        assert blocked.wait(5)
        return parse(name, data)

    qa = make_knowledge(index, provider, parser=parser, lease_seconds=0.3)
    original = qa.store.renew

    def renew(*args):
        if current_thread().name.startswith('index-body'):
            return original(*args)
        blocked.set()
        try:
            assert released.wait(5)
            return original(*args)
        finally:
            ended.set()

    monkeypatch.setattr(qa.store, 'renew', renew)
    try:
        qa.submit('guide', 'v1', provider.publish('synthetic checklist'))
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='index-body') as pool:
            task = pool.submit(qa.once)
            try:
                assert task.result(2)
            finally:
                released.set()
                assert ended.wait(5)
        assert qa.search(qa.snapshot(), 'checklist')
    finally:
        released.set()
        qa.store.close()


@pytest.mark.parametrize('kind', ['index', 'turn'])
def test_postgres_heartbeat_has_a_bounded_row_lock_wait(index, kind):
    from preflight_ai.platform.qa_turn_store import TurnStore, turns as turn_rows

    provider = Provider()
    qa = make_knowledge(index, provider)
    turn_store = None
    try:
        if not qa.store.postgres:
            pytest.skip('QA_TEST_INDEX_DATABASE_URL selects PostgreSQL row lock regression')
        if kind == 'turn':
            turn_store = TurnStore(index, initialize=True)
            turn_store.submit('session', 'request', 'synthetic', {}, 10, lambda _: [])
            store, table = turn_store, turn_rows
            claim = store.claim(3, lambda _: [])
        else:
            qa.submit('guide', 'v1', provider.publish('synthetic checklist'))
            store, table = qa.store, versions
            claim = store.claim(3)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.engine.begin() as blocker:
                blocker.execute(select(table).with_for_update()).all()
                task = pool.submit(store.renew, claim, 3)
                with pytest.raises(SQLAlchemyError):
                    task.result(2)
    finally:
        if turn_store is not None:
            turn_store.close()
        qa.store.close()
