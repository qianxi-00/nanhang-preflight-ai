from io import BytesIO
import json
from threading import Barrier, Event, Thread
from time import monotonic, sleep
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError

from preflight_ai.app.qa_api import create_qa_app
from preflight_ai.app.qa_worker import _embeddings, _loop, api_services, serve
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import TurnError, Turns
from preflight_ai.platform import qa_docreader
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader, ParseError, _absorb_short_units
from preflight_ai.platform.qa_index_store import IndexStore, chunks as chunk_table, outbox as outbox_table
from preflight_ai.platform.qa_provider import ProviderError, QaProvider, file_url, http_url
from preflight_ai.platform.qa_sync_ledger import WakeSignal
from preflight_ai.platform.qa_turn_store import TurnStore, index_snapshots, turns as turns_table
from test_qa_turns import EVIDENCE, FAQ, SESSION, Knowledge as StubKnowledge, ask, no_model, snapshot


def _make_docx_bytes(body_xml: str, extra_entries: dict[str, bytes] | None = None) -> bytes:
    buf = BytesIO()
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED) as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        zf.writestr(
            'word/document.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{body_xml}</w:body></w:document>',
        )
        for name, content in (extra_entries or {}).items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_index_snapshots_dedup_and_narrow_events_projection(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "snap.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        scope = [[f'doc-{i}', 1, f'manual-{i}.pdf'] for i in range(200)]
        t = Turns(store, knowledge=StubKnowledge(scope=scope), model=no_model)
        t.refresh_faq(snapshot())
        t.submit(ask('r1', '问题一？'))
        with store.engine.connect() as conn:
            stored_inputs = conn.scalar(select(turns_table.c.inputs).where(turns_table.c.request_id == 'r1'))
            snap_count = conn.scalar(select(index_snapshots.c.snapshot_id))
        assert set(stored_inputs) == {'snapshot_id'}
        assert snap_count == stored_inputs['snapshot_id']

        # Backward compatibility: manually insert an old inline-scope turn row and claim both.
        claim = store.claim(30, qa_turns._timeout)
        assert claim['inputs'] == {'scope': scope}

        # Verify events() never queries the heavy `inputs` column.
        executed_sql = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            executed_sql.append(statement)

        event.listen(store.engine, 'before_cursor_execute', capture)
        try:
            ev = t.events(SESSION, 'r1')
            assert ev == [('progress', {'stage': 'faq_match'})]
        finally:
            event.remove(store.engine, 'before_cursor_execute', capture)
        assert executed_sql and all('inputs' not in sql.lower() for sql in executed_sql)
    finally:
        store.close()


def test_sse_emits_structured_error_event_on_db_failure(tmp_path):
    class FailingEventsTurns:
        def submit(self, body):
            pass

        def events(self, session_id, request_id):
            raise TurnError(503, 'SERVICE_UNAVAILABLE', '知识问答暂不可用，请稍后重试。')

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / "sse.db").as_posix()}',
        qa_enabled=True,
        qa_service_token='qa-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
    )
    app = create_qa_app(settings, FailingEventsTurns(), None)
    with TestClient(app, headers={'Authorization': 'Bearer qa-tok'}) as client:
        resp = client.post('/ask', json=ask())
        assert resp.status_code == 200
        lines = resp.text.strip().splitlines()
        assert lines[0] == 'event: error'
        payload = json.loads(lines[1].removeprefix('data: '))
        assert payload['code'] == 'SERVICE_UNAVAILABLE'


