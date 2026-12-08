"""Tests for centralized logging, unified 3-module auth, allinone supervisor, and intranet compose."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr
import yaml

from preflight_ai.app.allinone import build_process_specs
from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
from preflight_ai.platform.logging_setup import configure_logging, redact_secrets


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_redact_secrets_masks_tokens_keys_and_dsn_passwords():
    sample = (
        'Authorization: Bearer NH-SuperSecret-123 '
        'Apikey dcbn0secretkey '
        'api_key=my_secret_val password="topsecret" '
        'dsn=postgresql+psycopg://preflight:NH_Pg_Pass@postgres:5432/preflight'
    )
    redacted = redact_secrets(sample)
    assert 'NH-SuperSecret-123' not in redacted
    assert 'dcbn0secretkey' not in redacted
    assert 'my_secret_val' not in redacted
    assert 'topsecret' not in redacted
    assert 'NH_Pg_Pass' not in redacted
    assert 'Authorization: ***' in redacted
    assert 'Apikey ***' in redacted
    assert redact_secrets('header=Bearer Tok999') == 'header=Bearer ***'
    assert 'postgresql+psycopg://preflight:***@postgres:5432/preflight' in redacted


def test_configure_logging_writes_rotating_redacted_file(tmp_path):
    root = logging.getLogger()
    prev_level = root.level
    prev_key = getattr(root, '_preflight_log_key', None)
    configure_logging('unit-test-svc', level='INFO', log_dir=str(tmp_path), force=True)
    try:
        test_logger = logging.getLogger('preflight.test.redact')
        test_logger.info('probe header=Bearer SecretTok123 apikey=abc999xyz')
        for handler in root.handlers:
            handler.flush()
        log_file = tmp_path / 'unit-test-svc.log'
        assert log_file.is_file()
        content = log_file.read_text(encoding='utf-8')
        assert 'Bearer ***' in content
        assert 'SecretTok123' not in content
        assert 'abc999xyz' not in content
    finally:
        for handler in list(root.handlers):
            if getattr(handler, '_preflight_managed', False):
                root.removeHandler(handler)
                handler.close()
        root.setLevel(prev_level)
        if prev_key is None and hasattr(root, '_preflight_log_key'):
            delattr(root, '_preflight_log_key')
        else:
            root._preflight_log_key = prev_key


def test_config_prod_yaml_loads_hiagent_lexical_qa_and_unified_token():
    cfg_path = REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml'
    settings = Settings(
        _env_file=None,
        config_file=str(cfg_path),
        service_token=SecretStr('NH-Preflight-AI-2026'),
    )
    assert settings.model_backend == 'hiagent_workflow'
    assert settings.hiagent_base_url == 'https://test-agent.csair.com/api/proxy/api/v1'
    assert settings.hiagent_user_id == 'nanhang-preflight-ai'
    assert settings.sop_protocol == '0.8.0'
    assert settings.qa_enabled is True
    assert settings.qa_share_sop_ingress_token is True
    assert settings.qa_embedding_base_url == ''
    assert settings.qa_embedding_name == ''
    assert settings.risk_interpretation_enabled is True
    assert settings.auth_disabled is False


def test_unified_token_and_auth_disabled_across_all_three_modules(tmp_path):
    db_url = f'sqlite:///{(tmp_path / "unified.db").as_posix()}'

    # 1. Unified single token works for SOP, QA, and Risk; wrong token gets 401
    shared_settings = Settings(
        _env_file=None,
        database_url=db_url,
        service_token=SecretStr('NH-Preflight-AI-2026'),
        qa_enabled=True,
        qa_share_sop_ingress_token=True,
        qa_provider_token=SecretStr('NH-Preflight-AI-2026-provider'),
        risk_interpretation_enabled=True,
        risk_interpretation_record_history=False,
        auth_disabled=False,
    )
    from preflight_ai.app.qa_worker import _stores
    from preflight_ai.modules.qa.knowledge import Knowledge
    from preflight_ai.modules.qa.turns import Turns

    turn_store, index_store = _stores(shared_settings)
    turn_store.initialize()
    turn_store.publish_faq()
    index_store.initialize()
    qa_pair = (
        Turns(turn_store, knowledge=Knowledge(index_store, provider=None, parser=None), model=None),
        Knowledge(index_store, provider=None, parser=None),
    )
    app = create_app(shared_settings, qa=qa_pair)
    with TestClient(app) as client:
        # Wrong token rejected across all 3 modules
        assert client.get('/api/v1/sop/tasks/nonexistent', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert client.post('/api/v1/qa/suggestions', json={'query': 'test'}, headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert client.post('/api/v1/risk/interpret', json={}, headers={'Authorization': 'Bearer wrong'}).status_code == 401

        # Same unified NH token accepted across all 3 modules (reaches business validation/404/422)
        hdr = {'Authorization': 'Bearer NH-Preflight-AI-2026'}
        assert client.get('/api/v1/sop/tasks/nonexistent', headers=hdr).status_code == 404
        assert client.post('/api/v1/qa/suggestions', json={}, headers=hdr).status_code == 422
        assert client.post('/api/v1/risk/interpret', json={}, headers=hdr).status_code == 422

    # 2. AUTH_DISABLED=true bypasses Bearer check across all 3 modules
    open_settings = shared_settings.model_copy(update={'auth_disabled': True})
    open_app = create_app(open_settings, qa=qa_pair)
    with TestClient(open_app) as client:
        assert client.get('/api/v1/sop/tasks/nonexistent').status_code == 404
        assert client.post('/api/v1/qa/suggestions', json={}).status_code == 422
        assert client.post('/api/v1/risk/interpret', json={}).status_code == 422

    turn_store.close()
    index_store.close()


def test_allinone_process_specs_toggle_sender_and_console():
    default_specs = build_process_specs({'QA_ENABLED': 'true', 'CONSOLE_ENABLED': 'true', 'SOP_RESULT_URL': ''})
    assert [s.name for s in default_specs] == ['api', 'worker', 'qa-worker', 'test-console']

    with_sender = build_process_specs({
        'QA_ENABLED': 'true',
        'CONSOLE_ENABLED': 'false',
        'SOP_RESULT_URL': 'https://callback.internal/events',
    })
    assert [s.name for s in with_sender] == ['api', 'worker', 'qa-worker', 'sender']


def test_intranet_compose_double_container_and_no_exposed_pg_port():
    compose_path = REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml'
    data = yaml.safe_load(compose_path.read_text(encoding='utf-8'))
    services = data['services']
    assert set(services.keys()) == {'postgres', 'app'}
    assert 'ports' not in services['postgres']
    assert any('/var/lib/postgresql/data' in v for v in services['postgres']['volumes'])
    app_ports = services['app']['ports']
    assert any('18117' in p and ':8443' in p for p in app_ports)
    assert any('18118' in p and ':18118' in p for p in app_ports)
    assert any('/var/log/preflight-ai' in v for v in services['app']['volumes'])
