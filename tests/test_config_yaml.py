from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from preflight_ai.platform.asr_glossary import (
    DEFAULT_ASR_GLOSSARY,
    format_asr_glossary_prompt,
    merged_asr_glossary,
)
from preflight_ai.platform.config import Settings


REPO_ROOT = Path(__file__).resolve().parents[1]

REMOVED_FIELDS = (
    'precheck_seconds',
    'supplement_pause_seconds',
    'supplement_window_seconds',
    'risk_workflow_id',
    'risk_api_key',
    'risk_profile_id',
    'sop_adjudicate_workflow_id',
    'sop_adjudicate_api_key',
    'sop_adjudicate_profile_id',
    'sop_adjudicate_model_name',
    'sop_adjudicate_thinking',
    'hiagent_sop_adjudicate_api_key',
    'v07_model_max_tokens',
    'v07_model_unix_socket',
    'hiagent_sop_review_transport_mode',
    'hiagent_sop_final_review_transport_mode',
    'hiagent_minutes_compose_transport_mode',
    'hiagent_qa_transport_mode',
    'hiagent_sop_review_timeout_seconds',
    'hiagent_sop_final_review_timeout_seconds',
    'hiagent_minutes_compose_timeout_seconds',
    'hiagent_qa_timeout_seconds',
)


@pytest.fixture(autouse=True)
def isolate_config_env(monkeypatch):
    monkeypatch.delenv('CONFIG_FILE', raising=False)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_config_example_yaml_loads_cleanly():
    example_path = REPO_ROOT / 'config.example.yaml'
    assert example_path.is_file()
    settings = Settings(_env_file=None, config_file=example_path)
    assert settings.model_backend == 'hiagent_workflow'
    assert settings.model_timeout_seconds == 180
    assert settings.v07_model_context_tokens == 112_000
    assert settings.v07_model_output_tokens == 32_768
    assert settings.sop_group_max_points == 6
    assert settings.sop_final_group_max_points == 6
    assert settings.asr_glossary == {}
    assert (settings.main_review_min_segments, settings.main_review_max_wait_seconds, settings.main_review_overlap_segments) == (50, 300, 10)
    assert (settings.supplement_review_min_segments, settings.supplement_review_max_wait_seconds, settings.supplement_review_overlap_segments) == (5, 30, 2)
    assert (settings.qa_chunk_max_chars, settings.qa_chunk_overlap_chars, settings.qa_retrieval_top_k) == (1000, 100, 10)
    assert settings.v08_main_final_deadline_seconds == 120
    assert settings.qa_file_timeout_seconds == 300
    assert settings.capability_route('sop_live_review').thinking == 'disabled'
    assert settings.capability_route('sop_review').thinking == 'disabled'
    assert settings.capability_route('sop_final_review').thinking == 'enabled'
    assert settings.capability_route('minutes_route').thinking == 'disabled'
    assert settings.capability_route('minutes_compose').thinking == 'enabled'
    assert settings.capability_route('qa').thinking == 'disabled'
    assert settings.capability_route('risk_interpretation').thinking == 'disabled'
    assert settings.hiagent_prefer_sync_capabilities == ('risk_interpretation', 'qa', 'minutes_route')
    assert settings.hiagent_poll_initial_interval_seconds == 0.15
    assert settings.hiagent_poll_max_interval_seconds == 0.5
    assert settings.risk_interpretation_enabled is False
    assert settings.risk_interpretation_timeout_seconds == 30
    assert settings.risk_interpretation_context_budget_bytes == 48_000
    assert settings.risk_interpretation_fact_max_bytes == 44_000
    assert settings.risk_interpretation_knowledge_max_bytes == 24_000
    assert settings.risk_interpretation_output_tokens == 2048
    assert settings.risk_interpretation_max_concurrency == 10
    assert settings.risk_interpretation_queue_wait_seconds == 3
    assert settings.risk_interpretation_model_retries == 3
    assert settings.risk_interpretation_validation_retries == 3
    assert settings.risk_interpretation_request_max_bytes == 262_144
    assert settings.risk_interpretation_cache_max_entries == 2048
    assert settings.risk_interpretation_cache_ttl_seconds == 600
    assert settings.risk_interpretation_audit_queue_max_size == 2000
    assert settings.risk_interpretation_audit_retention_days == 30
    assert settings.risk_interpretation_audit_max_rows == 50_000


