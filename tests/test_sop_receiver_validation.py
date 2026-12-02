import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from evals.sop_review.v08_receiver import create_app, create_isolated_app
from test_sop_v08_isolated_receiver import CALLBACK, EXAMPLES, HEADERS, event


@pytest.fixture(params=[create_app, create_isolated_app], ids=['compose', 'isolated'])
def receiver(request):
    return request.param


@pytest.fixture
def inbox(tmp_path, receiver):
    path = tmp_path / 'inbox.sqlite3'
    with TestClient(receiver(path, 'synthetic-receiver-token'), headers=HEADERS,
                    raise_server_exceptions=False) as client:
        yield client, path


@pytest.mark.parametrize('name', EXAMPLES)
def test_both_receivers_persist_complete_published_events(inbox, name):
    client, path = inbox
    body = event(name)
    response = client.post(CALLBACK, json=body)
    assert response.status_code == 204 and response.content == b''
    with closing(sqlite3.connect(path)) as db:
        raw, = db.execute('SELECT body FROM events').fetchone()
        assert json.loads(raw) == body


@pytest.mark.parametrize(('name', 'parents', 'key', 'replacement'), [
    ('mainResult', (), 'unexpected', True),
    ('mainResult', ('task',), 'processing_duration_ms', None),
    ('mainResult', ('task',), 'processing_duration_ms', -1),
    ('mainResult', ('task', 'result'), 'phase_scope', 'final'),
    ('mainResult', ('task', 'result'), 'rules', [{}]),
    ('mainAllCovered', ('task',), 'next_minutes_task_id', None),
    ('supplementLiveResult', ('task', 'result'), 'coverage_rate', 1),
    ('minutesFailed', ('task',), 'retryable', 'true'),
    ('minutesResult', ('task', 'result', 'minutes'), 'generated_at', '2026-11-24T09:21:24'),
    ('minutesResult', ('task', 'result', 'minutes', 'meeting_info'), 'flight_date', '2026-02-30'),
])
def test_both_receivers_reject_invalid_idl_without_persistence(inbox, name, parents, key, replacement):
    client, path = inbox
    body = event(name)
    node = body
    for parent in parents:
        node = node[parent]
    if replacement is None:
        del node[key]
    else:
        node[key] = replacement
    assert client.post(CALLBACK, json=body).status_code == 400
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT id FROM events').fetchall() == []
        assert db.execute('SELECT event FROM projection').fetchall() == []


def test_both_receivers_keep_per_meeting_sequence_across_restart(tmp_path, receiver):
    path = tmp_path / 'inbox.sqlite3'
    first, second, third = [event(name, seq) for seq, name in enumerate(
        ('mainResult', 'supplementResult', 'minutesResult'), 1)]
    for body in (first, second, third):
        body['task']['meeting_id'] = 'synthetic-ordered'
    other = event('mainResult')
    other['event_id'] = 'other-meeting-event'
    other['task']['meeting_id'] = 'synthetic-other'
    with TestClient(receiver(path, 'synthetic-receiver-token'), headers=HEADERS) as client:
        assert client.post(CALLBACK, json=third).status_code == 409
        assert client.post(CALLBACK, json=first).status_code == 204
        assert client.post(CALLBACK, json=third).status_code == 409
        assert client.post(CALLBACK, json=other).status_code == 204
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('SELECT COUNT(*) FROM events').fetchone() == (2,)
    with TestClient(receiver(path, 'synthetic-receiver-token'), headers=HEADERS) as client:
        assert client.post(CALLBACK, json=third).status_code == 409
        assert client.post(CALLBACK, json=second).status_code == 204
        assert client.post(CALLBACK, json=third).status_code == 204
        assert client.post(CALLBACK, content=json.dumps(first, indent=2),
                           headers={'Content-Type': 'application/json'}).status_code == 204
        changed = deepcopy(first)
        changed['task']['processing_duration_ms'] += 1
        assert client.post(CALLBACK, json=changed).status_code == 409
        assert client.post(CALLBACK, json={**third, 'event_id': 'conflicting-sequence'}).status_code == 409
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute('SELECT body FROM events WHERE meeting=? ORDER BY seq', ('synthetic-ordered',))
        assert [json.loads(raw) for raw, in rows] == [first, second, third]
        assert db.execute('SELECT event FROM projection WHERE meeting=?', ('synthetic-ordered',)).fetchone() == (
            third['event_id'],)


def test_both_receivers_authenticate_before_reading_the_body(tmp_path, receiver):
    path = tmp_path / 'inbox.sqlite3'
    with TestClient(receiver(path, 'synthetic-receiver-token')) as client:
        for headers in ({}, {'Authorization': 'Bearer wrong-token'}):
            assert client.post(CALLBACK, content=b'{', headers=headers).status_code == 401
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT COUNT(*) FROM events').fetchone() == (0,)


def test_both_receivers_enforce_16_mib_limit_and_reject_invalid_json(inbox):
    client, path = inbox
    limit = 16 * 1024 * 1024
    assert client.post(CALLBACK, content=iter((b' ' * limit, b' '))).status_code == 413
    assert client.post(CALLBACK, content=b'{').status_code == 400
    body = event('mainResult')
    encoded = json.dumps(body).encode()
    response = client.post(CALLBACK, content=encoded + b' ' * (limit - len(encoded)))
    assert response.status_code == 204 and response.content == b''
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute('SELECT body FROM events').fetchall()
        assert [json.loads(raw) for raw, in rows] == [body]


def test_both_receivers_do_not_acknowledge_a_failed_projection_transaction(inbox):
    client, path = inbox
    body = event('mainResult')
    with closing(sqlite3.connect(path)) as db:
        db.execute('''CREATE TRIGGER fail_projection BEFORE INSERT ON projection
                      BEGIN SELECT RAISE(ABORT, 'synthetic projection failure'); END''')
        assert client.post(CALLBACK, json=body).status_code == 500
        assert db.execute('SELECT id FROM events').fetchall() == []
        assert db.execute('SELECT event FROM projection').fetchall() == []
        db.execute('DROP TRIGGER fail_projection')
        assert client.post(CALLBACK, json=body).status_code == 204
        assert db.execute('SELECT id FROM events').fetchall() == [(body['event_id'],)]
        assert db.execute('SELECT event FROM projection').fetchall() == [(body['event_id'],)]
