import httpx
import pytest
from sqlalchemy import select

from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v08_runtime import api, open_meeting, ingest, TOKEN
from fastapi.testclient import TestClient


@pytest.mark.parametrize(('receiver_url', 'allow_http'), [
    ('https://receiver.test/results', None),
    ('http://receiver.internal:8088/api/v1/sop-provider/task-results',
     ('http://receiver.internal:8088/api/v1/sop-provider/task-results',)),
])
def test_delivery_retries_after_lost_ack_and_survives_restart(tmp_path, receiver_url, allow_http):
    from preflight_ai.app.v08_sender import Sender

    app = api(tmp_path, v08_final_reruns=0)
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
        assert str(req.url) == receiver_url
        accepted.append(req.content)
        if len(accepted) == 1:
            raise httpx.ReadTimeout('ack lost')
        return httpx.Response(204)
    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(store, http, receiver_url, 'outgoing-test', allow_http_urls=allow_http)
        assert sender.once()
        clock[0] += 100
        assert Sender(store, http, sender.url, 'outgoing-test', allow_http_urls=allow_http).once()
        assert not sender.once()
    assert len(accepted) == 2 and accepted[0] == accepted[1]
    with store.engine.connect() as conn:
        row = conn.execute(select(outbox)).mappings().one()
        assert row['status'] == 'confirmed' and row['attempt_count'] == 2
        assert row['body']['event_type'] == 'main.final' and row['body']['task']['error_code'] == 'MODEL_TIMEOUT'


@pytest.mark.parametrize('url', [
    'http://192.168.16.102:8088/api/v1/sop-provider/task-results',
    'http://192.168.16.103:8088/api/v1/sop-provider/task-results',
    'http://receiver.internal:8088/other',
    'http://receiver.internal:8088/api/v1/sop-provider/task-results?redirect=1',
])
def test_sender_rejects_unapproved_plaintext_receivers(url):
    from preflight_ai.app.v08_sender import Sender

    with pytest.raises(ValueError, match='fixed'):
        Sender(None, None, url, 'outgoing-test')
