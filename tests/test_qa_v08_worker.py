import sqlite3
import sys
from contextlib import closing
from functools import partial
from threading import Barrier, BrokenBarrierError, Event, Lock, Timer, current_thread
from types import SimpleNamespace

import pytest

from preflight_ai.app.qa_worker import _model_adapter, main, serve
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_turn_store import TurnStore
from test_qa_turns import EVIDENCE, Knowledge, ask, snapshot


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
        conn.execute('CREATE TABLE qa_faq_head (id INTEGER PRIMARY KEY, etag VARCHAR, revision INTEGER NOT NULL)')
        with pytest.raises(ValueError, match='003'):
            main()
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('qa_faq_head',)]


def test_worker_requires_an_initialized_database_to_serve(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('QA_DATABASE_URL', 'sqlite:///' + (tmp_path / 'empty.db').as_posix())
    monkeypatch.setattr(sys, 'argv', ['qa_worker'])
    with pytest.raises(ValueError, match='003'):
        main()


def test_worker_runs_the_configured_number_of_turn_loops():
    stop, together = Event(), Event()
    barrier = Barrier(3, timeout=5)
    threads = set()

    def turn():
        threads.add(current_thread().name)
        try:
            barrier.wait()  # Passes only while three turn loops run at the same time.
            together.set()
        except BrokenBarrierError:
            pass
        stop.set()
        return False

    idle = SimpleNamespace(once=lambda: False, notify_once=lambda: False)
    serve(stop, turns=SimpleNamespace(once=turn), knowledge=idle, poll_seconds=0.01, turn_threads=3)
    assert together.is_set() and len(threads) == 3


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
    assert 15 < roomy <= 20 and tight == 1.0
    invoke('answer', {'question': '演示记录在哪里？', 'history': [], 'evidence': []}, schema)
    assert calls[-1][0] == 45
