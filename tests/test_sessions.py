from fastapi.testclient import TestClient

from preflight_ai.app.api import create_app
from preflight_ai.platform.config import Settings


def test_session_snapshot_is_immutable(tmp_path):
    settings = Settings(database_url=f'sqlite:///{tmp_path}/test.db', service_token='unit')
    client = TestClient(create_app(settings), headers={'Authorization': 'Bearer unit'})
    url = '/api/v1/sop/sessions'
    rule = {'id': 'base-1', 'name': '检查', 'ruleType': 'base', 'enabled': True, 'coverageMode': 'all', 'recognitionPoints': [{'name': '签到', 'description': '确认签到'}]}
    payload = {'meeting_id': 'demo', 'rules': [rule]}
    first = client.post(url, json=payload)
    assert first.is_success
    assert client.post(url, json=payload).json() == first.json()
    rule['name'] = '变更'
    assert client.post(url, json=payload).status_code == 409
