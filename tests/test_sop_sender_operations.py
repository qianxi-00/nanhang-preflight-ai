import logging

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from preflight_ai.app.v07_worker import Worker
from preflight_ai.app.v08_sender import Sender
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v08_runtime import TOKEN, api, ingest, open_meeting, replay_model, source


def prepared(tmp_path):
    app = api(tmp_path)
    worker = Worker(app.state.service, replay_model)
    app.state.service.store.clock = lambda: 1000.0
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'delivery')
        ingest(client, 'delivery', [], final=True, segments=[source(1, '已核对岗位。')])
        assert worker.run_one() and worker.run_one()
    return app.state.service.store


@pytest.mark.parametrize('code', [302, 400, 401, 403, 422])
def test_quarantine_alert_and_meeting_replay_preserve_delivery_order(tmp_path, caplog, code):
    store = prepared(tmp_path)
    status = [code]
    sent = []
    echoed = {
        'transcript': 'SYNTHETIC_TRANSCRIPT_ECHO',
        'minutes': 'SYNTHETIC_MINUTES_ECHO',
        'token': 'SYNTHETIC_TOKEN_ECHO',
        'message': 'SYNTHETIC_PRIVATE_ERROR_MESSAGE',
        'unexpected': {'value': 'SYNTHETIC_UNKNOWN_FIELD'},
    }

    def receive(request):
        import json
        event = json.loads(request.content)
        sent.append(event)
        return httpx.Response(status[0], json=echoed)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(store, http, 'https://receiver.test/results', echoed['token'])
        assert sender.once()
        delivery_logs = [row for row in caplog.records if row.getMessage().startswith('delivery_')]
        assert len(delivery_logs) == 1
        assert delivery_logs[0].levelno == logging.ERROR
        assert delivery_logs[0].getMessage() == (
            f"delivery_quarantined event={sent[0]['event_id']} meeting_id='delivery' code={code}"
        )
        assert all(value not in caplog.text for value in (
            'SYNTHETIC_TRANSCRIPT_ECHO', 'SYNTHETIC_MINUTES_ECHO', 'SYNTHETIC_TOKEN_ECHO',
            'SYNTHETIC_PRIVATE_ERROR_MESSAGE', 'SYNTHETIC_UNKNOWN_FIELD',
        ))
        report = sender.status()
        assert report['quarantined'] == 1 and report['pending'] == 1
        assert report['oldest_unconfirmed_seconds'] == 0
        store.clock = lambda: 2000.0
        sender.report_backlog()
        assert 'delivery_backlog' in caplog.text
        sender.report_backlog()
        assert sum('delivery_backlog' in row.getMessage() for row in caplog.records) == 1
        # S11: quarantined event #1 does NOT block subsequent event #2 from delivering.
        status[0] = 204
        assert sender.once()
        assert sent[-1]['event_seq'] == 2
        assert any('sender_skipping_quarantined_predecessor' in row.getMessage() for row in caplog.records)
        assert sender.status()['confirmed'] == 1 and sender.status()['quarantined'] == 1
        # Replaying quarantined event #1 still works cleanly.
        assert sender.replay_meeting('delivery') == 1
        assert sender.replay_meeting('missing') == 0
        assert sender.once() and not sender.once()
        assert [event['event_seq'] for event in sent] == [1, 2, 1]
        assert sender.status()['confirmed'] == 2


@pytest.mark.parametrize('code', [204, 400, 422, 503])
def test_response_body_is_not_read_and_stream_is_closed(tmp_path, caplog, code):
    store = prepared(tmp_path)
    reads = []
    closed = []

    class ResponseStream(httpx.SyncByteStream):
        def __iter__(self):
            reads.append(True)
            yield b'SYNTHETIC_LARGE_RESPONSE_ECHO ' + b'a' * (2 * 1024 * 1024)

        def close(self):
            closed.append(True)

    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(code, stream=ResponseStream()))) as http:
        sender = Sender(store, http, 'https://receiver.test/results', 'outbound')
        assert sender.once()
    assert reads == []
    assert closed == [True]
    assert 'SYNTHETIC_LARGE_RESPONSE_ECHO' not in caplog.text


