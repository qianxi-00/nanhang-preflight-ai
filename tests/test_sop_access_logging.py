import logging
import subprocess
import sys

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from test_sop_v08_runtime import BASE, TOKEN, api, ingest, open_meeting, source


def test_access_logs_correlate_request_and_meeting_without_business_text(tmp_path, caplog):
    with TestClient(api(tmp_path), headers=TOKEN) as client, caplog.at_level(logging.INFO, logger='sop.v07.api'):
        assert open_meeting(client, 'logged').status_code == 201
        assert ingest(client, 'logged', [], segments=[source(1, 'PRIVATE_TRANSCRIPT')]).status_code == 200
        reply = client.post(f'{BASE}/meetings/logged/minutes/generate', json={'supplement_used': False})
        assert reply.status_code == 409
    access = [row.getMessage() for row in caplog.records if row.name == 'sop.v07.api']
    assert len(access) == 3
    assert all("meeting_id='logged'" in row and 'duration_ms=' in row for row in access)
    assert any(f"request_id={reply.json()['request_id']}" in row and 'status=409' in row for row in access)
    assert any('/meetings/{meeting_id}/minutes/generate' in row for row in access)
    assert 'PRIVATE_TRANSCRIPT' not in caplog.text


def test_storage_errors_log_the_exception_type_without_sql_or_parameters(tmp_path, caplog, monkeypatch):
    app = api(tmp_path)

    def unavailable(payload):
        raise OperationalError('PRIVATE_SQL', {}, ValueError('PRIVATE_PARAMETERS'))

    monkeypatch.setattr(app.state.service, 'start', unavailable)
    with TestClient(app, headers=TOKEN) as client, caplog.at_level(logging.INFO, logger='sop.v07.api'):
        reply = open_meeting(client, 'database')
    assert reply.status_code == 503
    assert 'OperationalError' in caplog.text and reply.json()['request_id'] in caplog.text
    assert 'PRIVATE_SQL' not in caplog.text and 'PRIVATE_PARAMETERS' not in caplog.text


def test_default_uvicorn_logging_emits_access_records():
    code = '''
import logging.config
from fastapi.testclient import TestClient
from uvicorn.config import LOGGING_CONFIG
from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
logging.config.dictConfig(LOGGING_CONFIG)
token = 'synthetic'
app = create_app(Settings(_env_file=None, database_url='sqlite:///:memory:', service_token=token, qa_enabled=False))
with TestClient(app, headers={'Authorization': 'Bearer ' + token}) as client:
    assert client.post('/api/v1/sop/transcripts', json={}).status_code == 422
'''
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'api_access' in result.stderr and 'status=422' in result.stderr
