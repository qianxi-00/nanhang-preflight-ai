"""Exercise the isolated receiver's HTTP and durable SQLite boundaries."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from evals.sop_review.v08_receiver import create_isolated_app


CALLBACK = '/api/v1/sop-provider/task-results'
HEADERS = {'Authorization': 'Bearer synthetic-receiver-token'}
SPEC = Path(__file__).resolve().parents[1] / 'docs/modules/sop_review/openapi.json'
EXAMPLES = json.loads(SPEC.read_text(encoding='utf-8'))['paths'][CALLBACK]['post']['requestBody'][
    'content']['application/json']['examples']


def event(name, seq=1):
    return {**deepcopy(EXAMPLES[name]['value']), 'event_seq': seq}


@pytest.fixture
def inbox(tmp_path):
    path = tmp_path / 'isolated-inbox.sqlite3'
    with TestClient(create_isolated_app(path, 'synthetic-receiver-token'), headers=HEADERS,
                    raise_server_exceptions=False) as client:
        yield client, path


@pytest.mark.parametrize('name', EXAMPLES)
def test_receiver_accepts_all_published_event_examples(inbox, name):
    client, path = inbox
    body = event(name)
    assert client.post(CALLBACK, json=body).status_code == 204
    with closing(sqlite3.connect(path)) as db:
        raw, = db.execute('SELECT body FROM events').fetchone()
        assert json.loads(raw) == body
        expected = [(body['event_id'],)] if body['task']['status'] == 'succeeded' else []
        assert db.execute('SELECT event FROM projection').fetchall() == expected


@pytest.mark.parametrize(('name', 'parents', 'key', 'replacement'), [
    ('mainResult', (), 'unexpected', True),
    ('mainResult', ('task',), 'processing_duration_ms', -1),
    ('mainResult', ('task', 'result'), 'phase_scope', 'final'),
    ('mainResult', ('task', 'result', 'rules', 0), 'point_results', [{}]),
    ('mainAllCovered', ('task',), 'next_minutes_task_id', None),
    ('supplementLiveResult', ('task', 'result'), 'coverage_rate', 1),
    ('minutesFailed', ('task',), 'retryable', 'true'),
    ('minutesResult', ('task', 'result'), 'minutes', None),
    ('minutesResult', ('task', 'result', 'minutes'), 'generated_at', '2026-11-24T09:21:24'),
    ('minutesResult', ('task', 'result', 'minutes', 'meeting_info'), 'flight_date', '2026-02-30'),
])
def test_receiver_rejects_invalid_openapi_envelope_or_nested_task(inbox, name, parents, key, replacement):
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


def test_receiver_rejects_gaps_and_conflicts_but_accepts_identical_replays(inbox):
    client, path = inbox
    first, second, third = [event(name, seq) for seq, name in enumerate(
        ('mainResult', 'supplementResult', 'minutesResult'), 1)]
    for body in (first, second, third):
        body['task']['meeting_id'] = 'synthetic-ordered-replay'
    assert client.post(CALLBACK, json=third).status_code == 409
    assert client.post(CALLBACK, json=first).status_code == 204
    assert client.post(CALLBACK, json=third).status_code == 409
    assert client.post(CALLBACK, json=second).status_code == 204
    assert client.post(CALLBACK, json=third).status_code == 204
    for body in (first, second, third):
        replay = client.post(CALLBACK, content=json.dumps(body, indent=2, sort_keys=True),
                             headers={'Content-Type': 'application/json'})
        assert replay.status_code == 204 and replay.content == b''

    changed = deepcopy(first)
    changed['task']['processing_duration_ms'] += 1
    assert client.post(CALLBACK, json=changed).status_code == 409
    assert client.post(CALLBACK, json={**first, 'event_id': 'different-id'}).status_code == 409
    with closing(sqlite3.connect(path)) as db:
        assert [json.loads(raw) for raw, in db.execute('SELECT body FROM events ORDER BY seq')] == [first, second, third]
        assert db.execute('SELECT seq, event FROM projection').fetchall() == [(3, third['event_id'])]


def test_receiver_rolls_back_inbox_when_projection_write_fails(inbox):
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