def test_yaml_sections_map_all_structured_settings(tmp_path):
    cfg = tmp_path / 'config.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'project': {
                    'worker_concurrency': 4,
                    'sop_protocol': '0.8.0',
                    'v07_lease_seconds': 90,
                    'v07_max_recoveries': 3,
                },
                'model': {
                    'backend': 'hiagent_workflow',
                    'base_url': 'https://llm.example.test/v1',
                    'model_name': 'qwen3-prod',
                    'timeout_seconds': 75,
                    'context_tokens': 80_000,
                    'output_tokens': 12_288,
                    'max_calls': 120,
                    'retries': 3,
                    'per_meeting_concurrency': 4,
                    'global_concurrency': 8,
                    'structure': 'json_mode',
                    'thinking': 'disabled',
                    'hiagent': {
                        'base_url': 'https://hiagent.example.test',
                        'user_id': 'yaml-user',
                        'transport_mode': 'sync',
                        'poll_interval_seconds': 0.75,
                        'no_debug': False,
                        'ca_file': '',
                    },
                    'dify': {
                        'base_url': 'https://dify.example.test/v1',
                        'workflow_id': '49c78d56-1b10-4b6b-994a-bfe3629499a7',
                        'profile_id': 'yaml-profile',
                        'user': 'yaml-dify-user',
                        'transport_mode': 'streaming',
                        'ca_file': '',
                    },
                    'capabilities': {
                        'sop_live_review': {'thinking': 'disabled', 'model_name': 'live-model'},
                        'sop_review': {'thinking': 'disabled', 'model_name': 'fast-model'},
                        'sop_final_review': {'thinking': 'enabled', 'model_name': 'reason-model'},
                        'minutes_compose': {'thinking': 'enabled', 'workflow_id': 'wf-min'},
                        'qa': {'thinking': 'disabled', 'profile_id': 'prof-qa'},
                    },
                },
                'sop': {
                    'group_max_points': 12,
                    'final_group_max_points': 6,
                    'asr_glossary': {'九测': '酒测覆写', '测试同音': '标准术语'},
                    'main_min_segments': 40,
                    'main_max_wait_seconds': 240,
                    'main_overlap_segments': 8,
                    'supplement_min_segments': 4,
                    'supplement_max_wait_seconds': 20,
                    'supplement_overlap_segments': 1,
                    'review_deadline_seconds': 150,
                    'final_deadline_seconds': 260,
                    'main_final_deadline_seconds': 90,
                },
                'minutes': {
                    'deadline_seconds': 540,
                    'final_reruns': 2,
                    'final_rerun_delay_seconds': 15,
                },
                'qa': {
                    'enabled': True,
                    'chunk_max_chars': 800,
                    'chunk_overlap_chars': 80,
                    'retrieval_top_k': 15,
                    'file_max_bytes': 50_000_000,
                    'file_timeout_seconds': 240,
                    'turn_timeout_seconds': 60,
                    'turn_concurrency': 2,
                    'lease_seconds': 120,
                    'poll_seconds': 0.5,
                    'docreader': {'address': '127.0.0.1:50051', 'engine': 'local', 'timeout_seconds': 30},
                    'embedding': {'base_url': 'https://embed.test/v1', 'name': 'bge-m3', 'dimensions': 1024, 'timeout_seconds': 20},
                    'rerank': {'base_url': 'https://rerank.test/v1', 'name': 'bge-rerank', 'timeout_seconds': 12},
                },
            },
            sort_keys=False,
        ),
        encoding='utf-8',
    )

    s = Settings(_env_file=None, config_file=cfg)
    assert (s.worker_concurrency, s.sop_protocol, s.v07_lease_seconds, s.v07_max_recoveries) == (4, '0.8.0', 90, 3)
    assert (s.model_backend, s.model_base_url, s.model_name, s.model_timeout_seconds) == (
        'hiagent_workflow', 'https://llm.example.test/v1', 'qwen3-prod', 75,
    )
    assert (s.v07_model_context_tokens, s.v07_model_output_tokens, s.v07_model_max_calls, s.v07_model_retries) == (
        80_000, 12_288, 120, 3,
    )
    assert (s.v07_model_per_meeting, s.v07_model_global, s.v07_model_structure, s.v07_model_thinking) == (
        4, 8, 'json_mode', 'disabled',
    )
    assert (s.hiagent_base_url, s.hiagent_user_id, s.hiagent_transport_mode, s.hiagent_poll_interval_seconds, s.hiagent_no_debug) == (
        'https://hiagent.example.test', 'yaml-user', 'sync', 0.75, False,
    )
    assert (s.dify_base_url, s.dify_profile_id, s.dify_user, s.dify_transport_mode) == (
        'https://dify.example.test/v1', 'yaml-profile', 'yaml-dify-user', 'streaming',
    )
    assert s.capability_route('sop_live_review').model_name == 'live-model'
    assert s.capability_route('sop_live_review').thinking == 'disabled'
    assert s.capability_route('sop_review').model_name == 'fast-model'
    assert s.capability_route('sop_final_review').model_name == 'reason-model'
    assert s.minutes_thinking == 'enabled' and s.minutes_workflow_id == 'wf-min'
    assert s.qa_profile_id == 'prof-qa'
    assert (s.sop_group_max_points, s.sop_final_group_max_points, s.main_review_min_segments, s.main_review_max_wait_seconds, s.main_review_overlap_segments) == (
        12, 6, 40, 240, 8,
    )
    assert s.asr_glossary == {'九测': '酒测覆写', '测试同音': '标准术语'}
    assert (s.supplement_review_min_segments, s.supplement_review_max_wait_seconds, s.supplement_review_overlap_segments) == (
        4, 20, 1,
    )
    assert (s.v07_review_deadline_seconds, s.v07_final_deadline_seconds, s.v08_main_final_deadline_seconds) == (150, 260, 90)
    assert (s.v07_minutes_deadline_seconds, s.v08_final_reruns, s.v08_final_rerun_delay_seconds) == (540, 2, 15)
    assert (s.qa_enabled, s.qa_chunk_max_chars, s.qa_chunk_overlap_chars, s.qa_retrieval_top_k) == (True, 800, 80, 15)
    assert (s.qa_file_max_bytes, s.qa_file_timeout_seconds, s.qa_turn_timeout_seconds, s.qa_turn_concurrency, s.qa_lease_seconds, s.qa_poll_seconds) == (
        50_000_000, 240, 60, 2, 120, 0.5,
    )
    assert (s.qa_docreader_address, s.qa_docreader_engine, s.qa_docreader_timeout_seconds) == ('127.0.0.1:50051', 'local', 30)
    assert (s.qa_embedding_base_url, s.qa_embedding_name, s.qa_embedding_dimensions, s.qa_embedding_timeout_seconds) == (
        'https://embed.test/v1', 'bge-m3', 1024, 20,
    )
    assert (s.qa_rerank_base_url, s.qa_rerank_name, s.qa_rerank_timeout_seconds) == ('https://rerank.test/v1', 'bge-rerank', 12)


