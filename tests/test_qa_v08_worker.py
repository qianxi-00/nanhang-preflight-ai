import sqlite3
import sys
from contextlib import closing
from functools import partial
from threading import Barrier, BrokenBarrierError, Event, Lock, Timer, current_thread
from types import SimpleNamespace

import pytest

from preflight_ai.app.qa_worker import _loop, _model_adapter, main, serve
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_index_store import IndexStore, outbox, versions
from preflight_ai.platform.qa_turn_store import TurnStore
from test_qa_turns import EVIDENCE, Knowledge, ask, snapshot


def test_worker_backs_off_failures_and_resets_after_success(caplog):
    waits = []
    stop = SimpleNamespace(is_set=lambda: len(waits) == 4, wait=waits.append)
    outcomes = iter([TimeoutError('secret URL'), OSError('secret token'), True, False, OSError('secret body')])

    def step():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    _loop(stop, 0.25, step, 'index')

    assert waits == [1, 2, 0.25, 1]
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 3
    assert 'TimeoutError' in messages[0] and 'OSError' in messages[1]
    assert all('secret' not in message for message in messages)


def test_worker_backoff_is_capped_and_interruptible():
    waits = []
    stop = SimpleNamespace(is_set=lambda: len(waits) == 9, wait=waits.append)

    def unavailable():
        raise OSError

    _loop(stop, 0.25, unavailable, 'index')

    assert waits == [1, 2, 4, 8, 16, 32, 60, 60, 60]


def test_worker_polls_turns_index_and_callbacks_without_a_snapshot_provider():
    stop = Event()
    lock = Lock()
    polls = {'turn': 0, 'index': 0, 'callback': 0}
    snapshot_reads = []

    def poll(job):
        with lock:
            polls[job] += 1
            if min(polls.values()) >= 2:
                stop.set()
        return False

    turns = SimpleNamespace(once=partial(poll, 'turn'), refresh_faq=lambda *args: snapshot_reads.append(args))
    knowledge = SimpleNamespace(once=partial(poll, 'index'), notify_once=partial(poll, 'callback'))
    timeout = Timer(5, stop.set)
    timeout.start()
    try:
        serve(stop, turns=turns, knowledge=knowledge, poll_seconds=0.01)
    finally:
        timeout.cancel()
    assert min(polls.values()) >= 2
    assert snapshot_reads == []


def test_worker_init_db_leaves_legacy_schema_for_explicit_migration(tmp_path, monkeypatch):
    database = tmp_path / 'legacy.db'
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('QA_DATABASE_URL', 'sqlite:///' + database.as_posix())
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    with closing(sqlite3.connect(database)) as conn:
        conn.execute(
            'CREATE TABLE icc_ai_qa_faq_head '
            '(qa_faq_head_id INTEGER PRIMARY KEY AUTOINCREMENT, head_slot INTEGER NOT NULL UNIQUE, '
            'etag VARCHAR(128), revision INTEGER NOT NULL)'
        )
        with pytest.raises(ValueError, match='QA schema mismatch'):
            main()
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert 'icc_ai_qa_faq_head' in tables
        assert 'icc_ai_qa_faq_current' not in tables


def test_worker_requires_an_initialized_database_to_serve(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('QA_DATABASE_URL', 'sqlite:///' + (tmp_path / 'empty.db').as_posix())
    monkeypatch.setattr(sys, 'argv', ['qa_worker'])
    with pytest.raises(ValueError, match='QA init-db required'):
        main()


def test_embedding_status_is_read_only_and_does_not_instantiate_a_model(tmp_path, monkeypatch, capsys):
    from sqlalchemy import select
    from preflight_ai.app import qa_worker
    from preflight_ai.modules.qa.knowledge import Knowledge as IndexedKnowledge
    from test_qa_knowledge import Provider, parse

    url = 'sqlite:///' + (tmp_path / 'qa.sqlite').as_posix()
    turns = TurnStore(url, initialize=True)
    turns.close()
    store = IndexStore(url, initialize=True)
    provider = Provider()
    knowledge = IndexedKnowledge(store, provider=provider, parser=parse)
    try:
        knowledge.submit('guide', 'v1', provider.publish('synthetic checklist'))
        assert knowledge.once()
        with store.engine.connect() as conn:
            before = conn.execute(select(versions)).all(), conn.execute(select(outbox)).all()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv('QA_DATABASE_URL', url)
        monkeypatch.setenv('QA_EMBEDDING_BASE_URL', 'http://synthetic.invalid/v1')
        monkeypatch.setenv('QA_EMBEDDING_NAME', 'synthetic-model')
        monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '1024')
        monkeypatch.setattr(sys, 'argv', ['qa_worker', '--embedding-status'])

        def unexpected_model(*args, **kwargs):
            pytest.fail('status must not instantiate a model')

        monkeypatch.setattr(qa_worker, 'EmbeddingClient', unexpected_model)
        main()
        assert capsys.readouterr().out.strip() == '{"versions": 1}'
        with store.engine.connect() as conn:
            assert before == (conn.execute(select(versions)).all(), conn.execute(select(outbox)).all())
    finally:
        store.close()


def test_worker_runs_the_configured_number_of_turn_loops():
    stop, together = Event(), Event()
    barrier = Barrier(3, timeout=5)
    claim_threads = set()
    worker_threads = set()
    pending = [{'id': 1}, {'id': 2}, {'id': 3}]

    def claim_next():
        claim_threads.add(current_thread().name)
        return pending.pop(0) if pending else None

    def process_claim(claim):
        worker_threads.add(current_thread().name)
        try:
            barrier.wait()  # Passes only while three claimed turns run in parallel in the worker pool.
            together.set()
        except BrokenBarrierError:
            pass
        stop.set()

    idle = SimpleNamespace(once=lambda: False, notify_once=lambda: False)
    turns_stub = SimpleNamespace(claim_next=claim_next, process_claim=process_claim)
    serve(stop, turns=turns_stub, knowledge=idle, poll_seconds=0.01, turn_threads=3)
    assert together.is_set()
    assert len(claim_threads) == 1  # Single unified dispatcher owns all claims.
    assert len(worker_threads) == 3  # Bounded ThreadPoolExecutor fans execution across 3 workers.


def test_model_waits_end_at_the_turn_deadline(tmp_path):
    settings = Settings(_env_file=None, model_timeout_seconds=45)
    calls = []

    def model(key, prompt, payload, schema, *, timeout, output_tokens):
        calls.append((timeout, schema))
        return schema(paragraphs=[], uncovered=[])

    invoke = _model_adapter(model, settings)
    store = TurnStore(f'sqlite:///{(tmp_path / "turns.sqlite").as_posix()}', initialize=True)
    try:
        for request_id, limit in (('roomy', 20), ('tight', 0.5)):
            turns = Turns(store, knowledge=Knowledge(['v1'], [EVIDENCE]), model=invoke, turn_timeout_seconds=limit)
            turns.refresh_faq(snapshot())
            turns.submit(ask(request_id, '演示记录在哪里？'))
            assert turns.once()
    finally:
        store.close()
    (roomy, schema), (tight, _) = calls
    assert 15 < roomy <= 20 and 0 < tight <= 0.5
    invoke('answer', {'question': '演示记录在哪里？', 'history': [], 'evidence': []}, schema)
    assert calls[-1][0] == 45
