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

from preflight_ai.modules.qa.knowledge import Knowledge, KnowledgeError, _MAX_RESULTS
from preflight_ai.platform.qa_docreader import ParseError, ReaderUnavailable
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
    assert [hit['quote'] for hit in baseline] == [f'checklist item {i}' for i in range(_MAX_RESULTS)]
    calls = []

    def rerank(query, documents):
        calls.append((query, documents))
        return [float(i) for i in range(len(documents))]  # later candidates score higher

    qa = make_knowledge(index, provider, initialize=False, rerank=rerank)
    hits = qa.search(scope, 'checklist')
    (query, documents), = calls
    assert query == 'checklist' and documents == [f'checklist item {i}' for i in range(24)]
    assert [hit['quote'] for hit in hits] == [f'checklist item {i}' for i in range(23, 23 - _MAX_RESULTS, -1)]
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
    assert len(hits) == len({hit['chunk_id'] for hit in hits}) == _MAX_RESULTS
    assert hits[0]['quote'] == 'mask label'
    assert 'oxygen equipment' in [hit['quote'] for hit in hits]

    other = make_knowledge(index, provider, initialize=False, embed=vectors, embedding_id='model-b')
    hits = other.search(scope, 'mask')
    assert len(hits) == _MAX_RESULTS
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
    assert len(qa.search(qa.snapshot(), 'checklist line 69')) == _MAX_RESULTS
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
    from contextlib import nullcontext
    from preflight_ai.modules.qa.knowledge import _record
    from preflight_ai.platform.qa_index_store import WORKBENCH_FILE_ORIGIN, IndexStore, chunks

    class _LocalIndex(IndexStore):
        include_workbench = True

        def __init__(self, engine):
            self.engine = engine
            self._connection_lock = nullcontext()
            self.postgres = engine.dialect.name == 'postgresql'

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

        local = Knowledge(_LocalIndex(qa.store.engine), provider=None, parser=None)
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


def test_bm25_idf_ranks_rare_aviation_term_above_ubiquitous_term(index):
    provider = Provider()
    qa = make_knowledge(index, provider)  # embed=None, rerank=None pure-keyword mode
    lines = [f'客舱乘务员在客舱运行规定第{i}项中应按常规流程执行。' for i in range(25)]
    lines.append('客舱乘务员在发现充电宝锂电池冒烟时，应立即使用海伦灭火瓶并佩戴防烟面罩。')
    qa.submit('manual', 'v1', provider.publish('\n'.join(lines)))
    assert qa.once()
    scope = qa.snapshot()
    hits = qa.search(scope, '客舱乘务员防烟面罩怎么使用？')
    assert hits
    assert '防烟面罩' in hits[0]['quote']
    assert '海伦灭火瓶' in hits[0]['quote']
    qa.store.close()


def test_bm25_clause_and_section_boosts_prioritize_exact_locator_hits(index):
    provider = Provider()

    def parse_sections(name, data):
        return [
            {
                'quote': '乘务员应按要求检查客舱一般事项，具体要求参见第2.1.1.3条与安全管理相关说明。',
                'locator': {'page': 1, 'section': '总则', 'clause': '1.1'},
            },
            {
                'quote': '客舱乘务员执勤期间须随身携带有效的体检合格证和训练合格证。',
                'locator': {'page': 12, 'section': '执勤资质与证件', 'clause': '2.1.1.3'},
            },
            {
                'quote': '执行紧急任务时须保持客舱秩序并配合机长决策。',
                'locator': {'page': 30, 'section': '应急撤离与安全管理', 'clause': '3.4.1'},
            },
            {
                'quote': '日常运行中涉及应急撤离流程与客舱安全检查要点。',
                'locator': {'page': 5, 'section': '日常勤务', 'clause': '1.8'},
            },
        ]

    qa = make_knowledge(index, provider, parser=parse_sections)
    qa.submit('manual', 'v1', provider.publish('%PDF-1.4\nmanual body\n%%EOF', name='manual.pdf'))
    assert qa.once()
    scope = qa.snapshot()

    clause_hits = qa.search(scope, '2.1.1.3条款规定了什么？')
    assert clause_hits[0]['locator']['clause'] == '2.1.1.3'
    assert clause_hits[0]['locator']['page'] == 12

    section_hits = qa.search(scope, '应急撤离与安全管理')
    assert section_hits[0]['locator']['section'] == '应急撤离与安全管理'
    assert section_hits[0]['locator']['clause'] == '3.4.1'
    qa.store.close()


