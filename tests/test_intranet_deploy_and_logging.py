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


def test_fresh_db_ensure_fresh_faq_ready_allows_immediate_qa_and_preserves_003_cutover(tmp_path):
    from preflight_ai.modules.qa.turns import Turns
    from preflight_ai.platform.qa_turn_store import TurnStore

    # 1. Brand-new empty DB -> ensure_fresh_faq_ready() publishes empty snapshot once and unblocks QA
    fresh_url = f'sqlite:///{(tmp_path / "fresh_qa.db").as_posix()}'
    fresh_store = TurnStore(fresh_url, initialize=True)
    try:
        assert fresh_store.current_faq() is None
        assert fresh_store.ensure_fresh_faq_ready() is True
        assert fresh_store.ensure_fresh_faq_ready() is False  # idempotent
        assert fresh_store.current_faq() == []

        class DocOnlyKnowledge:
            def snapshot(self):
                return [['doc-1', 1, '手册.txt']]

            def search(self, scope, query):
                return [{
                    'chunk_id': 'doc-1/v1/1',
                    'document_id': 'doc-1',
                    'version': 'v1',
                    'file_name': '手册.txt',
                    'preview_url': 'https://files.example.com/manual.txt',
                    'quote': '乘务员须在起飞前两小时完成航前准备。',
                    'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
                }]

        def model(operation, payload, schema):
            assert operation == 'answer'
            return schema(
                paragraphs=[{
                    'text': '乘务员须在起飞前两小时完成航前准备。',
                    'citations': [{'chunk_id': 'doc-1/v1/1', 'quote': '乘务员须在起飞前两小时完成航前准备'}],
                }],
                uncovered=[],
            )

        turns = Turns(fresh_store, knowledge=DocOnlyKnowledge(), model=model)
        assert turns.suggest('航前') == {'items': []}
        turns.submit({
            'session_id': 'c2dabdf0-42fb-4e77-8edf-31100da5d800',
            'request_id': 'fresh-ask-1',
            'question': '航前准备时间要求是什么？',
        })
        assert turns.once() is True
        done = turns.events('c2dabdf0-42fb-4e77-8edf-31100da5d800', 'fresh-ask-1')[-1][1]
        assert done['status'] == 'supported'
    finally:
        fresh_store.close()

    # 2. Stuck v1.0.0 fresh DB with pushed enabled FAQ but zero snapshots -> self-heals on upgrade
    stuck_url = f'sqlite:///{(tmp_path / "stuck_qa.db").as_posix()}'
    stuck_store = TurnStore(stuck_url, initialize=True)
    try:
        assert stuck_store.sync_item({
            'faq_id': 'faq-1', 'version': 'v1', 'operation': 'create',
            'question': '如何检查氧气瓶？', 'answer': '核对压力表处于绿色区域。',
        })['result'] == 'ok'
        assert stuck_store.sync_item({'faq_id': 'faq-1', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        assert stuck_store.current_faq() is None
        assert stuck_store.ensure_fresh_faq_ready() is True
        items = stuck_store.current_faq()
        assert len(items) == 1 and items[0]['faq_id'] == 'faq-1'
    finally:
        stuck_store.close()

    # 3. Legacy DB undergoing 003 cutover (begin_faq_sync) must NEVER be prematurely published
    legacy_url = f'sqlite:///{(tmp_path / "legacy_qa.db").as_posix()}'
    legacy_store = TurnStore(legacy_url, initialize=True)
    try:
        assert legacy_store.replace_faq(0, '"legacy-v1"', [{
            'faq_id': 'old-1', 'version': 'v1', 'question': '旧问题？', 'answer': '旧答案。',
        }]) is True
        legacy_store.begin_faq_sync()
        assert legacy_store.current_faq() is None
        assert legacy_store.ensure_fresh_faq_ready() is False
        assert legacy_store.current_faq() is None
    finally:
        legacy_store.close()


def test_qa_worker_bootstrap_flag_and_allinone_migrations_cmd(tmp_path, monkeypatch, caplog):
    import sys
    from types import SimpleNamespace

    from preflight_ai.app import allinone, qa_worker
    from preflight_ai.platform.qa_turn_store import TurnStore

    # Verify allinone.run_migrations passes --bootstrap-empty-faq to qa-migrate
    recorded_cmds = []

    def fake_run(cmd, check=False):
        recorded_cmds.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(allinone.subprocess, 'run', fake_run)
    allinone.run_migrations(qa_enabled=True, python_bin='python3')
    assert recorded_cmds == [
        ['python3', '-m', 'preflight_ai.app.v07_worker', '--init-db'],
        ['python3', '-m', 'preflight_ai.app.qa_worker', '--init-db', '--bootstrap-empty-faq'],
    ]

    # Verify qa_worker --init-db --bootstrap-empty-faq initializes DB, publishes empty FAQ, and logs event
    db_url = f'sqlite:///{(tmp_path / "worker_boot.db").as_posix()}'
    monkeypatch.setenv('DATABASE_URL', db_url)
    monkeypatch.delenv('QA_DATABASE_URL', raising=False)
    monkeypatch.setattr(qa_worker, 'configure_logging', lambda *a, **k: None)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db', '--bootstrap-empty-faq'])
    with caplog.at_level(logging.INFO, logger='preflight_ai.app.qa_worker'):
        qa_worker.main()
    assert any('qa_fresh_faq_bootstrapped' in rec.message for rec in caplog.records)

    store = TurnStore(db_url)
    try:
        assert store.current_faq() == []
    finally:
        store.close()


def test_allinone_supervise_non_critical_worker_backoff_and_recovery(monkeypatch):
    from preflight_ai.app import allinone

    now = [100.0]
    monkeypatch.setattr(allinone, 'monotonic', lambda: now[0])

    class FakeProc:
        def __init__(self, pid, rc_seq):
            self.pid = pid
            self._rc_seq = list(rc_seq)
            self.terminated = False

        def poll(self):
            if self.terminated:
                return 0
            if len(self._rc_seq) > 1:
                return self._rc_seq.pop(0)
            return self._rc_seq[0]

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

    worker_starts = [0]
    api_proc = FakeProc(101, [None])
    signal_handler = {}

    def fake_signal(sig, handler):
        signal_handler[sig] = handler

    def fake_popen(cmd):
        if cmd == ['api']:
            return api_proc
        worker_starts[0] += 1
        if worker_starts[0] == 1:
            raise OSError('transient spawn failure')
        if worker_starts[0] == 2:
            return FakeProc(202, [1])
        return FakeProc(203, [None])

    ticks = [0]

    def fake_sleep(dt):
        now[0] += 5.0
        ticks[0] += 1
        if ticks[0] >= 16:
            # Stop cleanly after worker has recovered and run >60s
            signal_handler[allinone.signal.SIGTERM](allinone.signal.SIGTERM, None)

    monkeypatch.setattr(allinone.signal, 'signal', fake_signal)
    monkeypatch.setattr(allinone.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(allinone, 'sleep', fake_sleep)

    specs = [
        allinone.ManagedProcess(name='api', cmd=['api'], critical=True),
        allinone.ManagedProcess(name='worker', cmd=['worker'], critical=False),
    ]
    rc = allinone.supervise(specs, grace_seconds=1.0)
    assert rc == 0
    assert worker_starts[0] == 3
    assert specs[1].consecutive_failures == 0  # Reset after staying healthy >= 60s
    assert api_proc.terminated is True


def test_intranet_deploy_scripts_lf_and_app_only_upgrade_guard():
    deploy_sh = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    pack_sh = REPO_ROOT / 'deploy' / 'intranet' / 'pack_offline.sh'
    doc_md = REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md'

    for script in (deploy_sh, pack_sh):
        raw = script.read_bytes()
        assert b'\r\n' not in raw, f'{script.name} must use LF line endings for Linux bash'

    deploy_text = deploy_sh.read_text(encoding='utf-8')
    assert 'bash deploy.sh' in deploy_text
    assert 'rm -f "${ENV_FILE}.bak"' in deploy_text
    assert 'elif [[ -d "$target" ]]; then' in deploy_text
    assert '"${target}/images/"*.tar' not in deploy_text
    assert 'if [[ ${#candidates[@]} -gt 1 ]]; then' in deploy_text

    pack_text = pack_sh.read_text(encoding='utf-8')
    assert 'chmod 0755 "${STAGE_DIR}/deploy.sh"' in pack_text
    assert 'if [[ "$APP_ONLY" -eq 0 ]]; then' in pack_text

    doc_text = doc_md.read_text(encoding='utf-8')
    assert 'bash deploy.sh --no-mkdir up' in doc_text
    assert 'bash deploy.sh --no-mkdir upgrade' in doc_text
    assert './deploy.sh' not in doc_text