def test_precedence_init_gt_env_gt_dotenv_gt_yaml_gt_default(tmp_path, monkeypatch):
    yaml_path = tmp_path / 'config.yaml'
    yaml_path.write_text(
        yaml.safe_dump(
            {
                'sop': {'group_max_points': 11},
                'qa': {'chunk_max_chars': 900, 'retrieval_top_k': 12},
                'project': {'worker_concurrency': 3},
            }
        ),
        encoding='utf-8',
    )
    dotenv_path = tmp_path / '.env'
    dotenv_path.write_text(
        '\n'.join([
            f'CONFIG_FILE={yaml_path}',
            'SOP_GROUP_MAX_POINTS=18',
            'QA_CHUNK_MAX_CHARS=700',
            'QA_RETRIEVAL_TOP_K=14',
        ]),
        encoding='utf-8',
    )
    monkeypatch.setenv('SOP_GROUP_MAX_POINTS', '22')
    monkeypatch.setenv('QA_CHUNK_MAX_CHARS', '600')

    s = Settings(_env_file=dotenv_path, sop_group_max_points=30)
    # Explicit init kwarg > OS env > .env > config.yaml > field default
    assert s.sop_group_max_points == 30          # init wins over OS env (22), .env (18), yaml (11)
    assert s.qa_chunk_max_chars == 600           # OS env wins over .env (700), yaml (900)
    assert s.qa_retrieval_top_k == 14            # .env wins over yaml (12)
    assert s.worker_concurrency == 3             # yaml wins over default (2)
    assert s.qa_chunk_overlap_chars == 100       # field default


def test_cwd_config_yaml_and_env_file_none_isolation(tmp_path, monkeypatch):
    (tmp_path / 'config.yaml').write_text('qa:\n  chunk_max_chars: 777\n  retrieval_top_k: 7\n', encoding='utf-8')
    monkeypatch.chdir(tmp_path)

    # Default Settings() loads CWD config.yaml automatically
    loaded = Settings()
    assert (loaded.qa_chunk_max_chars, loaded.qa_retrieval_top_k) == (777, 7)

    # Isolated tests with _env_file=None skip CWD config.yaml unless config_file or CONFIG_FILE is set
    isolated = Settings(_env_file=None)
    assert (isolated.qa_chunk_max_chars, isolated.qa_retrieval_top_k) == (1000, 10)

    # Explicit CONFIG_FILE env var works even with _env_file=None
    monkeypatch.setenv('CONFIG_FILE', str(tmp_path / 'config.yaml'))
    via_env = Settings(_env_file=None)
    assert (via_env.qa_chunk_max_chars, via_env.qa_retrieval_top_k) == (777, 7)

    # Absent config.yaml is gracefully ignored
    empty_dir = tmp_path / 'empty'
    empty_dir.mkdir()
    monkeypatch.delenv('CONFIG_FILE')
    monkeypatch.chdir(empty_dir)
    absent = Settings()
    assert (absent.qa_chunk_max_chars, absent.qa_retrieval_top_k) == (1000, 10)


def test_removed_obsolete_fields_absent_and_rejected_in_yaml(tmp_path):
    for field in REMOVED_FIELDS:
        assert field not in Settings.model_fields

    cfg = tmp_path / 'legacy.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'project': {'precheck_seconds': 999, 'supplement_pause_seconds': 5},
                'model': {'v07_model_max_tokens': 2048, 'v07_model_unix_socket': '/tmp/legacy.sock'},
            }
        ),
        encoding='utf-8',
    )
    with pytest.raises(ValueError) as exc_info:
        Settings(_env_file=None, config_file=cfg)
    msg = str(exc_info.value)
    assert 'project.precheck_seconds' in msg
    assert 'project.supplement_pause_seconds' in msg
    assert 'model.v07_model_max_tokens' in msg
    assert 'model.v07_model_unix_socket' in msg

    settings = Settings(
        _env_file=None,
        precheck_seconds=999,
        risk_workflow_id='legacy',
        sop_adjudicate_thinking='disabled',
        v07_model_max_tokens=2048,
        v07_model_unix_socket='/tmp/legacy.sock',
    )
    for field in REMOVED_FIELDS:
        assert not hasattr(settings, field)


