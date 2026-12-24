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
        'QA_EMBEDDING_API_KEY=sk-emb-secret-111 '
        'QA_RERANK_API_KEY="rk-rerank-222" '
        'HIAGENT_API_KEY=dcbn0-hiagent-333 '
        'MODEL_API_KEY=sk-model-444 '
        'DIFY_API_KEY=app-dify-555 '
        'SERVICE_TOKEN=NH-ServiceTok-666 '
        'MYSQL_PASSWORD=MySqlSecret777 '
        'TENCENTCLOUD_SECRET_KEY=TcSecret888 '
        'cost_token=123 costToken=456 input_tokens=50 output_tokens=20 '
        'reasoning_tokens=15 max_tokens=32768 tokens=10 qa_share_token=True has_qa_token=True '
        'dsn=postgresql+psycopg://preflight:NH_Pg_Pass@postgres:5432/preflight '
        'mysql=mysql://preflight:NH_Mysql_Pass@10.0.0.1:3306/preflight '
        'ob_enc=mysql+pymysql://user%40tenant%23cluster:Ob%40Pass%231@10.0.0.8:2881/preflight?charset=utf8mb4 '
        'ob_raw=mysql+pymysql://user@tenant#cluster:SecretPass@10.0.0.9:2881/preflight '
        'ob_at_pw=mysql+pymysql://user@tenant#cluster:P@ss@word@10.0.0.10:2881/preflight '
        'nopw=mysql://10.0.0.11:3306/preflight'
    )
    redacted = redact_secrets(sample)
    for leaked in (
        'NH-SuperSecret-123',
        'dcbn0secretkey',
        'my_secret_val',
        'topsecret',
        'sk-emb-secret-111',
        'rk-rerank-222',
        'dcbn0-hiagent-333',
        'sk-model-444',
        'app-dify-555',
        'NH-ServiceTok-666',
        'MySqlSecret777',
        'TcSecret888',
        'NH_Pg_Pass',
        'NH_Mysql_Pass',
        'Ob%40Pass%231',
        'SecretPass',
        'P@ss@word',
    ):
        assert leaked not in redacted, f'secret leaked: {leaked}'
    assert 'QA_EMBEDDING_API_KEY=***' in redacted
    assert 'QA_RERANK_API_KEY="***"' in redacted
    assert 'HIAGENT_API_KEY=***' in redacted
    assert 'SERVICE_TOKEN=***' in redacted
    assert 'cost_token=123' in redacted
    assert 'costToken=456' in redacted
    assert 'input_tokens=50' in redacted
    assert 'output_tokens=20' in redacted
    assert 'reasoning_tokens=15' in redacted
    assert 'max_tokens=32768' in redacted
    assert 'tokens=10' in redacted
    assert 'qa_share_token=True' in redacted
    assert 'has_qa_token=True' in redacted
    assert 'Authorization: ***' in redacted
    assert 'Apikey ***' in redacted
    assert redact_secrets('header=Bearer Tok999') == 'header=Bearer ***'
    assert 'postgresql+psycopg://preflight:***@postgres:5432/preflight' in redacted
    assert 'mysql://preflight:***@10.0.0.1:3306/preflight' in redacted
    assert 'mysql+pymysql://user%40tenant%23cluster:***@10.0.0.8:2881/preflight?charset=utf8mb4' in redacted
    assert 'mysql+pymysql://user@tenant#cluster:***@10.0.0.9:2881/preflight' in redacted
    assert 'mysql+pymysql://user@tenant#cluster:***@10.0.0.10:2881/preflight' in redacted
    assert 'nopw=mysql://10.0.0.11:3306/preflight' in redacted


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


