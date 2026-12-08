from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v08_sender import Sender
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.platform.sop_v07_store import outbox
from test_sop_v07_postgres import postgres_store
from test_sop_v08_runtime import TOKEN, ingest, open_meeting


def test_competing_senders_recover_same_frozen_event(postgres_store):
    settings, store = postgres_store
    app = create_app(
        settings.model_copy(update={'v08_final_reruns': 0, 'v08_main_final_reruns': 0}),
        protocol='0.8.0',
    )
    with TestClient(app, headers=TOKEN) as client:
        open_meeting(client, 'delivery-race')
        ingest(client, 'delivery-race', [1], final=True)
        queue = Queue(app.state.service)
        queue.fail(queue.claim('delivery-race'), 'MODEL_TIMEOUT', True)
    barrier = Barrier(2)
    received = []

    def receive(request):
        import json
        received.append(json.loads(request.content))
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        sender = Sender(store, http, 'https://receiver.test/results', 'outbound')

        def compete(_):
            barrier.wait(timeout=10)
            return sender.claim()

        with ThreadPoolExecutor(2) as pool:
            winners = [item for item in pool.map(compete, range(2)) if item]
        assert len(winners) == 1
        event, lease, _ = winners[0]
        with store.transaction() as conn:
            conn.execute(update(outbox).where(outbox.c.lease == lease).values(ready_at=0))
        assert sender.once() and received == [event]
        assert not sender.once()
        with store.engine.connect() as conn:
            row = conn.execute(select(outbox)).mappings().one()
            assert (row['status'], row['attempt_count']) == ('confirmed', 2)