def test_unknown_yaml_keys_fail_fast_with_all_paths(tmp_path):
    cfg = tmp_path / 'unknown.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'bogus_root': {'x': 1},
                'project': {'unknown_proj': 1, 'worker_concurrency': 2},
                'model': {
                    'timeout_second': 30,
                    'hiagent': {'extra_hi': True},
                    'capabilities': {
                        'unknown_cap': {'thinking': 'enabled'},
                        'sop_review': {'bad_cap_key': 123},
                    },
                },
                'qa': {'docreader': {'unknown_doc': 'x'}},
            }
        ),
        encoding='utf-8',
    )
    with pytest.raises(ValueError) as exc_info:
        Settings(_env_file=None, config_file=cfg)
    msg = str(exc_info.value)
    for expected in (
        'bogus_root',
        'project.unknown_proj',
        'model.timeout_second',
        'model.hiagent.extra_hi',
        'model.capabilities.unknown_cap',
        'model.capabilities.sop_review.bad_cap_key',
        'qa.docreader.unknown_doc',
    ):
        assert expected in msg


@pytest.mark.parametrize(
    'content',
    [
        ['not', 'a', 'mapping'],
        {'project': 'not-a-mapping'},
        {'model': {'hiagent': ['not', 'a', 'mapping']}},
        {'model': {'capabilities': 'not-a-mapping'}},
        {'model': {'capabilities': {'sop_review': 42}}},
        {'qa': {'embedding': 'not-a-mapping'}},
    ],
)
def test_non_mapping_yaml_sections_rejected_while_none_allowed(tmp_path, content):
    cfg = tmp_path / 'bad-type.yaml'
    cfg.write_text(yaml.safe_dump(content), encoding='utf-8')
    with pytest.raises(ValueError):
        Settings(_env_file=None, config_file=cfg)


def test_none_yaml_sections_treated_as_empty(tmp_path):
    cfg = tmp_path / 'null-sections.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'project': None,
                'model': {'hiagent': None, 'capabilities': None},
                'qa': {'docreader': None},
            }
        ),
        encoding='utf-8',
    )
    s = Settings(_env_file=None, config_file=cfg)
    assert s.worker_concurrency == 2


def test_missing_explicit_config_file_fails_fast(tmp_path, monkeypatch):
    missing = tmp_path / 'does-not-exist.yaml'

    with pytest.raises(ValueError, match='config file not found'):
        Settings(_env_file=None, config_file=missing)

    monkeypatch.setenv('CONFIG_FILE', str(missing))
    with pytest.raises(ValueError, match='config file not found'):
        Settings(_env_file=None)
    monkeypatch.delenv('CONFIG_FILE')

    dotenv_path = tmp_path / '.env'
    dotenv_path.write_text(f'CONFIG_FILE={missing}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='config file not found'):
        Settings(_env_file=dotenv_path)


def test_new_deadline_and_file_timeout_bounds():
    from preflight_ai.platform.asr_glossary import DEFAULT_ASR_GLOSSARY

    defaults = Settings(_env_file=None)
    assert defaults.v07_model_context_tokens == 112_000
    assert defaults.v07_model_output_tokens == 32_768
    assert defaults.sop_group_max_points == 6
    assert defaults.sop_final_group_max_points == 6
    assert defaults.v07_model_per_meeting == 10
    assert defaults.v07_model_global == 20
    assert defaults.sop_live_review_thinking == 'disabled'
    assert defaults.sop_review_thinking == 'disabled'
    assert defaults.sop_final_review_thinking == 'enabled'
    assert defaults.minutes_thinking == 'enabled'
    assert defaults.v08_main_final_deadline_seconds == 120
    assert defaults.asr_glossary == {}
    assert {'帕斯', '五格', '新H O P', '淡美值仓'}.issubset(DEFAULT_ASR_GLOSSARY)
    assert Settings(_env_file=None, model_timeout_seconds=600).model_timeout_seconds == 600
    with pytest.raises(ValidationError):
        Settings(_env_file=None, model_timeout_seconds=601)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, sop_final_group_max_points=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, v08_main_final_deadline_seconds=9)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, v08_main_final_deadline_seconds=301)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, qa_file_timeout_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, qa_file_timeout_seconds=1801)


@pytest.mark.parametrize(
    'bad_glossary',
    [
        ['not', 'a', 'dict'],
        'not-a-dict',
        42,
        {123: '标准词'},
        {'错词': 123},
        {'错词': None},
        {'错词': ['列表']},
    ],
)
def test_sop_asr_glossary_yaml_validation(tmp_path, bad_glossary):
    cfg = tmp_path / 'bad-glossary.yaml'
    cfg.write_text(yaml.safe_dump({'sop': {'asr_glossary': bad_glossary}}), encoding='utf-8')
    with pytest.raises(ValueError, match='asr_glossary'):
        Settings(_env_file=None, config_file=cfg)


def test_sop_asr_glossary_yaml_null_and_helper_prompt(tmp_path):
    cfg = tmp_path / 'null-glossary.yaml'
    cfg.write_text(yaml.safe_dump({'sop': {'asr_glossary': None}}), encoding='utf-8')
    assert Settings(_env_file=None, config_file=cfg).asr_glossary == {}

    assert len(DEFAULT_ASR_GLOSSARY) == 27
    assert DEFAULT_ASR_GLOSSARY['九测'] == '酒测'
    assert DEFAULT_ASR_GLOSSARY['新HOP'] == '新SOP'
    assert DEFAULT_ASR_GLOSSARY['新H O P'] == '新SOP'
    assert DEFAULT_ASR_GLOSSARY['帕斯'].startswith('PSI')
    assert DEFAULT_ASR_GLOSSARY['五格'].startswith('五个')
    assert DEFAULT_ASR_GLOSSARY['30R'] == '32R（若上下文为32R/A320neo系列机型）'

    merged = merged_asr_glossary({'九测': '酒精测试', '航前会': '航前协作会', ' ': '忽略', '空值': ' '})
    assert merged['九测'] == '酒精测试'
    assert merged['航前会'] == '航前协作会'
    assert ' ' not in merged and '空值' not in merged
    assert DEFAULT_ASR_GLOSSARY['九测'] == '酒测'  # default dict not mutated

    prompt = format_asr_glossary_prompt({'自定义错词': '自定义标准词'})
    assert '「自定义错词」→「自定义标准词」' in prompt
    assert '「九测」→「酒测」' in prompt
    assert 'evidence.quote' in prompt
    assert 'segments[].text' in prompt


