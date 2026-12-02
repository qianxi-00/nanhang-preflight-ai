"""Run QA turns locally against the workbench's read-only index connection."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from threading import Event

from pydantic import SecretStr
from sqlalchemy import inspect, select

from preflight_ai.app.qa_api import create_qa_app
from preflight_ai.app.qa_worker import _loop
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_turn_store import TurnStore, faq_head, faq_snapshots

from .extract import answer


class LibraryIndex(IndexStore):
    include_workbench = True

    def __init__(self, engine):
        # Use the validated mode=ro / read-only PostgreSQL engine for Knowledge.search.
        # Each read_engine() connection is independent (NullPool).
        self.engine = engine
        self._connection_lock = nullcontext()
        self.postgres = engine.dialect.name == 'postgresql'


def published_faq(conn):
    # Older, browse-only indexes may have no FAQ schema. Never bootstrap one here.
    schema = inspect(conn)
    if schema.has_table(faq_head.name) and schema.has_table(faq_snapshots.name):
        # A pushed head supersedes a legacy head even while its ETag is NULL.
        head = select(faq_head.c.etag).order_by(faq_head.c.id.desc()).limit(1).scalar_subquery()
        row = conn.execute(select(faq_snapshots.c.etag, faq_snapshots.c['items'])
                           .where(faq_snapshots.c.etag == head)).one_or_none()
        if row is not None:
            return row
    return 'workbench:empty', []


class LibraryTurns(TurnStore):
    def __init__(self, library_engine):
        super().__init__('sqlite://', initialize=True)
        self.library_engine = library_engine

    def current_faq(self):
        with self.library_engine.connect() as conn:
            return published_faq(conn)[1]

    def submit(self, session_id, request_id, question, inputs, timeout_seconds, timeout_frame, *, scope_query):
        # Pin the visible document versions/titles and published FAQ set in ONE source snapshot.
        with self.library_engine.connect() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN')
            scope = [list(row) for row in conn.execute(scope_query())]
            etag, faqs = published_faq(conn)
        # Both operations use this in-memory store's reentrant lock. Other requests cannot
        # replace its FAQ head between publishing here and pinning that ETag to the new turn.
        with self._memory_lock:
            previous, revision = self.faq_head()
            if previous != etag:
                self.replace_faq(revision, etag, faqs)
            return super().submit(session_id, request_id, question, {'scope': scope}, timeout_seconds, timeout_frame)


@contextmanager
def runtime(library_engine, token):
    settings = Settings.model_construct(qa_service_token=SecretStr(token), qa_poll_seconds=.05)
    store = LibraryTurns(library_engine)
    try:
        knowledge = Knowledge(LibraryIndex(library_engine), provider=None, parser=None)
        turns = Turns(store, knowledge=knowledge, model=answer)
        qa = create_qa_app(settings, turns, knowledge)
        stop = Event()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='library-chat') as pool:
            worker = pool.submit(_loop, stop, settings.qa_poll_seconds, turns.once, 'library-turn')
            try:
                yield qa
            finally:
                stop.set()
                worker.result()
    finally:
        store.close()
        library_engine.dispose()