def test_sync_faqs_batch_is_atomic_when_publish_fails(tmp_path, monkeypatch):
    from preflight_ai.platform import qa_turn_store

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / "atomic_faq.db").as_posix()}',
        qa_enabled=True,
        qa_service_token='qa-tok',
        qa_provider_token='prov-tok',
        qa_file_origin='https://files.example',
    )
    turns, knowledge = api_services(settings)
    turns.store.initialize()
    knowledge.store.initialize()
    turns.store.complete_faq_sync()
    try:
        orig_publish = qa_turn_store._publish_faq

        def boom(*args, **kwargs):
            raise OperationalError('SELECT 1', {}, Exception('disk full'))

        monkeypatch.setattr(qa_turn_store, '_publish_faq', boom)
        with TestClient(create_qa_app(settings, turns, knowledge), headers={'Authorization': 'Bearer qa-tok'}) as api:
            items = [
                {'faq_id': 'f1', 'version': 'v1', 'operation': 'create', 'question': '如何检查氧气瓶？', 'answer': '核对压力表。'},
                {'faq_id': 'f1', 'version': 'v2', 'operation': 'enable'},
            ]
            assert api.post('/sync/faqs', json={'items': items}).status_code == 503

        # Restore publish: because the failed batch rolled back atomically, retrying the same batch publishes cleanly!
        monkeypatch.setattr(qa_turn_store, '_publish_faq', orig_publish)
        with TestClient(create_qa_app(settings, turns, knowledge), headers={'Authorization': 'Bearer qa-tok'}) as api:
            res = api.post('/sync/faqs', json={'items': items})
            assert res.status_code == 200
            assert [r['result'] for r in res.json()['items']] == ['ok', 'ok']
            sug = api.post('/suggestions', json={'query': '氧气瓶'})
            assert [it['faq_id'] for it in sug.json()['items']] == ['f1']
    finally:
        turns.store.close()
        knowledge.store.close()


def test_sync_documents_ledger_orders_retry_before_origin_validation(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "ledger.db").as_posix()}', initialize=True)
    try:
        v1 = {'document_id': 'doc', 'operation': 'create', 'version': 'v1',
              'file_name': 'a.txt', 'file_url': 'https://old.example/a.txt', 'category': '手册'}
        assert store.sync_item(v1)['result'] == 'ok'
        called = []
        v3 = dict(v1, operation='update', version='v3', file_url='https://other.example/c.txt')
        res = store.sync_item(v3, validate_new=lambda: called.append(True))
        assert res == {'document_id': 'doc', 'version': 'v3', 'result': 'retry', 'expected_version': 'v2'}
        assert called == []
    finally:
        store.close()


def test_heartbeats_survive_transient_db_errors(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "hb.db").as_posix()}'
    turn_store = TurnStore(dsn, initialize=True)
    index_store = IndexStore(dsn, initialize=True)
    try:
        t_calls = []

        class FlakyTurnStore:
            def renew(self, claim, lease_seconds):
                t_calls.append(len(t_calls) + 1)
                if len(t_calls) <= 2:
                    raise OperationalError('UPDATE', {}, Exception('transient blip'))

        t = Turns(FlakyTurnStore(), knowledge=StubKnowledge(), model=no_model, lease_seconds=0.15)
        with t._heartbeat({'session_id': SESSION, 'request_id': 'r1', 'lease': 'abc'}):
            deadline = monotonic() + 3.0
            while len(t_calls) < 3 and monotonic() < deadline:
                sleep(0.02)
        assert len(t_calls) >= 3

        k_calls = []

        class FlakyIndexStore:
            def renew(self, claim, lease_seconds):
                k_calls.append(len(k_calls) + 1)
                if len(k_calls) <= 2:
                    raise OperationalError('UPDATE', {}, Exception('transient blip'))
                return True

        k = Knowledge(FlakyIndexStore(), provider=None, parser=None, lease_seconds=0.15)
        with k._heartbeat({'document_id': 'd', 'version': 1, 'lease': 'abc'}):
            deadline = monotonic() + 3.0
            while len(k_calls) < 3 and monotonic() < deadline:
                sleep(0.02)
        assert len(k_calls) >= 3
    finally:
        turn_store.close()
        index_store.close()