@pytest.mark.parametrize(
    'overrides',
    [
        {'qa_chunk_max_chars': 199},
        {'qa_chunk_max_chars': 4001},
        {'qa_chunk_overlap_chars': -1},
        {'qa_chunk_overlap_chars': 501},
        {'qa_retrieval_top_k': 0},
        {'qa_retrieval_top_k': 51},
    ],
)
def test_qa_chunk_and_retrieval_bounds_enforced(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_hiagent_dsl_and_unified_workflow_blueprints_valid():
    prod_dsl = REPO_ROOT / 'docs' / '生产HiAgentDSL' / '航前一页纸2-20261203-171045.yaml'
    unified_dsl = REPO_ROOT / 'docs' / 'ai-work' / 'plans' / 'workflows' / 'hiagent-unified-workflow.yaml'
    assert prod_dsl.is_file()
    assert unified_dsl.is_file()

    prod_doc = yaml.safe_load(prod_dsl.read_text(encoding='utf-8'))
    assert prod_doc['DLVersion'] == 'v2'

    doc = yaml.safe_load(unified_dsl.read_text(encoding='utf-8'))
    assert doc['DLVersion'] == 'v2'
    nodes = {node['Type']: node for node in doc['Nodes']}
    start_inputs = nodes['Start']['Configs']['Start']['InputSchema']
    assert [item['Name'] for item in start_inputs] == ['system_prompt', 'user_content', 'capability', 'thinking']
    assert all(item['Type'] == 0 for item in start_inputs)

    llm_nodes = {node['Name']: node['Configs']['LLM'] for node in doc['Nodes'] if node['Type'] == 'LLM'}
    assert llm_nodes['大模型_深度思考']['ReasoningMode'] is True
    assert llm_nodes['大模型_深度思考']['MaxTokens'] == 16384
    assert llm_nodes['大模型_深度思考']['Temperature'] == 0
    assert llm_nodes['大模型_深度思考']['OutputFormat'] == 'json'
    assert llm_nodes['大模型_非思考']['ReasoningMode'] is False
    assert llm_nodes['大模型_非思考']['MaxTokens'] == 8192
    assert llm_nodes['大模型_非思考']['Temperature'] == 0
    assert llm_nodes['大模型_非思考']['OutputFormat'] == 'json'

    end_inputs = nodes['End']['Configs']['End']['InputVariables']
    assert end_inputs == [
        {'Name': 'output', 'NodeCode': 'node_var_aggregator', 'Path': 'raw_output', 'RefType': 'node_field'},
    ]


def test_latest_unified_non_thinking_hiagent_dsl_valid():
    dsl_path = REPO_ROOT / 'docs' / '生产HiAgentDSL' / '南航航前协作.yaml'
    assert dsl_path.is_file()
    assert not (REPO_ROOT / 'docs' / '生产HiAgentDSL' / '生产导入-01-航前协作非思考工作流.yaml').exists()
    assert not (REPO_ROOT / 'docs' / '生产HiAgentDSL' / '生产导入-02-航前协作深度思考工作流.yaml').exists()
    assert not (REPO_ROOT / 'docs' / '生产HiAgentDSL' / '生产导入-航前协作统一非思考工作流.yaml').exists()

    raw_text = dsl_path.read_text(encoding='utf-8')
    assert '生产' not in raw_text
    assert '内网' not in raw_text

    doc = yaml.safe_load(raw_text)
    assert doc['DLVersion'] == 'v2'
    assert doc['DisplayName'] == '南航航前协作'
    assert 'minutes_route' in doc['Desc']
    assert 'risk_interpretation' in doc['Desc']
    assert doc['Depends']['ModelMap']['dbcpb1u47fn8ljdcthtg']['Name'] == 'DeepSeek-V4-1-Flash-1017-Non-Thinking'

    nodes = {node['Type']: node for node in doc['Nodes']}
    assert set(nodes) == {'Start', 'LLM', 'End'}

    start_inputs = nodes['Start']['Configs']['Start']['InputSchema']
    assert [item['Name'] for item in start_inputs] == ['system_prompt', 'user_content', 'capability', 'thinking']
    assert all(item['Type'] == 0 for item in start_inputs)
    cap_input = next(item for item in start_inputs if item['Name'] == 'capability')
    assert 'minutes_route' in cap_input['Desc']
    assert 'risk_interpretation' in cap_input['Desc']

    llm_node = nodes['LLM']
    llm_cfg = llm_node['Configs']['LLM']
    assert llm_cfg['ModelID'] == 'dbcpb1u47fn8ljdcthtg'
    assert llm_cfg['ModelName'] == 'DeepSeek-V4-1-Flash-1017-Non-Thinking'
    assert llm_cfg['OutputFormat'] == 'json'
    assert llm_cfg['OutputSchema'] == [{'Name': 'raw_output', 'Type': 0}]
    assert llm_cfg['ReasoningMode'] is None
    assert llm_cfg['MaxTokens'] == 32768
    assert llm_cfg['Temperature'] == 0
    assert llm_cfg['TopP'] == 0.8
    assert llm_cfg['TimeoutSeconds'] == 180
    assert llm_cfg['SystemPrompt'] == '{{system_prompt}}'
    assert llm_cfg['Prompt'] == '{{user_content}}'
    assert [var['Name'] for var in llm_cfg['InputVariables']] == ['system_prompt', 'user_content']
    assert all(
        var['NodeCode'] == nodes['Start']['Code'] and var['RefType'] == 'node_field'
        for var in llm_cfg['InputVariables']
    )

    end_inputs = nodes['End']['Configs']['End']['InputVariables']
    assert end_inputs == [
        {'Name': 'output', 'NodeCode': llm_node['Code'], 'Path': 'raw_output', 'RefType': 'node_field'},
    ]


def test_risk_interpretation_yaml_config_and_hiagent_routing(tmp_path):
    from preflight_ai.platform.hiagent_model import binding as hiagent_binding

    defaults = Settings(_env_file=None)
    assert defaults.risk_interpretation_enabled is False
    assert defaults.risk_interpretation_thinking == 'disabled'
    assert defaults.risk_interpretation_timeout_seconds == 30
    assert defaults.risk_interpretation_context_budget_bytes == 48_000
    assert defaults.risk_interpretation_fact_max_bytes == 44_000
    assert defaults.risk_interpretation_knowledge_max_bytes == 24_000
    assert defaults.risk_interpretation_output_tokens == 2048
    assert defaults.risk_interpretation_max_concurrency == 10
    assert defaults.risk_interpretation_queue_wait_seconds == 3
    assert defaults.risk_interpretation_model_retries == 3
    assert defaults.risk_interpretation_validation_retries == 3
    assert defaults.risk_interpretation_request_max_bytes == 262_144

    cfg = tmp_path / 'risk.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'model': {
                    'backend': 'hiagent_workflow',
                    'hiagent': {'base_url': 'https://hiagent.example.test'},
                    'capabilities': {
                        'risk_interpretation': {
                            'thinking': None,
                            'model_name': 'risk-fast-model',
                            'workflow_id': 'wf-risk',
                            'profile_id': 'prof-risk',
                        }
                    },
                },
                'risk_interpretation': {
                    'enabled': True,
                    'timeout_seconds': 25,
                    'context_budget_bytes': 40_000,
                    'fact_max_bytes': 36_000,
                    'knowledge_max_bytes': 16_000,
                    'output_tokens': 1024,
                    'max_concurrency': 6,
                    'queue_wait_seconds': 2,
                    'validation_retries': 2,
                    'request_max_bytes': 131_072,
                },
            }
        ),
        encoding='utf-8',
    )

    s = Settings(
        _env_file=None,
        config_file=cfg,
        hiagent_api_key='default-hi-key',
        hiagent_risk_interpretation_api_key='risk-hi-key',
    )
    assert s.risk_interpretation_enabled is True
    assert s.risk_interpretation_record_history is True
    assert s.risk_interpretation_thinking is None
    assert s.risk_interpretation_timeout_seconds == 25
    assert s.risk_interpretation_context_budget_bytes == 40_000
    assert s.risk_interpretation_fact_max_bytes == 36_000
    assert s.risk_interpretation_knowledge_max_bytes == 16_000
    assert s.risk_interpretation_output_tokens == 1024
    assert s.risk_interpretation_max_concurrency == 6
    assert s.risk_interpretation_queue_wait_seconds == 2
    assert s.risk_interpretation_validation_retries == 2
    assert s.risk_interpretation_request_max_bytes == 131_072

    route = s.capability_route('risk_interpretation')
    assert route.backend == 'hiagent_workflow'
    assert route.model_name == 'risk-fast-model'
    assert route.api_key == 'risk-hi-key'
    assert route.timeout_seconds == 25

    bound = hiagent_binding(s)
    assert bound['routes']['risk_interpretation'] == {'configured': True}

    # Backend override and default hiagent key fallback
    s_fallback = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_api_key='shared-hi-key',
        risk_interpretation_model_backend='openai',
    )
    assert s_fallback.capability_route('risk_interpretation').backend == 'openai'
    s_hi_fallback = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        hiagent_api_key='shared-hi-key',
    )
    assert s_hi_fallback.capability_route('risk_interpretation').api_key == 'shared-hi-key'

    cfg_off = tmp_path / 'risk-no-history.yaml'
    cfg_off.write_text(
        yaml.safe_dump({'risk_interpretation': {'enabled': True, 'record_history': False}}),
        encoding='utf-8',
    )
    s_off = Settings(_env_file=None, config_file=cfg_off)
    assert s_off.risk_interpretation_record_history is False


