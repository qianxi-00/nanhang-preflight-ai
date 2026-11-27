import sqlite3
import sys
from contextlib import closing
from functools import partial
from threading import Event, Lock, Timer
from types import SimpleNamespace

import pytest

from preflight_ai.app.qa_worker import main, serve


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