def test_version_vacuum_fix_superseded_cleanup_and_outbox_dead_letter(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "idx.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    store.max_outbox_attempts = 3
    files = {'https://files.example/v1.txt': b'alpha checklist', 'https://files.example/v2.txt': b'beta checklist'}

    class P:
        def file(self, url):
            return files[url]

        def document_status(self, payload):
            raise RuntimeError('downstream 500')

    qa = Knowledge(store, provider=P(), parser=DocReader(''))
    try:
        assert qa.sync_item({'document_id': 'd', 'operation': 'create', 'version': 'v1',
                             'file_name': 'a.txt', 'file_url': 'https://files.example/v1.txt', 'category': 'c'})['result'] == 'ok'
        assert qa.once()
        assert qa.sync_item({'document_id': 'd', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        assert qa.snapshot() == [['d', 1, 'a.txt']]
        # Pending update + disable + enable must restore v1 instead of vacuum None.
        assert qa.sync_item({'document_id': 'd', 'operation': 'update', 'version': 'v3',
                             'file_name': 'b.txt', 'file_url': 'https://files.example/v2.txt', 'category': 'c'})['result'] == 'ok'
        assert qa.sync_item({'document_id': 'd', 'operation': 'disable', 'version': 'v4'})['result'] == 'ok'
        assert qa.snapshot() is None
        assert qa.sync_item({'document_id': 'd', 'operation': 'enable', 'version': 'v5'})['result'] == 'ok'
        assert qa.snapshot() == [['d', 1, 'a.txt']]

        # Check precomputed chunk_count & total_chars on icc_ai_qa_version.
        with store.engine.connect() as conn:
            row = conn.execute(text(
                "SELECT chunk_count, total_chars FROM icc_ai_qa_version WHERE document_id='d' AND version=1"
            )).one()
        assert row == (1, len('alpha checklist'))

        # Verify outbox dead-letter stops retrying after max_outbox_attempts (both processing & completed notices).
        from time import time as real_time
        clock = [real_time() + 10.0]
        store._now = lambda conn: clock[0]
        for _ in range(6):
            claim = store.claim_notice(30)
            assert claim is not None
            store.finish_notice(claim, delivered=False)
            clock[0] += 120
        assert store.claim_notice(30) is None
        with store.engine.connect() as conn:
            dead_rows = conn.execute(select(outbox_table.c.ready_at, outbox_table.c.attempts).where(
                outbox_table.c.document_id == 'd', outbox_table.c.version == 1,
            )).all()
        assert len(dead_rows) == 2
        assert all(ready_at is None and attempts == 3 for ready_at, attempts in dead_rows)
    finally:
        store.close()


def test_provider_ssrf_metadata_block_and_primary_origin_token_isolation():
    for blocked in (
        'http://169.254.169.254/latest/meta-data/',
        'http://100.100.100.200/latest/meta-data/',
        'http://metadata.google.internal/computeMetadata/v1/',
        'http://0.0.0.0:8080/a.pdf',
        'https://files.example/../../etc/passwd',
        'https://files.example/%2e%2e/secret',
    ):
        with pytest.raises(ProviderError):
            http_url(blocked)
        with pytest.raises(ProviderError):
            file_url(blocked, 'http://169.254.169.254,https://files.example')

    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get('authorization')))
        return httpx.Response(200, content=b'ok')

    settings = Settings(
        _env_file=None,
        qa_provider_base_url='https://biz.example',
        qa_provider_token='prov-tok',
        qa_file_origin='https://primary.example,https://secondary.example',
        qa_file_token='primary-secret',
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(settings, client=client)
        assert provider.file('https://primary.example/a.pdf') == b'ok'
        assert provider.file('https://secondary.example/b.pdf') == b'ok'
    assert seen == [
        ('primary.example', 'Bearer primary-secret'),
        ('secondary.example', None),
    ]


def test_docreader_hardening_depth_pdf_timeout_and_linear_absorb(monkeypatch):
    # Deep XML nesting raises ParseError instead of RecursionError.
    nested = '<w:sdt><w:sdtContent>' * 80 + '<w:p><w:r><w:t>deep</w:t></w:r></w:p>' + '</w:sdtContent></w:sdt>' * 80
    deep_docx = _make_docx_bytes(nested)
    reader = DocReader('')
    with pytest.raises(ParseError, match='嵌套层级过深'):
        reader('deep.docx', deep_docx)

    # Pure prose PDF skips find_tables() via get_drawings() pre-check.
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), 'Cabin safety briefing checklist item one two three four five six.')
    prose_pdf = doc.tobytes()
    doc.close()

    find_tables_calls = []
    orig_find_tables = pymupdf.Page.find_tables

    def spy_find_tables(self, *args, **kwargs):
        find_tables_calls.append(True)
        return orig_find_tables(self, *args, **kwargs)

    monkeypatch.setattr(pymupdf.Page, 'find_tables', spy_find_tables)
    chunks = reader('prose.pdf', prose_pdf)
    assert chunks and find_tables_calls == []

    # PDF max_pages guard raises ParseError.
    with pytest.raises(ParseError, match='页数超过上限'):
        qa_docreader._parse_pdf_local(prose_pdf, max_pages=0)

    # O(N) _absorb_short_units handles 1500 short units quickly.
    units = [
        {
            'blocks': [{'text': f'短句{i}', 'is_heading': False, 'is_table': False}],
            'leading_blocks': [],
            'trailing_blocks': [],
            'body_clauses': [],
            'heading_clauses': [],
            'page': 1,
            'section': '1 总则',
            'major_section': '1 总则',
            'anchor_heading': None,
            'clause': None,
            'has_body': True,
            'is_table': False,
        }
        for i in range(1500)
    ]
    t0 = monotonic()
    absorbed = _absorb_short_units(units, 'docx', max_chars=1000)
    elapsed = monotonic() - t0
    assert 50 < len(absorbed) < 200
    assert elapsed < 1.0


