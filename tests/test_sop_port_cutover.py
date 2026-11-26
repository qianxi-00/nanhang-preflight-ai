from fastapi.testclient import TestClient

from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
from test_sop_v07_runtime import BASE, TOKEN, end, ingest, start
from test_sop_v08_runtime import open_meeting


def test_existing_meeting_finishes_on_original_protocol_at_same_port(tmp_path):
    conf = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "shared.db"}', service_token='integration-token')
    with TestClient(create_app(conf), headers=TOKEN) as old:
        assert start(old, 'started-before-cutover').status_code == 201
    from preflight_ai.app.sop_primary import create_app as primary
    with TestClient(primary(conf), headers=TOKEN) as client:
        assert start(client, 'started-before-cutover').status_code == 200
        assert ingest(client, 'started-before-cutover', [1]).status_code == 200
        assert end(client, 'started-before-cutover', 1).status_code == 202
        assert start(client, 'new-client').status_code == 422
        assert open_meeting(client, 'new-client').status_code == 201
        assert end(client, 'new-client', 1).status_code == 404
        receipt = ingest(client, 'new-client', [1], final=True).json()
        assert receipt['is_final'] and client.get(BASE+'/tasks/'+receipt['review_task_id']).is_success