def test_logging_formatter_and_containers_pin_asia_shanghai():
    from preflight_ai.platform.logging_setup import _make_formatter

    formatter = _make_formatter()
    rec = logging.LogRecord('preflight.tz', logging.INFO, __file__, 1, 'hello', (), None)
    rec.created = 0.0
    rec.msecs = 0.0
    assert formatter.format(rec).startswith('1970-01-01 08:00:00.000 ')

    dockerfile = (REPO_ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'TZ=Asia/Shanghai' in dockerfile
    ingress_compose = (REPO_ROOT / 'deploy' / 'compose.ingress.yaml').read_text(encoding='utf-8')
    assert 'Asia/Shanghai' in ingress_compose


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


def test_intranet_compose_external_db_only_no_embedded_mysql():
    compose_path = REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml'
    raw_text = compose_path.read_text(encoding='utf-8')
    data = yaml.safe_load(raw_text)
    services = data['services']
    assert set(services.keys()) == {'app'}
    assert 'mysql' not in services
    assert 'embedded-mysql' not in raw_text
    assert 'mysql:8.0.39' not in raw_text
    assert 'NH_Mysql_' not in raw_text

    app = services['app']
    assert 'depends_on' not in app
    app_env = app['environment']
    for key in ('DATABASE_URL', 'CONSOLE_DATABASE_URL'):
        val = str(app_env[key])
        assert val.startswith('${DATABASE_URL:?')
        # Guard against nested ${...${...}...} interpolation edge cases in Docker Compose
        assert val.count('${') == 1, f'{key} must not use nested variable interpolation: {val}'
    app_ports = app['ports']
    assert any('18117' in p and ':8443' in p for p in app_ports)
    assert any('18118' in p and ':18118' in p for p in app_ports)
    assert any('/var/log/preflight-ai' in v for v in app['volumes'])
    assert any('/var/lib/test-console' in v for v in app['volumes'])
    assert not any('/var/lib/mysql' in v for v in app['volumes'])


def test_dev_mysql_and_qa_compose_overlays():
    class _ComposeLoader(yaml.SafeLoader):
        pass

    _ComposeLoader.add_constructor('!reset', lambda loader, node: ('!reset', loader.construct_scalar(node)))

    mysql_overlay_path = REPO_ROOT / 'deploy' / 'compose.mysql.yaml'
    mysql_raw = mysql_overlay_path.read_text(encoding='utf-8')
    assert 'depends_on: !reset' not in mysql_raw, (
        'Parent-level `depends_on: !reset` drops all child dependencies in Docker Compose; '
        'use key-level `postgres: !reset null` instead.'
    )
    assert 'postgres: !reset null' in mysql_raw
    mysql_data = yaml.load(mysql_raw, Loader=_ComposeLoader)

    services = mysql_data['services']
    assert services['postgres']['profiles'] == ['legacy-pg']
    assert 'mysql:8.0.39' in services['mysql']['image']
    assert 'mysql_data:/var/lib/mysql' in services['mysql']['volumes']
    assert '--character-set-server=utf8mb4' in services['mysql']['command']
    assert '--max-allowed-packet=67108864' in services['mysql']['command']
    assert '--max-connections=300' in services['mysql']['command']
    assert services['migrate']['depends_on']['postgres'] == ('!reset', 'null')
    assert services['migrate']['depends_on']['mysql'] == {'condition': 'service_healthy'}
    assert 'mysql_data' in mysql_data['volumes']
    assert 'data' not in mysql_data['volumes']

    qa_data = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.qa.yaml').read_text(encoding='utf-8'))
    qa_cmd = qa_data['services']['qa-migrate']['command']
    assert '--init-db' in qa_cmd
    assert '--bootstrap-empty-faq' in qa_cmd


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

    import inspect

    _legacy_kw = {'legacy_cutover': True} if 'legacy_cutover' in inspect.signature(TurnStore.__init__).parameters else {}

    # 2. Stuck v1.0.0 fresh DB with pushed enabled FAQ but zero snapshots -> self-heals on upgrade
    stuck_url = f'sqlite:///{(tmp_path / "stuck_qa.db").as_posix()}'
    stuck_store = TurnStore(stuck_url, initialize=True, **_legacy_kw)
    try:
        assert stuck_store.sync_item({
            'faq_id': 'faq-1', 'version': 'v1', 'operation': 'create',
            'question': '如何检查氧气瓶？', 'answer': '核对压力表处于绿色区域。',
        })['result'] == 'ok'
        assert stuck_store.sync_item({'faq_id': 'faq-1', 'version': 'v2', 'operation': 'enable'})['result'] == 'ok'
        assert stuck_store.current_faq() is None
    finally:
        stuck_store.close()
    healed_store = TurnStore(stuck_url, initialize=False)
    try:
        assert healed_store.ensure_fresh_faq_ready() is True
        items = healed_store.current_faq()
        assert len(items) == 1 and items[0]['faq_id'] == 'faq-1'
    finally:
        healed_store.close()

    # 3. Legacy DB undergoing 003 cutover (begin_faq_sync) must NEVER be prematurely published
    legacy_url = f'sqlite:///{(tmp_path / "legacy_qa.db").as_posix()}'
    legacy_store = TurnStore(legacy_url, initialize=True, **_legacy_kw)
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
    env_example = REPO_ROOT / 'deploy' / 'intranet' / '.env.example'
    doc_md = REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md'

    for script in (deploy_sh, pack_sh):
        raw = script.read_bytes()
        assert b'\r' not in raw, f'{script.name} must use pure LF line endings for Linux bash'

    deploy_text = deploy_sh.read_text(encoding='utf-8')
    assert 'bash deploy.sh' in deploy_text
    assert 'sed -i.bak' not in deploy_text
    assert 'umask 077' in deploy_text
    assert 'mktemp ' in deploy_text
    assert 'setfacl -R -P' in deploy_text
    assert 'chown -hR' in deploy_text
    assert 'elif [[ -d "$target" ]]; then' in deploy_text
    assert '"${target}/images/"*.tar' not in deploy_text
    assert 'if [[ ${#candidates[@]} -gt 1 ]]; then' in deploy_text
    assert '--profile embedded-mysql' not in deploy_text
    assert 'DB_MODE' not in deploy_text
    assert 'MYSQL_IMAGE' not in deploy_text
    assert 'mysqldump' not in deploy_text
    assert 'NH_Mysql_' not in deploy_text
    assert 'redact_database_url' in deploy_text
    assert r"sed -E 's|^([a-zA-Z0-9+._-]+://[^:/]+):[^/]*@|\1:***@|'" in deploy_text
    assert 'REPLACE_WITH_DB_PASSWORD' in deploy_text
    assert '@mysql(:|/)' in deploy_text
    assert 'supervisor|api|worker|qa-worker|sender|console|docker' in deploy_text
    assert 'restart)  dc up -d --no-deps --force-recreate app && wait_healthy 120 ;;' in deploy_text
    assert 'dc restart app' not in deploy_text
    assert '--remove-orphans' in deploy_text
    assert 'warn_legacy_postgres' in deploy_text
    assert 'go+rwx' not in deploy_text
    assert 'chmod 777' not in deploy_text
    assert 'dotenv_quote' in pack_sh.read_text(encoding='utf-8')
    assert '--sync-config' in deploy_text

    pack_text = pack_sh.read_text(encoding='utf-8')
    assert 'chmod 0755 "${STAGE_DIR}/deploy.sh"' in pack_text
    assert 'mysql:8.0.39' not in pack_text
    assert 'mysql-addon' not in pack_text
    assert 'MYSQL_ADDON_README.txt' not in pack_text
    assert 'export_mysql_image' not in pack_text
    assert 'DB_MODE' not in pack_text
    assert 'NH_Mysql_' not in pack_text
    assert '--app-only' in pack_text
    assert '--no-split|--dir-only' in pack_text
    assert 'SPLIT_SIZE="95m"' in pack_text
    assert 'SHA256SUMS.txt' in pack_text
    assert 'README.txt' in pack_text
    assert 'if [[ "$APP_ONLY" -eq 0 ]]; then' in pack_text
    assert 'REPLACE_WITH_YOUR_HIAGENT_API_KEY' in pack_text
    assert 'REPLACE_WITH_DB_PASSWORD' in pack_text
    assert ':2881/' in pack_text
    assert 'cp "${SCRIPT_DIR}/sql/drop_legacy_21_tables.sql" "${STAGE_DIR}/sql/drop_legacy_21_tables.sql"' in pack_text
    assert 'sql/drop_legacy_21_tables.sql' in pack_text.split('hash_files=(', 1)[1].split(')', 1)[0]

    dockerfile_text = (REPO_ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'COPY tools/migrate_tables_to_icc_ai.py ./tools/migrate_tables_to_icc_ai.py' in dockerfile_text
    dockerignore_lines = (REPO_ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
    assert '!tools/migrate_tables_to_icc_ai.py' in dockerignore_lines

    env_text = env_example.read_text(encoding='utf-8')
    assert 'DB_MODE' not in env_text
    assert 'MYSQL_IMAGE' not in env_text
    assert 'MYSQL_ROOT_PASSWORD' not in env_text
    assert 'NH_Mysql_' not in env_text
    assert "DATABASE_URL='mysql+pymysql://" in env_text
    assert ':2881/' in env_text
    assert 'REPLACE_WITH_DB_PASSWORD' in env_text
    assert '%40' in env_text and '%23' in env_text
    assert 'SERVICE_TOKEN=REPLACE_WITH_SERVICE_TOKEN' in env_text
    assert 'CONSOLE_ACCESS_PASSWORD=REPLACE_WITH_CONSOLE_PASSWORD' in env_text
    assert '# CONSOLE_ALLOW_ANONYMOUS=false' in env_text
    assert '# CONSOLE_ALLOWED_TARGET_ORIGINS=' in env_text
    assert '# CONSOLE_CALLBACK_SECRET=' in env_text
    assert 'APP_VERSION=v2.1.2' in env_text
    assert 'HIAGENT_BASE_URL=https://test-agent.csair.com/api/proxy/api/v1' in env_text
    assert 'HIAGENT_USER_ID=nanhang-preflight-ai' in env_text

    # v2.1.2: zero hardcoded NH-Preflight-AI-2026 fallback in intranet deploy files & docs
    for rel_path in (
        'deploy/intranet/docker-compose.yaml',
        'deploy/intranet/.env.example',
        'deploy/intranet/pack_offline.sh',
        'docs/deployment/intranet-production-deploy.md',
    ):
        txt = (REPO_ROOT / rel_path).read_text(encoding='utf-8')
        assert 'NH-Preflight-AI-2026' not in txt, f'hardcoded NH-Preflight-AI-2026 found in {rel_path}'
    for cb_key in (
        'SOP_RESULT_URL=',
        'SOP_RESULT_TOKEN=',
        'SOP_RESULT_ALLOW_HTTP_URLS=',
        'QA_PROVIDER_BASE_URL=',
        'QA_PROVIDER_TOKEN=',
        'QA_FILE_ORIGIN=',
        'QA_FILE_TOKEN=',
    ):
        assert f'\n{cb_key}' in env_text.replace('\r\n', '\n'), f'.env.example must uncomment {cb_key}'
        assert f'\n{cb_key}' in pack_text.replace('\r\n', '\n'), f'pack_offline.sh must uncomment {cb_key}'

    doc_text = doc_md.read_text(encoding='utf-8')
    assert 'bash deploy.sh --no-mkdir up' in doc_text
    assert 'bash deploy.sh --no-mkdir upgrade' in doc_text
    assert 'bash deploy.sh --no-mkdir restart' in doc_text
    assert './deploy.sh' not in doc_text
    assert 'DB_MODE=embedded' not in doc_text
    assert 'mysql:8.0.39' not in doc_text
    assert 'mysql-8.0.39.tar' not in doc_text
    assert 'NH_Mysql_' not in doc_text
    assert '2881' in doc_text
    assert '%40' in doc_text and '%23' in doc_text
    assert '%24' in doc_text and '单引号' in doc_text
    assert 'CREATE DATABASE IF NOT EXISTS preflight' in doc_text
    assert 'GRANT SELECT, INSERT, UPDATE, DELETE' in doc_text
    assert 'sql/drop_legacy_21_tables.sql' in doc_text
    assert 'DROP TABLE IF EXISTS `sop_v07_meetings`;' in doc_text
    assert 'DROP TABLE IF EXISTS `risk_interpretation_runs`;' in doc_text
    assert 'QA_PROVIDER_BASE_URL' in doc_text
    assert 'QA_FILE_ORIGIN' in doc_text
    assert '--verify-only --drop-old' in doc_text

    # Ensure zero legacy sop_primary module references or dify mentions across deploy/
    for deploy_file in (REPO_ROOT / 'deploy').rglob('*'):
        if deploy_file.is_file():
            content = deploy_file.read_text(encoding='utf-8', errors='ignore')
            assert 'sop_primary' not in content, f'stale sop_primary found in {deploy_file}'
            assert 'dify' not in content.lower(), f'stale dify found in {deploy_file}'


def test_deploy_sh_redact_database_url_handles_oceanbase_unescaped_at_and_passwordless():
    import re
    import shutil
    import subprocess

    deploy_sh = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    deploy_text = deploy_sh.read_text(encoding='utf-8')
    match = re.search(r"sed -E 's\|([^|]+)\|([^|]+)\|'", deploy_text)
    assert match is not None
    py_pattern = re.compile(match.group(1))
    py_repl = match.group(2)

    cases = [
        (
            'mysql+pymysql://user%40tenant%23cluster:SecretPass@10.0.0.8:2881/preflight?charset=utf8mb4',
            'mysql+pymysql://user%40tenant%23cluster:***@10.0.0.8:2881/preflight?charset=utf8mb4',
        ),
        (
            'mysql+pymysql://user@tenant#cluster:SecretPass@10.0.0.8:2881/preflight?charset=utf8mb4',
            'mysql+pymysql://user@tenant#cluster:***@10.0.0.8:2881/preflight?charset=utf8mb4',
        ),
        (
            'mysql+pymysql://user@tenant#cluster:P@ss@word@10.0.0.8:2881/preflight',
            'mysql+pymysql://user@tenant#cluster:***@10.0.0.8:2881/preflight',
        ),
        ('sqlite:///tmp/preflight.db', 'sqlite:///tmp/preflight.db'),
        ('mysql://10.0.0.1:3306/preflight', 'mysql://10.0.0.1:3306/preflight'),
        ('mysql://10.0.0.1/preflight', 'mysql://10.0.0.1/preflight'),
        ('mysql+pymysql://preflight@10.0.0.1:3306/preflight', 'mysql+pymysql://preflight@10.0.0.1:3306/preflight'),
    ]
    for raw, expected in cases:
        assert py_pattern.sub(py_repl, raw) == expected

    bash_bin = shutil.which('bash')
    if bash_bin:
        import shlex

        fn_match = re.search(r'redact_database_url\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
        assert fn_match is not None
        fn_src = fn_match.group(0)
        calls = '\n'.join(f'redact_database_url {shlex.quote(raw)}' for raw, _ in cases)
        script = f'{fn_src}\n{calls}\n'.encode('utf-8')
        proc = subprocess.run([bash_bin], input=script, capture_output=True, check=True)
        lines = proc.stdout.decode('utf-8').splitlines()
        assert lines == [expected for _, expected in cases]


def test_intranet_compose_passes_through_v120_optional_env_vars_and_settings_compat(tmp_path, monkeypatch):
    compose_path = REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml'
    data = yaml.safe_load(compose_path.read_text(encoding='utf-8'))
    app_env = data['services']['app']['environment']

    expected_interpolations = {
        # Embedding
        'QA_EMBEDDING_BASE_URL': '${QA_EMBEDDING_BASE_URL:-}',
        'QA_EMBEDDING_NAME': '${QA_EMBEDDING_NAME:-}',
        'QA_EMBEDDING_API_KEY': '${QA_EMBEDDING_API_KEY:-}',
        'QA_EMBEDDING_DIMENSIONS': '${QA_EMBEDDING_DIMENSIONS:-}',
        'QA_EMBEDDING_TIMEOUT_SECONDS': '${QA_EMBEDDING_TIMEOUT_SECONDS:-}',
        'QA_EMBEDDING_RETRIES': '${QA_EMBEDDING_RETRIES:-}',
        'QA_EMBEDDING_CA_FILE': '${QA_EMBEDDING_CA_FILE:-}',
        'QA_EMBEDDING_QUERY_INSTRUCTION': '${QA_EMBEDDING_QUERY_INSTRUCTION:-}',
        # Rerank
        'QA_RERANK_BASE_URL': '${QA_RERANK_BASE_URL:-}',
        'QA_RERANK_NAME': '${QA_RERANK_NAME:-}',
        'QA_RERANK_API_KEY': '${QA_RERANK_API_KEY:-}',
        'QA_RERANK_TIMEOUT_SECONDS': '${QA_RERANK_TIMEOUT_SECONDS:-}',
        'QA_RERANK_RETRIES': '${QA_RERANK_RETRIES:-}',
        'QA_RERANK_CA_FILE': '${QA_RERANK_CA_FILE:-}',
        'QA_RERANK_INSTRUCTION': '${QA_RERANK_INSTRUCTION:-}',
        # HiAgent v2.0.0 pass-throughs
        'HIAGENT_CA_FILE': '${HIAGENT_CA_FILE:-}',
        'HIAGENT_SOP_REVIEW_API_KEY': '${HIAGENT_SOP_REVIEW_API_KEY:-}',
        'HIAGENT_SOP_FINAL_REVIEW_API_KEY': '${HIAGENT_SOP_FINAL_REVIEW_API_KEY:-}',
        'HIAGENT_MINUTES_ROUTE_API_KEY': '${HIAGENT_MINUTES_ROUTE_API_KEY:-}',
        'HIAGENT_MINUTES_COMPOSE_API_KEY': '${HIAGENT_MINUTES_COMPOSE_API_KEY:-}',
        'HIAGENT_QA_API_KEY': '${HIAGENT_QA_API_KEY:-}',
        'HIAGENT_RISK_INTERPRETATION_API_KEY': '${HIAGENT_RISK_INTERPRETATION_API_KEY:-}',
        # Model budget & retries
        'V07_MODEL_CONTEXT_TOKENS': '${V07_MODEL_CONTEXT_TOKENS:-}',
        'V07_MODEL_OUTPUT_TOKENS': '${V07_MODEL_OUTPUT_TOKENS:-}',
        'V07_MODEL_RETRIES': '${V07_MODEL_RETRIES:-}',
        'QA_MODEL_RETRIES': '${QA_MODEL_RETRIES:-}',
        'RISK_INTERPRETATION_MODEL_RETRIES': '${RISK_INTERPRETATION_MODEL_RETRIES:-}',
        'RISK_INTERPRETATION_VALIDATION_RETRIES': '${RISK_INTERPRETATION_VALIDATION_RETRIES:-}',
        # Test Console external presets & optional ASR / callback pass-throughs
        'CONSOLE_SOP_PRESETS_FILE': '${CONSOLE_SOP_PRESETS_FILE:-}',
        'CONSOLE_ASR_BASE_URL': '${CONSOLE_ASR_BASE_URL:-}',
        'CONSOLE_ASR_HOTWORD_ID': '${CONSOLE_ASR_HOTWORD_ID:-}',
        'CONSOLE_FILE_TOKEN': '${CONSOLE_FILE_TOKEN:-}',
        'SOP_RESULT_CA_FILE': '${SOP_RESULT_CA_FILE:-}',
        'SOP_RESULT_SUCCESS_CODES': '${SOP_RESULT_SUCCESS_CODES:-}',
        'QA_PROVIDER_CA_FILE': '${QA_PROVIDER_CA_FILE:-}',
    }
    for key, expected in expected_interpolations.items():
        assert app_env.get(key) == expected, f'{key} mismatch: got {app_env.get(key)!r}'

    # P1-11: QA_CHUNK_* must pass through blank so ops edits to config.prod.yaml are never masked by compose defaults.
    assert app_env.get('QA_CHUNK_MAX_CHARS') == '${QA_CHUNK_MAX_CHARS:-}'
    assert app_env.get('QA_CHUNK_OVERLAP_CHARS') == '${QA_CHUNK_OVERLAP_CHARS:-}'
    assert app_env.get('HIAGENT_TRANSPORT_MODE') == '${HIAGENT_TRANSPORT_MODE:-async}'
    assert app_env.get('HIAGENT_PREFER_SYNC_CAPABILITIES') == (
        '${HIAGENT_PREFER_SYNC_CAPABILITIES:-["risk_interpretation","minutes_route","qa"]}'
    )

    # Blank strings injected by Compose ${VAR:-} must fall back cleanly to config.prod.yaml / defaults
    # without raising pydantic int/float ValidationError or clobbering ops edits to config.prod.yaml.
    for key in expected_interpolations:
        if not key.startswith('CONSOLE_') and key != 'SOP_RESULT_SUCCESS_CODES':
            monkeypatch.setenv(key, '')
    monkeypatch.setenv('QA_CHUNK_MAX_CHARS', '')
    monkeypatch.setenv('QA_CHUNK_OVERLAP_CHARS', '')
    monkeypatch.setenv('HIAGENT_TRANSPORT_MODE', 'async')
    monkeypatch.setenv(
        'HIAGENT_PREFER_SYNC_CAPABILITIES',
        '["risk_interpretation","minutes_route","qa"]',
    )

    settings = Settings(
        _env_file=None,
        config_file=str(REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml'),
        service_token=SecretStr('NH-Preflight-AI-2026'),
    )
    assert settings.qa_chunk_max_chars == 600
    assert settings.qa_chunk_overlap_chars == 80
    assert settings.hiagent_transport_mode == 'async'
    assert settings.hiagent_prefer_sync_capabilities == (
        'risk_interpretation',
        'minutes_route',
        'qa',
    )
    assert settings.qa_embedding_dimensions is None
    assert settings.qa_embedding_timeout_seconds == 15
    assert settings.qa_embedding_retries == 3
    assert settings.qa_rerank_timeout_seconds == 10
    assert settings.qa_rerank_retries == 3
    assert settings.v07_model_context_tokens == 112000
    assert settings.v07_model_output_tokens == 16384
    assert settings.v07_model_retries == 3
    assert settings.qa_model_retries == 3
    assert settings.risk_interpretation_model_retries == 3
    assert settings.risk_interpretation_validation_retries == 3

    # Ops edits to config.yaml (including qa.chunk_max_chars / chunk_overlap_chars) stay effective when env vars are blank,
    # and non-empty env still overrides YAML.
    custom_yaml = tmp_path / 'ops-config.yaml'
    custom_yaml.write_text(
        yaml.safe_dump({
            'model': {'retries': 2, 'context_tokens': 64000},
            'qa': {
                'chunk_max_chars': 800,
                'chunk_overlap_chars': 120,
                'embedding': {'dimensions': 512, 'timeout_seconds': 25},
            },
        }),
        encoding='utf-8',
    )
    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '1024')
    custom_settings = Settings(_env_file=None, config_file=str(custom_yaml))
    assert custom_settings.v07_model_retries == 2
    assert custom_settings.v07_model_context_tokens == 64000
    assert custom_settings.qa_chunk_max_chars == 800
    assert custom_settings.qa_chunk_overlap_chars == 120
    assert custom_settings.qa_embedding_timeout_seconds == 25
    assert custom_settings.qa_embedding_dimensions == 1024


def test_intranet_env_example_pack_offline_doc_and_hiagent_dsl_v120():
    import shutil
    import subprocess

    env_example = REPO_ROOT / 'deploy' / 'intranet' / '.env.example'
    pack_sh = REPO_ROOT / 'deploy' / 'intranet' / 'pack_offline.sh'
    doc_md = REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md'
    dsl_yaml = REPO_ROOT / 'docs' / '生产HiAgentDSL' / '南航航前协作.yaml'

    required_env_keys = (
        'QA_EMBEDDING_BASE_URL',
        'QA_EMBEDDING_NAME',
        'QA_EMBEDDING_API_KEY',
        'QA_EMBEDDING_DIMENSIONS',
        'QA_EMBEDDING_TIMEOUT_SECONDS',
        'QA_EMBEDDING_RETRIES',
        'QA_EMBEDDING_CA_FILE',
        'QA_RERANK_BASE_URL',
        'QA_RERANK_NAME',
        'QA_RERANK_API_KEY',
        'QA_RERANK_TIMEOUT_SECONDS',
        'QA_RERANK_RETRIES',
        'QA_RERANK_CA_FILE',
        'V07_MODEL_CONTEXT_TOKENS',
        'V07_MODEL_OUTPUT_TOKENS',
        'V07_MODEL_RETRIES',
        'QA_MODEL_RETRIES',
        'RISK_INTERPRETATION_MODEL_RETRIES',
        'RISK_INTERPRETATION_VALIDATION_RETRIES',
        'CONSOLE_SOP_PRESETS_FILE',
    )

    env_text = env_example.read_text(encoding='utf-8')
    pack_raw = pack_sh.read_bytes()
    assert b'\r' not in pack_raw, 'pack_offline.sh must remain pure LF'
    pack_text = pack_raw.decode('utf-8')

    for text_name, text in (('.env.example', env_text), ('pack_offline.sh', pack_text)):
        for key in required_env_keys:
            assert key in text, f'{text_name} missing {key}'
        # Ensure Embedding/Rerank vars remain commented out by default (disabled in intranet bundle)
        norm_text = text.replace('\r\n', '\n')
        assert '\nQA_EMBEDDING_DIMENSIONS=\n' not in norm_text
        assert '# QA_EMBEDDING_DIMENSIONS=' in text
        for disabled_key in (
            'QA_EMBEDDING_BASE_URL',
            'QA_EMBEDDING_NAME',
            'QA_EMBEDDING_API_KEY',
            'QA_RERANK_BASE_URL',
            'QA_RERANK_NAME',
            'QA_RERANK_API_KEY',
        ):
            assert f'\n{disabled_key}=' not in norm_text, f'{disabled_key} must be commented out in {text_name}'

    # Check git executable mode 100755 for deploy.sh and pack_offline.sh
    git_bin = shutil.which('git')
    if git_bin and (REPO_ROOT / '.git').exists():
        for script_rel in ('deploy/intranet/deploy.sh', 'deploy/intranet/pack_offline.sh'):
            stage = subprocess.run(
                [git_bin, '-C', str(REPO_ROOT), 'ls-files', '--stage', script_rel],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert stage.startswith('100755 '), f'expected 100755 for {script_rel}, got: {stage!r}'

    # Check production deployment manual covers v2.0.0 deploy, upgrade, PG cleanup, config reload & optional features
    doc_text = doc_md.read_text(encoding='utf-8')
    for marker in (
        '可选进阶配置',
        'MEDIUMBLOB',
        'QA_EMBEDDING_BASE_URL',
        'QA_EMBEDDING_CA_FILE',
        'QA_RERANK_BASE_URL',
        'V07_MODEL_CONTEXT_TOKENS',
        'V07_MODEL_OUTPUT_TOKENS',
        'Retries: 0',
        'MaxTokens: 16384',
        'CONSOLE_SOP_PRESETS_FILE',
        'QA_CHUNK_MAX_CHARS',
        '--sync-config',
        'pg_dump',
        'docker rmi pgvector/pgvector:0.8.2-pg16',
        'pgdata',
        'POSTGRES_',
        'docker restart',
        'inode',
    ):
        assert marker in doc_text, f'deployment doc missing {marker!r}'

    # Check HiAgent production workflow DSL LLM node has Retries: 0 and 16K JSON output
    dsl = yaml.safe_load(dsl_yaml.read_text(encoding='utf-8'))
    llm_nodes = [node for node in dsl.get('Nodes', []) if node.get('Type') == 'LLM']
    assert len(llm_nodes) == 1
    llm_cfg = llm_nodes[0]['Configs']['LLM']
    assert llm_cfg['Retries'] == 0
    assert llm_cfg['MaxTokens'] == 16384
    assert llm_cfg['OutputFormat'] == 'json'


def test_v212_deploy_security_hardening_compose_dockerfile_scripts_and_docs(tmp_path):
    import re
    import shlex
    import shutil
    import subprocess

    # 1. docker-compose.yaml: v2.1.2, cap_drop ALL, required SERVICE_TOKEN/CONSOLE_SOP_TOKEN,
    #    blank QA_PROVIDER_TOKEN/QA_FILE_TOKEN, console security pass-throughs, zero hardcoded tokens
    compose_raw = (REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml').read_text(encoding='utf-8')
    assert 'NH-Preflight-AI-2026' not in compose_raw
    compose_data = yaml.safe_load(compose_raw)
    app = compose_data['services']['app']
    assert app['image'] == '${APP_IMAGE:-nanhang-preflight-ai}:${APP_VERSION:-v2.1.2}'
    assert app['cap_drop'] == ['ALL']
    assert app['security_opt'] == ['no-new-privileges:true']
    env = app['environment']
    assert env['SERVICE_TOKEN'] == '${SERVICE_TOKEN:?请在 .env 中配置高熵随机 SERVICE_TOKEN}'
    assert env['CONSOLE_SOP_TOKEN'] == '${SERVICE_TOKEN:?请在 .env 中配置高熵随机 SERVICE_TOKEN}'
    assert env['QA_PROVIDER_TOKEN'] == '${QA_PROVIDER_TOKEN:-}'
    assert env['QA_FILE_TOKEN'] == '${QA_FILE_TOKEN:-}'
    assert env['CONSOLE_ALLOW_ANONYMOUS'] == '${CONSOLE_ALLOW_ANONYMOUS:-false}'
    assert env['CONSOLE_ALLOWED_TARGET_ORIGINS'] == '${CONSOLE_ALLOWED_TARGET_ORIGINS:-}'
    assert env['CONSOLE_CALLBACK_SECRET'] == '${CONSOLE_CALLBACK_SECRET:-}'

    # 2. config.prod.yaml: auth_disabled removed from project (env-only control)
    prod_cfg = yaml.safe_load((REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml').read_text(encoding='utf-8'))
    assert 'auth_disabled' not in prod_cfg.get('project', {})

    # 3. Dockerfile, .dockerignore, and all compose*.yaml uvicorn commands enforce --no-server-header
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert '--no-server-header' in dockerfile
    assert 'rm -f /app/tools/test_console/web_test.mjs' not in dockerfile
    dockerignore_lines = (REPO_ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
    assert '!tools/test_console/**' in dockerignore_lines
    assert 'tools/test_console/web_test.mjs' in dockerignore_lines
    assert dockerignore_lines.index('tools/test_console/web_test.mjs') > dockerignore_lines.index(
        '!tools/test_console/**'
    )

    class _ComposeLoader(yaml.SafeLoader):
        pass

    def _construct_reset(loader, node):
        if isinstance(node, yaml.SequenceNode):
            return ('!reset', loader.construct_sequence(node))
        if isinstance(node, yaml.MappingNode):
            return ('!reset', loader.construct_mapping(node))
        return ('!reset', loader.construct_scalar(node))

    _ComposeLoader.add_constructor('!reset', _construct_reset)
    for cname in (
        'compose.v07.yaml',
        'compose.primary.yaml',
        'compose.local.yaml',
        'compose.v08.yaml',
        'compose.ingress.yaml',
    ):
        cdata = yaml.load((REPO_ROOT / 'deploy' / cname).read_text(encoding='utf-8'), Loader=_ComposeLoader)
        uvicorn_cmds = []
        for svc in cdata.get('services', {}).values():
            cmd = svc.get('command')
            if isinstance(cmd, list) and cmd and cmd[0] == 'uvicorn':
                uvicorn_cmds.append(cmd)
        assert uvicorn_cmds, f'expected uvicorn command in deploy/{cname}'
        for cmd in uvicorn_cmds:
            assert '--no-server-header' in cmd, f'missing --no-server-header in deploy/{cname}: {cmd}'

    # 4. deploy.sh & pack_offline.sh static hardening checks & docs v2.1.2 baseline
    deploy_sh = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    pack_sh = REPO_ROOT / 'deploy' / 'intranet' / 'pack_offline.sh'
    deploy_text = deploy_sh.read_text(encoding='utf-8')
    pack_text = pack_sh.read_text(encoding='utf-8')
    assert b'\r' not in deploy_sh.read_bytes()
    assert b'\r' not in pack_sh.read_bytes()
    assert 'APP_VERSION="${env_app_version:-v2.1.2}"' in deploy_text
    assert 'umask 077' in deploy_text
    assert 'setfacl -R -P' in deploy_text
    assert 'chown -hR' in deploy_text
    assert 'sed -i.bak' not in deploy_text
    assert 'umask 077' in pack_text
    assert 'CONSOLE_ACCESS_PASSWORD=' in pack_text
    assert '# CONSOLE_ALLOW_ANONYMOUS=false' in pack_text
    assert '# CONSOLE_ALLOWED_TARGET_ORIGINS=' in pack_text
    assert '# CONSOLE_CALLBACK_SECRET=' in pack_text
    assert 'NH-Preflight-AI-2026' not in pack_text

    doc_text = (REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md').read_text(encoding='utf-8')
    for marker in (
        'v2.1.2',
        '--no-server-header',
        'X-Content-Type-Options: nosniff',
        'CONSOLE_ACCESS_PASSWORD',
        'CONSOLE_ALLOW_ANONYMOUS',
        'CONSOLE_ALLOWED_TARGET_ORIGINS',
        "cap_drop: ['ALL']",
        '轮换',
    ):
        assert marker in doc_text, f'deployment doc missing v2.1.2 marker {marker!r}'

    # 5. Runtime bash checks for deploy.sh & pack_offline.sh security guards
    bash_bin = shutil.which('bash')
    if bash_bin:
        syntax = subprocess.run([bash_bin, '-n', str(deploy_sh), str(pack_sh)], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr

        # (a) Missing arg for --env-file / --data-dir / --log-dir exits non-zero cleanly
        for flag in ('--env-file', '--data-dir', '--log-dir'):
            res = subprocess.run([bash_bin, str(deploy_sh), flag], capture_output=True, text=True, encoding='utf-8')
            assert res.returncode != 0
            assert 'unbound variable' not in res.stderr.lower()

        # (b) strip_url_userinfo, service_token_issue, console_password_issue, set_env_app_version
        helpers = '\n'.join(
            re.search(pat, deploy_text, re.DOTALL).group(0)
            for pat in (
                r'strip_url_userinfo\(\)\s*\{.*?\n\}',
                r'is_truthy\(\)\s*\{.*?\n\}',
                r'service_token_issue\(\)\s*\{.*?\n\}',
                r'console_password_issue\(\)\s*\{.*?\n\}',
                r'validate_app_version\(\)\s*\{.*?\n\}',
                r'set_env_app_version\(\)\s*\{.*?\n\}',
            )
        )
        env_work = tmp_path / 'atomic.env'
        env_work.write_text('SERVICE_TOKEN=abc\nAPP_VERSION=v2.1.1\n', encoding='utf-8')
        check_script = (
            'set -euo pipefail\n'
            f'{helpers}\n'
            f'ENV_FILE={shlex.quote(env_work.as_posix())}\n'
            'printf "U1=%s\\n" "$(strip_url_userinfo "https://u:p@ss@agent.internal:8443/api/v1")"\n'
            'printf "U2=%s\\n" "$(strip_url_userinfo "https://agent.internal/api/@v1")"\n'
            'AUTH_DISABLED=false SERVICE_TOKEN="" service_token_issue >/dev/null\n'
            'AUTH_DISABLED=false SERVICE_TOKEN="REPLACE_WITH_SERVICE_TOKEN" service_token_issue >/dev/null\n'
            'AUTH_DISABLED=false SERVICE_TOKEN="YOUR_SERVICE_TOKEN" service_token_issue >/dev/null\n'
            'if AUTH_DISABLED=false SERVICE_TOKEN="real-high-entropy-tok" service_token_issue >/dev/null; then exit 1; fi\n'
            'if AUTH_DISABLED=true SERVICE_TOKEN="" service_token_issue >/dev/null; then exit 1; fi\n'
            'CONSOLE_ENABLED=true CONSOLE_ALLOW_ANONYMOUS=false CONSOLE_ACCESS_PASSWORD="" console_password_issue >/dev/null\n'
            'CONSOLE_ENABLED=true CONSOLE_ALLOW_ANONYMOUS=false CONSOLE_ACCESS_PASSWORD="REPLACE_WITH_CONSOLE_PASSWORD" console_password_issue >/dev/null\n'
            'if CONSOLE_ENABLED=true CONSOLE_ALLOW_ANONYMOUS=true CONSOLE_ACCESS_PASSWORD="" console_password_issue >/dev/null; then exit 1; fi\n'
            'if CONSOLE_ENABLED=false CONSOLE_ALLOW_ANONYMOUS=false CONSOLE_ACCESS_PASSWORD="" console_password_issue >/dev/null; then exit 1; fi\n'
            'if CONSOLE_ENABLED=true CONSOLE_ALLOW_ANONYMOUS=false CONSOLE_ACCESS_PASSWORD="StrongPass#99" console_password_issue >/dev/null; then exit 1; fi\n'
            'set_env_app_version v2.1.2\n'
        )
        res = subprocess.run([bash_bin], input=check_script.encode('utf-8'), capture_output=True)
        assert res.returncode == 0, res.stderr.decode('utf-8', 'ignore')
        out = res.stdout.decode('utf-8')
        assert 'U1=https://agent.internal:8443/api/v1' in out
        assert 'U2=https://agent.internal/api/@v1' in out
        assert env_work.read_text(encoding='utf-8') == 'SERVICE_TOKEN=abc\nAPP_VERSION=v2.1.2\n'
        assert not (tmp_path / 'atomic.env.bak').exists()
        assert not list(tmp_path.glob('.env.tmp.*'))

        # (c) pack_offline.sh rejects invalid VERSION / APP_IMAGE / CRLF / single-quote in dotenv_quote
        bad_ver = subprocess.run(
            [bash_bin, str(pack_sh), '--version', '../evil', '--out', str(tmp_path / 'out_bad')],
            capture_output=True,
            text=True,
            encoding='utf-8',
        )
        assert bad_ver.returncode != 0
        assert not (tmp_path / 'out_bad').exists()

        bad_img = subprocess.run(
            [bash_bin, str(pack_sh), '--version', 'v2.1.2', '--app-image', 'bad/img', '--out', str(tmp_path / 'out_bad2')],
            capture_output=True,
            text=True,
            encoding='utf-8',
        )
        assert bad_img.returncode != 0
        assert not (tmp_path / 'out_bad2').exists()

        bad_nl = subprocess.run(
            [bash_bin, str(pack_sh), '--version', 'v2.1.2', '--data-dir', '/data\nEVIL=1', '--out', str(tmp_path / 'out_bad3')],
            capture_output=True,
            text=True,
            encoding='utf-8',
        )
        assert bad_nl.returncode != 0
        assert not (tmp_path / 'out_bad3').exists()

        dq_fn = re.search(r'dotenv_quote\(\)\s*\{.*?\n\}', pack_text, re.DOTALL).group(0)
        dq_test = (
            'set -euo pipefail\n'
            f'{dq_fn}\n'
            'printf "OK=%s\\n" "$(dotenv_quote \'P@ss$123\')"\n'
            'if dotenv_quote "has\'quote" >/dev/null 2>&1; then exit 1; fi\n'
        )
        dq_res = subprocess.run([bash_bin], input=dq_test.encode('utf-8'), capture_output=True)
        assert dq_res.returncode == 0, dq_res.stderr.decode('utf-8', 'ignore')
        assert "OK='P@ss$123'" in dq_res.stdout.decode('utf-8')

        # (d) End-to-end deploy.sh cmd_check (warn + strip HIAGENT_BASE_URL userinfo) and cmd_up/cmd_upgrade (fail-closed)
        work = tmp_path / 'deploy_creds_e2e'
        work.mkdir()
        (work / 'data' / 'console').mkdir(parents=True)
        (work / 'logs').mkdir(parents=True)
        shutil.copy2(deploy_sh, work / 'deploy.sh')
        shutil.copy2(REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml', work / 'docker-compose.yaml')
        shutil.copy2(REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml', work / 'config.prod.yaml')
        fake_tar = work / 'nanhang-preflight-ai-v2.1.2.tar'
        fake_tar.write_bytes(b'fake-tar')
        mock_bin = work / 'mock_bin'
        mock_bin.mkdir()
        mock_docker = mock_bin / 'docker'
        mock_docker.write_bytes(
            b'#!/usr/bin/env bash\n'
            b'if [[ "$1" == "--version" ]]; then echo "Docker 27.0"; exit 0; fi\n'
            b'if [[ "$1" == "compose" && "$2" == "version" ]]; then echo "Compose v2"; exit 0; fi\n'
            b'exit 0\n'
        )
        mock_docker.chmod(0o755)

        def _run_deploy(args: str):
            return subprocess.run(
                [
                    bash_bin,
                    '-c',
                    'MOCK_DIR=' + shlex.quote(mock_bin.as_posix()) + '; '
                    'if command -v cygpath >/dev/null 2>&1; then MOCK_DIR="$(cygpath -u "$MOCK_DIR")"; fi; '
                    'export PATH="${MOCK_DIR}:${PATH}"; '
                    f'cd {shlex.quote(work.as_posix())}; '
                    f'bash deploy.sh --no-mkdir {args}',
                ],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
            )

        (work / '.env').write_text(
            "DATABASE_URL='mysql+pymysql://preflight:realpass@10.0.0.8:2881/preflight?charset=utf8mb4'\n"
            'HIAGENT_BASE_URL=https://secretuser:secretpass@agent.internal/api/v1\n'
            'HIAGENT_API_KEY=real-key\n'
            'SERVICE_TOKEN=REPLACE_WITH_SERVICE_TOKEN\n'
            'CONSOLE_ENABLED=true\n'
            'CONSOLE_ACCESS_PASSWORD=REPLACE_WITH_CONSOLE_PASSWORD\n'
            'DATA_DIR=./data\n'
            'LOG_DIR=./logs\n',
            encoding='utf-8',
        )
        chk = _run_deploy('check')
        assert chk.returncode == 0, chk.stderr
        assert 'secretuser' not in chk.stdout and 'secretpass' not in chk.stdout
        assert 'HIAGENT_BASE_URL = https://agent.internal/api/v1' in chk.stdout
        assert '[WARN]' in chk.stdout and 'SERVICE_TOKEN' in chk.stdout and 'CONSOLE_ACCESS_PASSWORD' in chk.stdout

        up_bad_tok = _run_deploy('up')
        assert up_bad_tok.returncode != 0
        assert 'SERVICE_TOKEN' in up_bad_tok.stderr

        upg_bad_tok = _run_deploy(f'upgrade {shlex.quote(fake_tar.as_posix())} v2.1.2')
        assert upg_bad_tok.returncode != 0
        assert 'SERVICE_TOKEN' in upg_bad_tok.stderr

        # Fix SERVICE_TOKEN, leave placeholder CONSOLE_ACCESS_PASSWORD -> still fails closed on up & upgrade
        (work / '.env').write_text(
            "DATABASE_URL='mysql+pymysql://preflight:realpass@10.0.0.8:2881/preflight?charset=utf8mb4'\n"
            'HIAGENT_BASE_URL=https://agent.internal/api/v1\n'
            'HIAGENT_API_KEY=real-key\n'
            'SERVICE_TOKEN=HighEntropyRealToken123456\n'
            'CONSOLE_ENABLED=true\n'
            'CONSOLE_ACCESS_PASSWORD=REPLACE_WITH_CONSOLE_PASSWORD\n'
            'DATA_DIR=./data\n'
            'LOG_DIR=./logs\n',
            encoding='utf-8',
        )
        up_bad_pw = _run_deploy('up')
        assert up_bad_pw.returncode != 0
        assert 'CONSOLE_ACCESS_PASSWORD' in up_bad_pw.stderr

        upg_bad_pw = _run_deploy(f'upgrade {shlex.quote(fake_tar.as_posix())} v2.1.2')
        assert upg_bad_pw.returncode != 0
        assert 'CONSOLE_ACCESS_PASSWORD' in upg_bad_pw.stderr