def test_ground_quote_hardening_and_short_anchor_citation():
    original = '3.1.5 严禁将资料箱托运，乘务员须在起飞前两小时完成准备，不同机型按规定执行。'
    # Short 10-25 char exact anchor passes.
    assert '严禁将资料箱托运' in qa_turns._ground_quote(original, '严禁将资料箱托运，乘务员须在起飞前')
    # Synonymous prohibition + Chinese/Arabic numeral equivalence passes.
    assert qa_turns._ground_quote(original, '禁止将资料箱托运，起飞前2小时完成准备')
    # Pure punctuation must be rejected.
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(original, '……')
    # Single-char '不' inside '不同' must NOT allow hallucinated prohibition on a positive sentence.
    positive = '不同机型按手册规定完成航前检查。'
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(positive, '不同机型不可完成航前检查。')


def test_round2_timeout_preserves_verified_round1_partially_supported_answer(tmp_path):
    store = TurnStore(f'sqlite:///{(tmp_path / "r2.db").as_posix()}', initialize=True)
    try:
        calls = []

        def model(operation, payload, schema):
            calls.append(operation)
            if len(calls) == 1:
                return schema(
                    paragraphs=[{
                        'text': '进入演示记录页即可查看。[1]',
                        'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
                    }],
                    uncovered=['能否导出'],
                    search_query='导出 演示记录',
                )
            raise TimeoutError('round 2 timed out')

        class TwoRoundKnowledge(StubKnowledge):
            def __init__(self):
                super().__init__(['v1'], [EVIDENCE])
                self.search_count = 0

            def search(self, scope, query):
                self.search_count += 1
                if self.search_count == 1:
                    return [EVIDENCE]
                return [dict(EVIDENCE, chunk_id='chunk-02', quote='演示记录支持导出功能。')]

        turns = Turns(store, knowledge=TwoRoundKnowledge(), model=model)
        turns.refresh_faq(snapshot())
        turns.submit(ask(question='怎么查看演示记录，能否导出？'))
        assert turns.once()
        terminal = turns.events(SESSION, 'ask-01')[-1][1]
        assert terminal['status'] == 'partially_supported'
        assert terminal['answer'] == '进入演示记录页即可查看。[1]\n\n资料未覆盖：能否导出。'
        assert terminal['sources'][0]['quote'] == EVIDENCE['quote']
    finally:
        store.close()


