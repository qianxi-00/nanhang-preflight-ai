import pytest

from evals.sop_review.v08_load import run_case
from test_sop_v07_postgres import postgres_store


def test_load_runner_rejects_remote_databases():
    with pytest.raises(ValueError, match='loopback'):
        run_case('postgresql://synthetic@remote.invalid/preflight')


@pytest.mark.parametrize('suffix', ['host=192.0.2.1', 'hostaddr=192.0.2.1', 'service=remote'])
def test_load_runner_rejects_connection_target_overrides_before_connecting(monkeypatch, suffix):
    from evals.sop_review import v08_load

    def forbidden(*args, **kwargs):
        pytest.fail('target overrides must be rejected before opening a database connection')

    if v08_load.psycopg is not None:
        monkeypatch.setattr('evals.sop_review.v08_load.psycopg.connect', forbidden)
    with pytest.raises(ValueError, match='connection'):
        run_case('postgresql://synthetic@127.0.0.1/preflight?' + suffix)


def test_load_runner_pins_loopback_hostaddr_even_with_libpq_environment(monkeypatch):
    psycopg = pytest.importorskip('psycopg')
    from psycopg.conninfo import conninfo_to_dict

    class Inspected(BaseException):
        pass

    def inspect(dsn, **options):
        actual = conninfo_to_dict(dsn)
        assert actual['host'] == actual['hostaddr'] == '127.0.0.1'
        assert actual['port'] == '5432'
        raise Inspected

    monkeypatch.setenv('PGHOSTADDR', '192.0.2.1')
    monkeypatch.setattr('evals.sop_review.v08_load.psycopg.connect', inspect)
    with pytest.raises(Inspected):
        run_case('postgresql://synthetic@localhost/preflight')


def test_synthetic_load_finishes_with_ordered_events_and_bounded_slots(postgres_store):
    settings, _ = postgres_store
    report = run_case(settings.database_url, meetings=2, supplement=True, workers=2, concurrency=2, delay=0,
                      rate=0.1, timeout=60)
    assert report['failures'] == []
    assert report['outbox_events'] == 6
    assert report['model_calls'] > 36 and report['injected_429'] > 0
    assert 1 <= report['model_peak'] <= 6
    assert report['pg_xact_commit_delta'] > 0 and report['transactions'] > 0
    assert report['minutes_p95_seconds'] > 0 and report['queue_p95_seconds'] >= 0