@pytest.mark.parametrize(('exc_message', 'expected_message'), [
    ('该 PDF 未检测到可提取文本层，疑似扫描件或纯图片 PDF，请先 OCR 后重新上传。',
     '该 PDF 未检测到可提取文本层，疑似扫描件或纯图片 PDF，请先 OCR 后重新上传。'),
    ('暂不支持旧版 .doc 格式，请转换为 .docx 或可选中文本的 .pdf 后上传。',
     '暂不支持旧版 .doc 格式，请转换为 .docx 或可选中文本的 .pdf 后上传。'),
    ('', '未能从文件读取可用正文。'),
    ('internal parser ValueError', '未能从文件读取可用正文。'),
])
def test_parse_error_propagates_specific_chinese_reason_to_callback(index, exc_message, expected_message):
    provider = Provider()

    def failing_parser(name, data):
        raise ParseError(exc_message)

    qa = make_knowledge(index, provider, parser=failing_parser)
    body = provider.publish('%PDF-1.4\nscan\n%%EOF', name='scan.pdf')
    qa.submit('scan', 'v1', body)
    assert qa.once()
    assert qa.notify_once()
    notice = provider.notifications[-1]
    assert notice['status'] == 'failed'
    assert notice['error'] == {'code': 'PARSE_FAILED', 'message': expected_message}
    qa.store.close()


def test_configurable_retrieval_top_k_controls_result_count_with_and_without_reranker(index):
    provider = Provider()
    published = make_knowledge(index, provider)
    published.submit('guide', 'v1', provider.publish('\n'.join(f'checklist item {i}' for i in range(32))))
    assert published.once()
    scope = published.snapshot()

    for top_k in (3, 7, 15):
        qa = make_knowledge(index, provider, initialize=False, retrieval_top_k=top_k)
        try:
            hits = qa.search(scope, 'checklist')
            assert len(hits) == top_k
            assert [hit['quote'] for hit in hits] == [f'checklist item {i}' for i in range(top_k)]
        finally:
            qa.store.close()

    # With reranker enabled: both smaller top_k and top_k > _RERANK_CANDIDATES return exact top_k.
    for top_k, expected_pool in ((4, 24), (26, 26)):
        seen_pools = []

        def rerank(query, documents):
            seen_pools.append(len(documents))
            return [float(i) for i in range(len(documents))]

        qa = make_knowledge(index, provider, initialize=False, rerank=rerank, retrieval_top_k=top_k)
        try:
            hits = qa.search(scope, 'checklist')
            assert seen_pools == [expected_pool]
            assert len(hits) == top_k
            assert [hit['quote'] for hit in hits] == [
                f'checklist item {i}' for i in range(expected_pool - 1, expected_pool - 1 - top_k, -1)
            ]
        finally:
            qa.store.close()

    for bad in (0, -5, True, 2.5, '10'):
        with pytest.raises(ValueError, match='retrieval_top_k'):
            Knowledge(published.store, provider=provider, parser=parse, retrieval_top_k=bad)
    published.store.close()


def test_exceeding_max_chunks_fails_with_clear_chinese_parse_error(index):
    from preflight_ai.modules.qa.knowledge import _MAX_CHUNKS

    provider = Provider()

    def too_many_chunks(name, data):
        return [
            {'quote': f'chunk {i}', 'locator': {'format': 'txt', 'start_line': i, 'end_line': i}}
            for i in range(1, _MAX_CHUNKS + 2)
        ]

    qa = make_knowledge(index, provider, parser=too_many_chunks)
    try:
        qa.submit('huge', 'v1', provider.publish('synthetic large document'))
        assert qa.once()
        assert qa.notify_once()
        notice = provider.notifications[-1]
        assert notice['status'] == 'failed'
        assert notice['error'] == {
            'code': 'PARSE_FAILED',
            'message': '文档切片数超过上限（4096），请拆分文档后上传。',
        }
    finally:
        qa.store.close()


def test_high_compression_docx_is_rejected_before_parsing(index):
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    # 512 KiB of spaces compresses to < 1 KiB (ratio > 500 > 200) without large memory allocation.
    bomb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body><w:p><w:r><w:t>{" " * (512 * 1024)}</w:t></w:r></w:p></w:body>'
        '</w:document>'
    ).encode('utf-8')
    buf = BytesIO()
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', ct_xml)
        zf.writestr('word/document.xml', bomb_xml)
    bomb_bytes = buf.getvalue()

    class RawProvider(Provider):
        def publish_bytes(self, raw, *, name='bomb.docx'):
            digest = sha256(raw).hexdigest()
            url = f'https://files.example.test/{digest}'
            self.files[url] = raw
            return {'file_name': name, 'file_url': url, 'sha256': digest}

    provider = RawProvider()
    parser_calls = []
    qa = make_knowledge(index, provider, parser=lambda name, data: parser_calls.append(name) or [])
    try:
        qa.submit('bomb', 'v1', provider.publish_bytes(bomb_bytes))
        assert qa.once()
        assert qa.notify_once()
        assert parser_calls == []
        notice = provider.notifications[-1]
        assert notice['status'] == 'failed'
        assert notice['error']['code'] == 'PARSE_FAILED'
        assert 'DOCX 正文过大或压缩异常' in notice['error']['message']
    finally:
        qa.store.close()