def test_implicit_followup_fused_faq_rewrite_short_circuit_and_speculative_search(tmp_path):
    store = TurnStore(f'sqlite:///{(tmp_path / "pipe.db").as_posix()}', initialize=True)
    try:
        # 1. Zero-vector front-door routing hands <=80 FAQs to faq_match LLM; when catalog exceeds 80 items,
        #    conservative lexical short-circuit skips faq_match LLM on unrelated doc questions.
        faq_battery = {
            'faq_id': 'faq-1', 'version': 'v1', 'question': '在哪里查看演示手册？',
            'answer': '资料页。', 'keywords': ['演示手册'],
        }
        large_unrelated_faqs = [
            {
                'faq_id': f'faq-extra-{i:03d}', 'version': 'v1',
                'question': f'机载娱乐系统菜单编号{i:03d}怎么复位？',
                'answer': f'按面板复位键{i:03d}即可。',
                'keywords': [f'菜单{i:03d}'],
            }
            for i in range(1, 82)
        ]
        ops = []

        def model_short_circuit(operation, payload, schema):
            ops.append(operation)
            assert operation == 'answer'
            return schema(paragraphs=[{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }], uncovered=[])

        turns = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=model_short_circuit)
        turns.refresh_faq(snapshot(faq_battery, *large_unrelated_faqs, etag='"sc-over-80"'))
        turns.submit(ask('sc-1', '锂电池失火如何应急处置规定是什么？'))
        assert turns.once()
        assert ops == ['answer']  # Skipped faq_match LLM when catalog > 80 and 0 lexical overlap!
        # Restore single FAQ for follow-up & speculative tests below.
        turns.refresh_faq(snapshot(faq_battery, etag='"sc-single"'))

        # 2. Implicit follow-up ('那 100 到 160Wh 呢？') triggers rewrite (and fused faq_match skips separate rewrite!).
        assert qa_turns._is_followup_question('那 100 到 160Wh 呢？', [{'question': 'q', 'answer': 'a'}])
        assert qa_turns._is_followup_question('收费吗？', [{'question': 'q', 'answer': 'a'}])
        assert qa_turns._is_followup_question('儿童呢？', [{'question': 'q', 'answer': 'a'}])
        assert qa_turns._is_followup_question('怎么处置？', [{'question': 'q', 'answer': 'a'}])
        assert qa_turns._is_followup_question('要报告机长吗？', [{'question': 'q', 'answer': 'a'}])
        assert not qa_turns._is_followup_question('资料如何显示？', [{'question': 'q', 'answer': 'a'}])

        fused_ops = []
        searched_queries = []

        class TrackingKnowledge(StubKnowledge):
            supports_speculative_search = True

            def search(self, scope, query):
                searched_queries.append(query)
                return [EVIDENCE]

        def fused_model(operation, payload, schema):
            fused_ops.append(operation)
            if operation == 'faq_match':
                return schema(faq_id=None, rewritten_query='演示手册 100 到 160Wh 规定')
            assert operation == 'answer'
            return schema(paragraphs=[{
                'text': '按规定执行。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }], uncovered=[])

        # Seed a turn matching FAQ topic so the follow-up exercises fused faq_match + rewritten_query (no separate rewrite!).
        turns_seed = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=model_short_circuit)
        turns_seed.submit(ask('sc-seed', faq_battery['question']))
        assert turns_seed.once()

        turns2 = Turns(store, knowledge=TrackingKnowledge(['v1'], [EVIDENCE]), model=fused_model)
        turns2.submit(ask('sc-2', '那 100 到 160Wh 呢？'))
        assert turns2.once()
        # Fused faq_match produced rewritten_query -> NO separate 'rewrite' LLM call!
        assert fused_ops == ['faq_match', 'answer']
        assert searched_queries == ['演示手册 100 到 160Wh 规定']

        # 3. Speculative parallel search runs concurrently with faq_match and reuses result on miss.
        barrier = Barrier(2, timeout=3)
        spec_queries = []

        class ParallelKnowledge(StubKnowledge):
            supports_speculative_search = True

            def search(self, scope, query):
                spec_queries.append(query)
                barrier.wait()
                return [EVIDENCE]

        def parallel_model(operation, payload, schema):
            if operation == 'faq_match':
                barrier.wait()
                return schema(faq_id=None)
            assert operation == 'answer'
            return schema(paragraphs=[{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }], uncovered=[])

        turns3 = Turns(store, knowledge=ParallelKnowledge(['v1'], [EVIDENCE]), model=parallel_model)
        turns3.submit(ask('sc-3', '演示手册怎么查看记录？', session_id='4132527d-5ae2-4508-9bd2-7604f656a381'))
        assert turns3.once()
        assert spec_queries == ['演示手册怎么查看记录？']
    finally:
        store.close()


def test_immutable_vector_and_lexical_cache_and_concurrent_embed_batches(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "cache.db").as_posix()}', initialize=True)
    batch_calls = []

    def embed(texts):
        batch_calls.append(len(texts))
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    class P:
        def __init__(self):
            self.data = '\n'.join(f'条款 {i} 锂电池应急处置规程内容' for i in range(100)).encode()

        def file(self, url):
            return self.data

        def document_status(self, payload):
            pass

    def line_parser(name, data):
        return [
            {'quote': line, 'locator': {'format': 'txt', 'start_line': i, 'end_line': i}}
            for i, line in enumerate(data.decode().splitlines(), 1)
        ]

    qa = Knowledge(store, provider=P(), parser=line_parser, embed=embed, embedding_id='emb-v1', lease_seconds=120)
    try:
        assert qa.sync_item({'document_id': 'm', 'operation': 'create', 'version': 'v1',
                             'file_name': 'm.txt', 'file_url': 'https://files.example/m.txt', 'category': 'c'})['result'] == 'ok'
        assert qa.sync_item({'document_id': 'm', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        assert qa.once()
        # 100 chunks -> 4 batches (32, 32, 32, 4)
        assert sorted(batch_calls) == [4, 32, 32, 32]
        scope = qa.snapshot()

        # First search warms lexical + vector caches.
        hits1 = qa.search(scope, '锂电池应急处置')
        assert len(hits1) == 10

        # Second search must hit in-memory caches with ZERO icc_ai_qa_chunk SQL queries!
        chunk_queries = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if 'icc_ai_qa_chunk' in statement:
                chunk_queries.append(statement)

        event.listen(store.engine, 'before_cursor_execute', capture)
        try:
            hits2 = qa.search(scope, '锂电池应急处置')
        finally:
            event.remove(store.engine, 'before_cursor_execute', capture)
        assert hits2 == hits1
        assert chunk_queries == []
    finally:
        store.close()


def test_wake_signal_wakes_immediately_and_worker_embed_closes():
    sig = WakeSignal()
    stop = Event()
    gen = sig.generation()
    t0 = monotonic()

    def fire():
        sleep(0.03)
        sig.notify()

    Thread(target=fire, daemon=True).start()
    woke = sig.wait_since(gen, stop, timeout=10.0)
    assert woke is True
    assert monotonic() - t0 < 1.0

    # Verify _embeddings exposes close() to release its httpx.Client cleanly.
    settings = Settings(
        _env_file=None,
        qa_embedding_base_url='http://127.0.0.1:9/v1',
        qa_embedding_name='emb-model',
        qa_embedding_api_key='emb-key',
    )
    embed, _ = _embeddings(settings)
    assert hasattr(embed, 'close')
    embed.close()


def test_numpy_none_stdlib_fallback_matches_vector_search_and_faq_cosine(tmp_path, monkeypatch):
    from preflight_ai.platform import qa_index_store

    store = IndexStore(f'sqlite:///{(tmp_path / "fallback.db").as_posix()}', initialize=True)
    vecs_by_text = {
        '客舱锂电池失火处置': [0.9, 0.1, 0.0, 0.0],
        '客舱释压氧气面罩': [0.1, 0.9, 0.0, 0.0],
        '舱门预位交叉检查': [0.0, 0.1, 0.9, 0.0],
        '锂电池起火怎么办': [0.85, 0.15, 0.0, 0.0],
    }

    def embed(texts):
        return [vecs_by_text.get(t, [0.25, 0.25, 0.25, 0.25]) for t in texts]

    class P:
        def file(self, url):
            return '\n'.join(['客舱锂电池失火处置', '客舱释压氧气面罩', '舱门预位交叉检查']).encode()

        def document_status(self, payload):
            pass

    def line_parser(name, data):
        return [
            {'quote': line, 'locator': {'format': 'txt', 'start_line': i, 'end_line': i}}
            for i, line in enumerate(data.decode().splitlines(), 1)
        ]

    qa = Knowledge(store, provider=P(), parser=line_parser, embed=embed, embedding_id='emb-fallback')
    turn_store = TurnStore(f'sqlite:///{(tmp_path / "fallback_t.db").as_posix()}', initialize=True)
    try:
        assert qa.sync_item({'document_id': 'doc', 'operation': 'create', 'version': 'v1',
                             'file_name': 'doc.txt', 'file_url': 'https://files.example/doc.txt', 'category': 'c'})['result'] == 'ok'
        assert qa.sync_item({'document_id': 'doc', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        assert qa.once()
        scope = [['doc', 1]]
        q_vec, = qa._vectors(['锂电池起火怎么办'])

        hits_np = store.vector_search(scope, 'emb-fallback', q_vec, 3)
        monkeypatch.setattr(qa_index_store, 'np', None)
        hits_stdlib = store.vector_search(scope, 'emb-fallback', q_vec, 3)
        assert hits_stdlib == hits_np
        assert hits_stdlib[0]['quote'] == '客舱锂电池失火处置'

        # Verify cache hit on stdlib path performs zero DB queries on icc_ai_qa_chunk.
        chunk_queries = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if 'icc_ai_qa_chunk' in statement:
                chunk_queries.append(statement)

        event.listen(store.engine, 'before_cursor_execute', capture)
        try:
            assert store.vector_search(scope, 'emb-fallback', q_vec, 3) == hits_np
        finally:
            event.remove(store.engine, 'before_cursor_execute', capture)
        assert chunk_queries == []

        # Compare Turns._faq_max_cosine with numpy vs stdlib fallback.
        t = Turns(turn_store, knowledge=qa, model=no_model)
        faqs = [
            {'faq_id': 'f1', 'question': '客舱锂电池失火处置'},
            {'faq_id': 'f2', 'question': '舱门预位交叉检查'},
        ]
        cos_np = t._faq_max_cosine('"etag-1"', '锂电池起火怎么办', faqs)
        monkeypatch.setattr(qa_turns, 'np', None)
        cos_stdlib = t._faq_max_cosine('"etag-1"', '锂电池起火怎么办', faqs)
        assert cos_np is not None and cos_stdlib is not None
        assert cos_stdlib == pytest.approx(cos_np, abs=1e-5)
    finally:
        store.close()
        turn_store.close()


def test_speculative_search_propagates_deadline_and_cleans_up_pool_on_error(tmp_path, monkeypatch):
    from preflight_ai.platform.qa_turn_store import LeaseLost

    store = TurnStore(f'sqlite:///{(tmp_path / "spec_ctx.db").as_posix()}', initialize=True)
    observed_remaining = []
    shutdown_calls = []
    real_tpe = qa_turns.ThreadPoolExecutor

    class SpyPool(real_tpe):
        def shutdown(self, wait=True, *, cancel_futures=False):
            shutdown_calls.append((wait, cancel_futures))
            return super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(qa_turns, 'ThreadPoolExecutor', SpyPool)
    try:
        class ContextKnowledge(StubKnowledge):
            supports_speculative_search = True

            def search(self, scope, query):
                observed_remaining.append(qa_turns.remaining_seconds())
                return [EVIDENCE]

        def model(operation, payload, schema):
            if operation == 'faq_match':
                return schema(faq_id=None)
            return schema(paragraphs=[{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }], uncovered=[])

        turns = Turns(store, knowledge=ContextKnowledge(['v1'], [EVIDENCE]), model=model, turn_timeout_seconds=30)
        turns.refresh_faq(snapshot(FAQ))
        turns.submit(ask('ctx-1', '演示手册怎么查看记录？'))
        assert turns.once()
        assert len(observed_remaining) == 1 and observed_remaining[0] is not None and 0 < observed_remaining[0] <= 30

        # Force progress('document_search') to raise LeaseLost after speculative search starts:
        # instance-level shared pool stays alive across turns and is closed cleanly in turns.close().
        shutdown_calls.clear()
        orig_progress = store.progress

        def fail_doc_search(claim, stage=None):
            if stage == 'document_search':
                raise LeaseLost
            return orig_progress(claim, stage)

        monkeypatch.setattr(store, 'progress', fail_doc_search)
        turns.submit(ask('ctx-2', '演示手册怎么查看记录？'))
        assert turns.once()
        assert not shutdown_calls
        turns.close()
        assert shutdown_calls  # Turns.close() shut down the shared speculative ThreadPoolExecutor!
    finally:
        store.close()


def test_pgvector_sql_guards_against_json_null_embeddings():
    import inspect as py_inspect

    for fn in (IndexStore.ensure_schema, IndexStore._stage_chunks, IndexStore.set_embeddings):
        src = py_inspect.getsource(fn)
        assert 'embedding_vec = (embedding::text)::vector' in src
        assert "CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array'" in src
        assert 'THEN json_array_length(embedding::json) ELSE 0 END) > 0' in src


def test_qa_json_mode_edge_cases_and_sanitized_failure_detail_logging(tmp_path, caplog):
    import logging

    store = TurnStore(f'sqlite:///{(tmp_path / "json_edge.db").as_posix()}', initialize=True)
    idx_store = IndexStore(f'sqlite:///{(tmp_path / "json_edge_idx.db").as_posix()}', initialize=True)
    try:
        # 1. _Answer omitting `uncovered` defaults cleanly; empty-only `uncovered` does not trigger round 2;
        #    _FaqMatch with blank / "null" faq_id falls through cleanly to document search.
        search_queries = []
        model_calls = []

        class CountingKnowledge(StubKnowledge):
            def search(self, scope, query):
                search_queries.append(query)
                return [EVIDENCE]

        def model_benign_json(operation, payload, schema):
            model_calls.append(operation)
            if operation == 'faq_match':
                return {'faq_id': '  null  ', 'rewritten_query': '   '}
            assert operation == 'answer'
            return {
                'paragraphs': [{
                    'text': '进入演示记录页即可查看。',
                    'citations': [{'chunk_id': ' chunk-01 ', 'quote': '进入演示记录页即可查看'}],
                }],
                'uncovered': ['', '  ', '。'],
                'search_query': '不应触发二次检索',
            }

        turns = Turns(store, knowledge=CountingKnowledge(['v1'], [EVIDENCE]), model=model_benign_json)
        turns.refresh_faq(snapshot(FAQ))
        turns.submit(ask('json-1', '怎么查看演示手册里的记录？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'json-1')[-1][1]
        assert done['status'] == 'supported'
        assert done['uncovered'] == []
        assert len(search_queries) == 1  # No redundant round-2 search!
        assert model_calls == ['faq_match', 'answer']

        # Omitted `uncovered` field also validates cleanly
        parsed_ans = qa_turns._Answer.model_validate({
            'paragraphs': [{
                'text': '进入演示记录页即可查看。',
                'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看'}],
            }],
        })
        assert parsed_ans.uncovered == []

        # 2. _ground_quote handles 1-char CJK chunk with punctuation difference and rejects empty-alnum quotes
        assert qa_turns._ground_quote('是。', '是.') == '是。'
        with pytest.raises(qa_turns._TurnFailure) as short_fail:
            qa_turns._ground_quote('……', '……')
        assert short_fail.value.code == 'SOURCE_VALIDATION_FAILED'
        assert short_fail.value.detail == 'quote_too_short'

        # 3. qa_turn_failed logs sanitized detail without leaking question/document text
        secret_question = '演示记录里的绝密航班号CZ9999怎么处理？'

        def failing_model(operation, payload, schema):
            if operation == 'faq_match':
                return {'faq_id': None}
            return {'paragraphs': 'not-a-list'}

        t_fail = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=failing_model)
        t_fail.submit(ask('json-fail-1', secret_question))
        with caplog.at_level(logging.WARNING, logger='preflight_ai.modules.qa.turns'):
            assert t_fail.once() is True
        fail_logs = [rec.message for rec in caplog.records if 'qa_turn_failed' in rec.message]
        assert fail_logs
        assert 'code=GENERATION_FAILED' in fail_logs[-1]
        assert 'detail=answer:schema_validate:' in fail_logs[-1]
        assert 'CZ9999' not in fail_logs[-1]
        assert '绝密' not in fail_logs[-1]

        # Extra untrusted Chinese/newline JSON key must be masked to <key> (no leak or log injection)
        caplog.clear()

        def extra_key_model(operation, payload, schema):
            if operation == 'faq_match':
                return {'faq_id': None}
            return {'paragraphs': [], '绝密客舱手册原文\nFAKE_LOG=1': 'x'}

        t_extra = Turns(store, knowledge=StubKnowledge(['v1'], [EVIDENCE]), model=extra_key_model)
        t_extra.submit(ask('json-fail-extra', '演示记录测试？'))
        with caplog.at_level(logging.WARNING, logger='preflight_ai.modules.qa.turns'):
            assert t_extra.once() is True
        extra_logs = [rec.message for rec in caplog.records if 'qa_turn_failed' in rec.message]
        assert extra_logs
        assert 'detail=answer:schema_validate:<key>:extra_forbidden' in extra_logs[-1]
        assert '绝密客舱手册原文' not in extra_logs[-1]
        assert 'FAKE_LOG' not in extra_logs[-1]
        assert '\n' not in extra_logs[-1]

        # 4. IndexStore.lexical() SQL fallback path returns clean _public_row dicts (no internal `terms`)
        class P:
            def file(self, url):
                return '锂电池 应急处置规范内容'.encode('utf-8')

            def document_status(self, payload):
                pass

        k = Knowledge(idx_store, provider=P(), parser=DocReader(''))
        assert k.sync_item({
            'document_id': 'doc-sql', 'operation': 'create', 'version': 'v1',
            'file_name': 'a.txt', 'file_url': 'https://files.example/a.txt', 'category': 'c',
        })['result'] == 'ok'
        assert k.once() is True
        rows = idx_store.lexical([['doc-sql', 1]], ['锂电池 应急'], 5)
        assert isinstance(rows, list)
        for row in rows:
            assert 'terms' not in row
    finally:
        store.close()
        idx_store.close()