def test_model_backend_empty_fallback_and_yaml_capability_override(tmp_path, monkeypatch):
    monkeypatch.setenv('MODEL_BACKEND', '   ')
    monkeypatch.setenv('RISK_INTERPRETATION_MODEL_BACKEND', '')
    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '')
    s_env = Settings(_env_file=None)
    assert s_env.model_backend == 'openai'
    assert s_env.risk_interpretation_model_backend is None
    assert s_env.qa_embedding_dimensions is None

    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '   ')
    assert Settings(_env_file=None).qa_embedding_dimensions is None
    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', ' 1024 ')
    assert Settings(_env_file=None).qa_embedding_dimensions == 1024
    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '0')
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.delenv('QA_EMBEDDING_DIMENSIONS')

    monkeypatch.delenv('MODEL_BACKEND')
    monkeypatch.delenv('RISK_INTERPRETATION_MODEL_BACKEND')
    cfg = tmp_path / 'backend.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'model': {
                    'backend': 'hiagent_workflow',
                    'capabilities': {
                        'risk_interpretation': {
                            'model_backend': 'openai',
                            'thinking': 'disabled',
                        }
                    },
                }
            }
        ),
        encoding='utf-8',
    )
    s_yaml = Settings(_env_file=None, config_file=cfg)
    assert s_yaml.model_backend == 'hiagent_workflow'
    assert s_yaml.risk_interpretation_model_backend == 'openai'
    assert s_yaml.capability_route('risk_interpretation').backend == 'openai'

    bad_cfg = tmp_path / 'bad-backend.yaml'
    bad_cfg.write_text(
        yaml.safe_dump({'model': {'capabilities': {'sop_review': {'model_backend': 'openai'}}}}),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match=r'model\.capabilities\.sop_review\.model_backend'):
        Settings(_env_file=None, config_file=bad_cfg)


