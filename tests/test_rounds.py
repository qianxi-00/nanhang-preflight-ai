import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from preflight_ai.app.api import create_app
from preflight_ai.modules.sop_review.runner import Runner
from preflight_ai.platform.config import Settings

ROOT = Path(__file__).resolve().parents[1]
PREFIX = '/api/v1/sop'


class Oracle:
    def __init__(self):
        self.calls = []
        self.unreliable = False

    def __call__(self, prompt, data):
        self.calls.append(data)
        decisions = []
        for rule in data['rules']:
            points = []
            for point in rule['recognitionPoints']:
                segments = [seg for seg in data['segments'] if point['name'] in seg['text']]
                if self.unreliable and data['stage'] in ('final_audit', 'reconcile'):
                    segments = []
                quotes = [dict(phase=seg['phase'], seq=seg['seq'], quote=seg['text']) for seg in segments]
                points.append(dict(name=point['name'], hit=bool(quotes), confidence=0.9, reason='合成回放', evidence=quotes))
            decisions.append(dict(rule_id=rule['id'], points=points))
        return {'rules': decisions}


@pytest.fixture
def scene(tmp_path):
    sample = json.loads((ROOT / 'evals/sop_review/example.json').read_text(encoding='utf-8'))
    settings = Settings(database_url=f'sqlite:///{tmp_path}/test.db', service_token='unit')
    app = create_app(settings)
    client = TestClient(app, headers={'Authorization': 'Bearer unit'})
    session = client.post(PREFIX + '/sessions', json={key: sample[key] for key in ('rules', 'meeting_id')}).json()['session_id']
    url = PREFIX + '/sessions/' + session
    model = Oracle()
    runner = Runner(app.state.service, model)
    return sample, client, url, model, lambda: runner.step(session)


def event(client, url, kind, **kwargs):
    response = client.post(url + '/events', json=dict(event_id=kind, kind=kind, **kwargs))
    assert response.status_code == 202, response.text
    return response.json()['task_id']


def send(client, url, segments):
    return client.post(url + '/segments', json=dict(segments=segments))


def test_three_phases_with_tail_and_replay(scene, monkeypatch):
    sample, client, url, model, step = scene
    clock = [20_000.0]
    for module in ('service', 'runner'):
        monkeypatch.setattr('preflight_ai.modules.sop_review.' + module + '.time', lambda: clock[0])
    main = sample['main']
    task = event(client, url, 'main_end')
    assert not step()
    event(client, url, 'main_tail', final_seq=1)
    assert not step()
    for _ in range(2):
        assert send(client, url, main).json()['through']['main'] == 1
    assert send(client, url, [dict(main[0], text='另一个版本')]).status_code == 409
    assert step()
    assert client.get(PREFIX + '/tasks/' + task).json()['status'] == 'done'
    assert event(client, url, 'main_end') == task
    event(client, url, 'supplement_start')
    assert send(client, url, sample['supplement']).is_success
    assert not step()
    clock[0] += 2.1
    assert step()
    event(client, url, 'supplement_end', final_seq=1)
    assert step()
    event(client, url, 'close')
    assert step()
    versions = client.get(url + '/results').json()['versions']
    assert [version['kind'] for version in versions] == ['main_result', 'supplement_update', 'supplement_end', 'final_audit']
    for version in versions:
        if version['kind'] in sample['expected']:
            assert version['omissions'] == sample['expected'][version['kind']]
    assert versions[-1]['rules'][0]['origin'] == 'supplement'
    assert versions[-1]['rules'][0]['points'][1]['evidence'][0]['segment_id'] == 's01'
    assert [version['formal'] for version in versions] == [False, False, False, True]
    assert client.get(url + '/results?after_version=3').json()['versions'] == versions[-1:]
    assert model.calls[-1]['history'] == [] and len(model.calls[-1]['segments']) == 2


def test_independent_reversal_no_supplement(scene):
    sample, client, url, model, step = scene
    send(client, url, [dict(sample['main'][0], text='签到、报告')])
    event(client, url, 'main_end', final_seq=1)
    assert step()
    event(client, url, 'close')
    model.unreliable = True
    assert step()
    first, last = client.get(url + '/results').json()['versions']
    assert first['rules'][0]['covered'] and not last['rules'][0]['covered']
    assert last['rules'][0]['reconciliation']['previous_covered']
    assert model.calls[-1]['stage'] == 'reconcile'


def test_precheck_gap_and_context(scene, monkeypatch):
    sample, client, url, model, step = scene
    start = __import__('time').time()
    send(client, url, sample['main'])
    monkeypatch.setattr('preflight_ai.modules.sop_review.runner.time', lambda: start + 601)
    assert step() and model.calls[-1]['stage'] == 'precheck'
    assert not client.get(url + '/results').json()['versions']
    late = dict(sample['main'][0], segment_id='m3', seq=3, text='报告')
    assert send(client, url, [late]).json()['through']['main'] == 1
    event(client, url, 'main_end', final_seq=3)
    assert not step()
    assert send(client, url, [dict(late, segment_id='m2', seq=2)]).is_success
    assert step() and model.calls[-1]['stage'] == 'main_result'
    assert model.calls[-1]['history']


def test_model_failure_retry_does_not_publish(scene, monkeypatch):
    sample, client, url, model, step = scene
    send(client, url, sample['main'])
    task = event(client, url, 'main_end', final_seq=1)
    original = Oracle.__call__
    def invalid(self, prompt, data):
        raw = original(self, prompt, data)
        raw['rules'][0]['points'][0]['evidence'][0]['quote'] = '不存在的引用'
        return raw
    monkeypatch.setattr(Oracle, '__call__', invalid)
    clock = [__import__('time').time()]
    monkeypatch.setattr('preflight_ai.modules.sop_review.runner.time', lambda: clock[0])
    for _ in range(3):
        clock[0] += 10
        assert step()
    assert client.get(PREFIX + '/tasks/' + task).json()['status'] == 'failed'
    assert client.get(url + '/results').json()['versions'] == []
    monkeypatch.setattr(Oracle, '__call__', original)
    assert client.post(PREFIX + '/tasks/' + task + '/retry').is_success and step()
    assert client.get(url + '/results').json()['versions'][0]['through']['main'] == 1


def test_snapshot_and_auth(scene):
    _, client, _, _, _ = scene
    rules = json.loads((ROOT / 'docs/静态SOP.json').read_text(encoding='utf-8-sig'))
    payload = dict(meeting_id='all-base', rules=rules)
    assert client.post(PREFIX + '/sessions', json=payload).json()['rule_count'] == 13
    assert client.post(PREFIX + '/sessions', json=payload, headers={'Authorization': 'bad'}).status_code == 401
    rules[0]['ruleType'] = 'dynamic'
    assert client.post(PREFIX + '/sessions', json=payload).status_code == 422


def test_worker_lease_and_rules_any(scene):
    sample, client, _, model, _ = scene
    service = client.app.state.service
    rule = dict(sample['rules'][0], coverageMode='any')
    response = client.post(PREFIX + '/sessions', json=dict(meeting_id='parallel', rules=[rule]))
    ident = response.json()['session_id']
    url = PREFIX + '/sessions/' + ident
    send(client, url, sample['main'])
    event(client, url, 'main_end', final_seq=1)
    from concurrent.futures import ThreadPoolExecutor
    runners = [Runner(service, model) for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda runner: runner.step(ident), runners)) == [False, True]
    assert client.get(url + '/results').json()['versions'][0]['omissions'] == []
