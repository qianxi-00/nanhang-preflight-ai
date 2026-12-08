"""Set SOP_V07_TEST_POSTGRES to a PostgreSQL URL with schema creation privileges."""

from multiprocessing import get_context
from os import environ, getpid
from queue import Empty
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import Field, SecretStr, ValidationError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker, init_db
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import LeaseLost, Store
from test_sop_v07_runtime import BASE, TOKEN, end, ingest, replay_model, source, start


class _TestSettings(Settings):
    database_url: str = Field(repr=False)


def _connection_urls(schema):
    try:
        url = make_url(environ['SOP_V07_TEST_POSTGRES'])
        if url.get_backend_name() != 'postgresql':
            raise ValueError
        admin = url.set(drivername='postgresql')
        options = {'connect_timeout': '5', **url.query, 'options': f'-csearch_path={schema}'}
        isolated = url.set(drivername='postgresql+psycopg', query=options)
        return tuple(SecretStr(value.render_as_string(hide_password=False)) for value in (admin, isolated))
    except (ArgumentError, ValueError):
        raise pytest.fail.Exception('SOP_V07_TEST_POSTGRES must be a PostgreSQL URL', pytrace=False) from None


@pytest.fixture
def postgres_store():
    if not environ.get('SOP_V07_TEST_POSTGRES'):
        pytest.skip('set SOP_V07_TEST_POSTGRES to opt in')
    psycopg = pytest.importorskip('psycopg')
    from psycopg import sql
    schema = f'sop_v07_test_{uuid4().hex}'
    admin_dsn, isolated_dsn = _connection_urls(schema)
    try:
        settings = _TestSettings(
            _env_file=None, database_url=isolated_dsn.get_secret_value(),
            service_token='integration-token', model_name='postgres-recovery-replay', model_api_key='',
            sop_protocol='0.8.0',
            main_review_min_segments=2, v07_lease_seconds=5, v07_max_recoveries=1,
        )
        with psycopg.connect(admin_dsn.get_secret_value(), autocommit=True, connect_timeout=5) as conn:
            conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            try:
                store = Store(settings.database_url)
                try:
                    with store.engine.connect() as db:
                        assert db.scalar(text('SELECT current_schema()')) == schema
                    init_db(store)
                    yield settings, store
                finally:
                    store.engine.dispose()
            finally:
                conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
    except (psycopg.Error, SQLAlchemyError, ValidationError) as exc:
        raise pytest.fail.Exception(
            f'PostgreSQL test setup or cleanup failed ({type(exc).__name__})', pytrace=False,
        ) from None


def _competing_worker(settings, both_scanned, events, retry_claim, publish):
    store = Store(settings.database_url)
    worker = Worker(SopService(store, settings), replay_model)
    candidates = worker.queue.candidates
    build_result = worker.build_result

    def scan_together(**options):
        meetings = candidates(**options)
        assert len(meetings) == 1
        both_scanned.wait(30)
        return meetings

    def pause_at_recovery_boundaries(claim):
        if claim['recoveries']:
            events.put(('reclaimed', getpid()))
            assert publish.wait(30), 'test did not release the recovered worker to publish'
            return build_result(claim)
        result = build_result(claim)
        events.put(('checkpointed', getpid()))
        sleep(90)  # The parent kills this process before Queue.complete runs.
        return result

    worker.queue.candidates = scan_together
    worker.build_result = pause_at_recovery_boundaries
    try:
        assert not worker.run_one(), 'original owner returned before it was killed'
        events.put(('contended', getpid()))
        assert retry_claim.wait(30), 'test did not request a new claim'
        worker.queue.candidates = candidates
        assert worker.run_one(), 'no expired lease to claim'
    except (psycopg.Error, SQLAlchemyError) as exc:
        raise RuntimeError(f'PostgreSQL worker storage error ({type(exc).__name__})') from None
    finally:
        store.engine.dispose()


