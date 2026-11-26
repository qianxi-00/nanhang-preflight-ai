import httpx
from sqlalchemy import select

from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v08_runtime import api, open_meeting, ingest, TOKEN
from fastapi.testclient import TestClient


def test_delivery_retries_after_lost_ack_and_survives_restart(tmp_path):
    from preflight_ai.app.v08_sender import Sender

    app = api(tmp_path)
    service = app.state.service
    clock = [1000.0]
    store = service.store
    store.clock = lambda: clock[0]
    queue = Queue(service)
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'lost')
        ingest(client, 'lost', [1], final=True)
        claim = queue.claim('lost')
        queue.fail(claim, 'MODEL_TIMEOUT', True)
    accepted = []
    def receive(req):
        assert req.headers['authorization'] == 'Bearer outgoing-test'
        accepted.append(req.content)
        if len(accepted) == 1:
            raise httpx.ReadTimeout('ack lost')
        return httpx.Response(204)
    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(store, http, 'https://receiver.test/results', 'outgoing-test')
        assert sender.once()
        clock[0] += 100
        assert Sender(store, http, sender.url, 'outgoing-test').once()
        assert not sender.once()
    assert len(accepted) == 2 and accepted[0] == accepted[1]
    with store.engine.connect() as conn:
        row = conn.execute(select(outbox)).mappings().one()
        assert row['status'] == 'confirmed' and row['attempt_count'] == 2
        assert row['body']['event_type'] == 'main.final' and row['body']['task']['error_code'] == 'MODEL_TIMEOUT'