def test_sop_live_review_thinking_fallback_and_minutes_route_inheritance(tmp_path):
    # config.py:517 fix: sop_live_review_thinking=None falls back to sop_review_thinking before v07_model_thinking.
    s_live = Settings(
        _env_file=None,
        v07_model_thinking='enabled',
        sop_review_thinking='disabled',
        sop_live_review_thinking=None,
    )
    assert s_live.capability_route('sop_live_review').thinking == 'disabled'

    s_live_global = Settings(
        _env_file=None,
        v07_model_thinking='enabled',
        sop_review_thinking=None,
        sop_live_review_thinking=None,
    )
    assert s_live_global.capability_route('sop_live_review').thinking == 'enabled'

    # minutes_route defaults to thinking=disabled and inherits minutes_* / hiagent_minutes_compose_api_key.
    s_old = Settings(
        _env_file=None,
        model_backend='hiagent_workflow',
        model_name='default-model',
        hiagent_api_key='hi-default',
        hiagent_minutes_compose_api_key='hi-minutes-compose',
        minutes_model_name='minutes-model',
    )
    r_inherit = s_old.capability_route('minutes_route')
    assert r_inherit.thinking == 'disabled'
    assert r_inherit.model_name == 'minutes-model'
    assert r_inherit.api_key == 'hi-minutes-compose'

    # Explicit minutes_route overrides take precedence and load cleanly from YAML.
    cfg = tmp_path / 'minutes-route.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'model': {
                    'backend': 'hiagent_workflow',
                    'hiagent': {
                        'prefer_sync_capabilities': ['risk_interpretation', 'qa', 'minutes_route'],
                        'poll_initial_interval_seconds': 0.2,
                        'poll_max_interval_seconds': 0.5,
                    },
                    'capabilities': {
                        'minutes_route': {
                            'thinking': 'disabled',
                            'model_name': 'route-fast',
                            'workflow_id': 'wf-route',
                            'profile_id': 'prof-route',
                        }
                    },
                },
                'risk_interpretation': {
                    'max_concurrency': 200,
                    'cache_max_entries': 4096,
                    'cache_ttl_seconds': 300,
                    'audit_queue_max_size': 5000,
                    'audit_retention_days': 14,
                    'audit_max_rows': 100000,
                },
            }
        ),
        encoding='utf-8',
    )
    s_new = Settings(
        _env_file=None,
        config_file=cfg,
        hiagent_api_key='hi-default',
        hiagent_minutes_route_api_key='hi-minutes-route',
    )
    r_explicit = s_new.capability_route('minutes_route')
    assert (r_explicit.thinking, r_explicit.model_name, r_explicit.api_key) == (
        'disabled',
        'route-fast',
        'hi-minutes-route',
    )
    assert s_new.hiagent_prefer_sync_capabilities == ('risk_interpretation', 'qa', 'minutes_route')
    assert (s_new.hiagent_poll_initial_interval_seconds, s_new.hiagent_poll_max_interval_seconds) == (0.2, 0.5)
    assert (
        s_new.risk_interpretation_max_concurrency,
        s_new.risk_interpretation_cache_max_entries,
        s_new.risk_interpretation_cache_ttl_seconds,
        s_new.risk_interpretation_audit_queue_max_size,
        s_new.risk_interpretation_audit_retention_days,
        s_new.risk_interpretation_audit_max_rows,
    ) == (200, 4096, 300, 5000, 14, 100000)

    # Comma-separated env string & empty string disablement
    s_csv = Settings(_env_file=None, hiagent_prefer_sync_capabilities='risk_interpretation, qa')
    assert s_csv.hiagent_prefer_sync_capabilities == ('risk_interpretation', 'qa')
    s_empty = Settings(_env_file=None, hiagent_prefer_sync_capabilities='')
    assert s_empty.hiagent_prefer_sync_capabilities == ()