@pytest.mark.parametrize('code', [0, 408, 425, 429, 500, 503])
def test_retry_logs_only_delivery_metadata_and_keeps_event_order(tmp_path, caplog, code):
    store = prepared(tmp_path)
    status = [code]
    sent = []
    private = 'SYNTHETIC_TRANSCRIPT_ECHO SYNTHETIC_MINUTES_ECHO SYNTHETIC_TOKEN_ECHO PRIVATE_MESSAGE UNKNOWN_FIELD'

    def receive(request):
        import json
        sent.append(json.loads(request.content))
        if status[0] == 0:
            raise httpx.ReadTimeout(private)
        return httpx.Response(status[0], text=private)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(store, http, 'https://receiver.test/results', 'SYNTHETIC_TOKEN_ECHO')
        assert sender.once()
        assert not sender.once()
        delivery_logs = [row for row in caplog.records if row.getMessage().startswith('delivery_')]
        assert len(delivery_logs) == 1
        assert delivery_logs[0].levelno == logging.WARNING
        assert delivery_logs[0].getMessage() == (
            f"delivery_pending event={sent[0]['event_id']} meeting_id='delivery' code={code}"
        )
        assert all(value not in caplog.text for value in private.split())
        with store.engine.connect() as conn:
            row = conn.execute(select(outbox).where(outbox.c.event_seq == 1)).mappings().one()
        assert row['status'] == 'pending'
        assert row['last_error'] == (f'HTTP_{code}' if code else 'NETWORK_ERROR')
        store.clock = lambda: 1100.0
        status[0] = 204
        assert sender.once() and sender.once() and not sender.once()
        assert sent[0] == sent[1]
        assert [event['event_seq'] for event in sent] == [1, 1, 2]
        assert sender.status()['confirmed'] == 2


def test_stale_pending_events_alert_without_being_quarantined(tmp_path, caplog):
    store = prepared(tmp_path)
    store.clock = lambda: 2000.0
    sender = Sender(store, None, 'https://receiver.test/results', 'outbound')
    sender.report_backlog()
    assert 'delivery_backlog' in caplog.text
    with store.engine.connect() as conn:
        assert conn.scalars(select(outbox.c.status)).all() == ['pending', 'pending']


def test_sender_recovers_from_database_error_instead_of_exiting(tmp_path, monkeypatch, caplog):
    store = prepared(tmp_path)
    sender = Sender(store, None, 'https://receiver.test/results', 'outbound')
    calls = []
    waits = []

    class Finished(BaseException):
        pass

    def once():
        calls.append(True)
        if len(calls) == 1:
            raise OperationalError('PRIVATE_SQL', {}, RuntimeError('PRIVATE_BODY'))
        raise Finished

    monkeypatch.setattr(sender, 'once', once)
    monkeypatch.setattr('preflight_ai.app.v08_sender.sleep', waits.append)
    with pytest.raises(Finished):
        sender.run()
    assert len(calls) == 2 and waits and waits[0] >= 1
    assert 'PRIVATE_SQL' not in caplog.text and 'PRIVATE_BODY' not in caplog.text


def test_status_cli_needs_only_database_configuration(tmp_path, monkeypatch, capsys):
    import json
    from preflight_ai.app import v08_sender
    from preflight_ai.platform.config import Settings

    store = prepared(tmp_path)
    settings = Settings(_env_file=None, database_url=store.engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(v08_sender, 'Settings', lambda: settings)
    monkeypatch.setattr('sys.argv', ['v08_sender', '--status'])
    v08_sender.main()
    assert json.loads(capsys.readouterr().out)['pending'] == 2