def _event(events):
    try:
        return events.get(timeout=45)
    except Empty:
        pytest.fail('timed out waiting for a PostgreSQL worker event')


def _checkpoint_count(conn, task_id):
    return conn.scalar(text('SELECT count(*) FROM checkpoints WHERE thread_id = :thread_id'),
                       {'thread_id': f'{task_id}:1:sop_review'})


def test_postgres_workers_resume_persisted_graph_without_stale_publish(postgres_store):
    settings, store = postgres_store
    app = create_app(settings, store=store)
    queue = Queue(app.state.service)
    ctx = get_context('spawn')
    both_scanned, events = ctx.Barrier(2), ctx.Queue()
    retry_claim, publish = ctx.Event(), ctx.Event()
    workers = [ctx.Process(target=_competing_worker, args=(settings, both_scanned, events, retry_claim, publish))
               for _ in range(2)]

    with TestClient(app, headers=TOKEN) as client:
        meeting = f'postgres-recovery-{uuid4().hex}'
        transcript = '已确认核对岗位由二号位负责。'
        assert start(client, meeting).status_code == 201
        assert ingest(client, meeting, [], segments=[source(1, transcript)]).status_code == 200
        queued = end(client, meeting, 1)
        assert queued.status_code == 202
        task_id = queued.json()['task_id']
        task_url = f'{BASE}/tasks/{task_id}'

        try:
            for worker in workers:
                worker.start()
            states = dict([_event(events), _event(events)])
            assert set(states) == {'checkpointed', 'contended'}
            assert states['checkpointed'] != states['contended']
            owner, successor = (next(worker for worker in workers if worker.pid == states[state])
                                for state in ('checkpointed', 'contended'))

            with store.engine.connect() as conn:
                stale = store.task(conn, task_id)
                checkpoints = _checkpoint_count(conn, task_id)
            assert stale['status'] == 'running' and stale['lease'] and stale['calls'] > 0
            assert checkpoints > 0
            assert client.get(task_url).json()['status'] == 'running'

            owner.kill()
            owner.join(10)
            assert owner.exitcode is not None and owner.exitcode != 0
            deadline = monotonic() + 10
            while meeting not in queue.candidates():
                assert monotonic() < deadline, 'expired lease did not become claimable'
                sleep(0.05)
            retry_claim.set()
            assert _event(events) == ('reclaimed', successor.pid)
            with store.engine.connect() as conn:
                fresh = store.task(conn, task_id)
            assert fresh['status'] == 'running' and fresh['recoveries'] == 1 and fresh['lease'] != stale['lease']
            with pytest.raises(LeaseLost):
                queue.complete(stale, {'must_not_publish': True})

            publish.set()
            successor.join(30)
            assert successor.exitcode == 0
            response = client.get(task_url)
            assert response.status_code == 200
            completed = response.json()
            assert completed['task_id'] == task_id and completed['status'] == 'succeeded', completed
            result = completed['result']
            assert result['phase_final'] is True and result['through_seq'] == 1 and result['coverage_rate'] == 1
            assert result['rules'][0]['evidence'][0]['quote'] == transcript
            with store.engine.connect() as conn:
                assert store.task(conn, task_id)['calls'] == stale['calls']
                assert _checkpoint_count(conn, task_id) == checkpoints
        except (psycopg.Error, SQLAlchemyError) as exc:
            raise pytest.fail.Exception(
                f'PostgreSQL test query failed ({type(exc).__name__})', pytrace=False,
            ) from None
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join(10)
            events.close()


@pytest.mark.parametrize(('phase', 'mode'), [('main', 'all'), ('supplement', 'all')])
def test_postgres_v08_same_cursor_seal(postgres_store, phase, mode):
    from test_sop_v08_runtime import assert_same_cursor_seal

    settings, store = postgres_store
    settings = settings.model_copy(update={'supplement_review_min_segments': 2})
    assert_same_cursor_seal(create_app(settings, store=store, protocol='0.8.0'), phase, mode)