def test_deploy_compose_ingress_and_dockerfile_hardening():
    v07 = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.v07.yaml').read_text(encoding='utf-8'))
    primary = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.primary.yaml').read_text(encoding='utf-8'))
    qa = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.qa.yaml').read_text(encoding='utf-8'))
    ingress_text = (REPO_ROOT / 'deploy' / 'compose.ingress.yaml').read_text(encoding='utf-8')
    nginx_conf = (REPO_ROOT / 'deploy' / 'ingress.nginx.conf').read_text(encoding='utf-8')
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text(encoding='utf-8')

    assert v07['services']['worker']['stop_grace_period'] == '30s'
    assert primary['services']['worker']['stop_grace_period'] == '30s'
    assert primary['services']['sender']['stop_grace_period'] == '30s'
    assert qa['services']['qa-worker']['stop_grace_period'] == '30s'
    assert primary['services']['sender']['depends_on']['migrate']['condition'] == 'service_completed_successfully'
    assert any('api.env' in str(item.get('path', '')) for item in primary['services']['sender']['env_file'])

    assert '--no-access-log' in ingress_text
    assert '--access-log' not in ingress_text

    assert 'worker_processes auto;' in nginx_conf
    assert 'worker_connections 4096;' in nginx_conf
    assert 'client_header_timeout 10s;' in nginx_conf
    assert 'client_body_timeout 15s;' in nginx_conf
    assert 'send_timeout 30s;' in nginx_conf
    assert 'limit_conn ' in nginx_conf
    # Keeps HTTP intranet compatibility on port 8443 while documenting optional HTTPS-only override
    assert 'listen 127.0.0.1:8081 proxy_protocol;' in nginx_conf
    assert 'OPTIONAL PRODUCTION HTTPS-ONLY OVERRIDE' in nginx_conf
    assert 'tools/prune_test_history.py' in dockerfile


def test_blank_numeric_env_and_dotenv_fallback_to_yaml_and_defaults(tmp_path, monkeypatch):
    yaml_path = tmp_path / 'config.yaml'
    yaml_path.write_text(
        yaml.safe_dump({
            'model': {'context_tokens': 70_000, 'output_tokens': 16_384, 'retries': 2},
            'qa': {
                'model_retries': 4,
                'embedding': {'dimensions': 512, 'timeout_seconds': 22.5, 'retries': 1},
                'rerank': {'timeout_seconds': 12.5, 'retries': 2},
            },
            'risk_interpretation': {'model_retries': 1, 'validation_retries': 2},
        }),
        encoding='utf-8',
    )
    dotenv_path = tmp_path / '.env'
    dotenv_path.write_text(
        '\n'.join([
            f'CONFIG_FILE={yaml_path}',
            'QA_EMBEDDING_DIMENSIONS=',
            'QA_EMBEDDING_TIMEOUT_SECONDS=   ',
            'QA_EMBEDDING_RETRIES=',
            'QA_RERANK_TIMEOUT_SECONDS=',
            'QA_RERANK_RETRIES=4',
            'V07_MODEL_CONTEXT_TOKENS=',
            'V07_MODEL_OUTPUT_TOKENS=',
            'V07_MODEL_RETRIES=',
            'QA_MODEL_RETRIES=',
            'RISK_INTERPRETATION_MODEL_RETRIES=',
            'RISK_INTERPRETATION_VALIDATION_RETRIES=',
        ]),
        encoding='utf-8',
    )
    # Blank OS env vars must NOT crash pydantic int/float parsing and must fall through to .env -> YAML -> defaults.
    for env_key in (
        'QA_EMBEDDING_DIMENSIONS',
        'QA_EMBEDDING_TIMEOUT_SECONDS',
        'QA_EMBEDDING_RETRIES',
        'QA_RERANK_TIMEOUT_SECONDS',
        'QA_RERANK_RETRIES',
        'V07_MODEL_CONTEXT_TOKENS',
        'V07_MODEL_OUTPUT_TOKENS',
        'V07_MODEL_RETRIES',
        'QA_MODEL_RETRIES',
        'RISK_INTERPRETATION_MODEL_RETRIES',
        'RISK_INTERPRETATION_VALIDATION_RETRIES',
    ):
        monkeypatch.setenv(env_key, '')

    s = Settings(_env_file=dotenv_path)
    assert s.qa_embedding_dimensions == 512      # YAML (env & .env both blank)
    assert s.qa_embedding_timeout_seconds == 22.5
    assert s.qa_embedding_retries == 1
    assert s.qa_rerank_timeout_seconds == 12.5
    assert s.qa_rerank_retries == 4              # .env wins over YAML when OS env is blank
    assert s.v07_model_context_tokens == 70_000
    assert s.v07_model_output_tokens == 16_384
    assert s.v07_model_retries == 2
    assert s.qa_model_retries == 4
    assert s.risk_interpretation_model_retries == 1
    assert s.risk_interpretation_validation_retries == 2

    # Non-empty OS env still beats .env and YAML; non-numeric env still raises ValidationError.
    monkeypatch.setenv('QA_EMBEDDING_DIMENSIONS', '1024')
    monkeypatch.setenv('QA_RERANK_RETRIES', '5')
    s_override = Settings(_env_file=dotenv_path)
    assert s_override.qa_embedding_dimensions == 1024
    assert s_override.qa_rerank_retries == 5

    monkeypatch.setenv('QA_MODEL_RETRIES', 'not-a-number')
    with pytest.raises(ValidationError):
        Settings(_env_file=dotenv_path)
