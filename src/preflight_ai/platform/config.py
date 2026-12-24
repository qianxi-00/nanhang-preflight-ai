import logging
import os
from dataclasses import dataclass
from pathlib import Path
import types
from typing import Any, Literal, Union, get_args, get_origin

import yaml
from pydantic import Field, SecretStr, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


_log = logging.getLogger('preflight.config')


_CAPABILITY_PREFIX = {
    'sop_live_review': 'sop_live_review',
    'sop_review': 'sop_review',
    'sop_final_review': 'sop_final_review',
    'minutes_route': 'minutes_route',
    'minutes_compose': 'minutes',
    'minutes': 'minutes',
    'qa': 'qa',
    'qa_answer': 'qa',
    'risk_interpretation': 'risk_interpretation',
}

_HIAGENT_CAPABILITY_PREFIX = {
    'sop_live_review': 'sop_review',
    'sop_review': 'sop_review',
    'sop_final_review': 'sop_final_review',
    'minutes_route': 'minutes_route',
    'minutes_compose': 'minutes_compose',
    'minutes': 'minutes_compose',
    'qa': 'qa',
    'qa_answer': 'qa',
    'risk_interpretation': 'risk_interpretation',
}

_NULLABLE_YAML_FIELDS = frozenset({
    'v07_model_thinking',
    'sop_live_review_thinking',
    'sop_review_thinking',
    'sop_final_review_thinking',
    'minutes_route_thinking',
    'minutes_thinking',
    'qa_thinking',
    'risk_interpretation_thinking',
    'risk_interpretation_model_backend',
    'qa_embedding_dimensions',
})

_YAML_SECTION_MAP: dict[str, dict[str, str]] = {
    'project': {
        'worker_concurrency': 'worker_concurrency',
        'sop_protocol': 'sop_protocol',
        'v07_lease_seconds': 'v07_lease_seconds',
        'v07_max_recoveries': 'v07_max_recoveries',
        'v07_request_max_bytes': 'v07_request_max_bytes',
    },
    'model': {
        'backend': 'model_backend',
        'base_url': 'model_base_url',
        'model_name': 'model_name',
        'timeout_seconds': 'model_timeout_seconds',
        'context_tokens': 'v07_model_context_tokens',
        'output_tokens': 'v07_model_output_tokens',
        'max_calls': 'v07_model_max_calls',
        'retries': 'v07_model_retries',
        'per_meeting_concurrency': 'v07_model_per_meeting',
        'global_concurrency': 'v07_model_global',
        'structure': 'v07_model_structure',
        'thinking': 'v07_model_thinking',
    },
    'sop': {
        'group_max_points': 'sop_group_max_points',
        'final_group_max_points': 'sop_final_group_max_points',
        'max_task_calls_cap': 'sop_max_task_calls_cap',
        'main_min_segments': 'main_review_min_segments',
        'main_max_wait_seconds': 'main_review_max_wait_seconds',
        'main_overlap_segments': 'main_review_overlap_segments',
        'supplement_min_segments': 'supplement_review_min_segments',
        'supplement_max_wait_seconds': 'supplement_review_max_wait_seconds',
        'supplement_overlap_segments': 'supplement_review_overlap_segments',
        'review_deadline_seconds': 'v07_review_deadline_seconds',
        'final_deadline_seconds': 'v07_final_deadline_seconds',
        'main_final_deadline_seconds': 'v08_main_final_deadline_seconds',
        'main_final_reruns': 'v08_main_final_reruns',
        'main_final_rerun_delay_seconds': 'v08_main_final_rerun_delay_seconds',
    },
    'minutes': {
        'deadline_seconds': 'v07_minutes_deadline_seconds',
        'max_calls': 'minutes_max_calls',
        'final_reruns': 'v08_final_reruns',
        'final_rerun_delay_seconds': 'v08_final_rerun_delay_seconds',
    },
    'qa': {
        'enabled': 'qa_enabled',
        'legacy_cutover': 'qa_legacy_cutover',
        'chunk_max_chars': 'qa_chunk_max_chars',
        'chunk_overlap_chars': 'qa_chunk_overlap_chars',
        'retrieval_top_k': 'qa_retrieval_top_k',
        'file_max_bytes': 'qa_file_max_bytes',
        'file_timeout_seconds': 'qa_file_timeout_seconds',
        'turn_timeout_seconds': 'qa_turn_timeout_seconds',
        'turn_concurrency': 'qa_turn_concurrency',
        'lease_seconds': 'qa_lease_seconds',
        'poll_seconds': 'qa_poll_seconds',
        'provider_timeout_seconds': 'qa_provider_timeout_seconds',
        'request_max_bytes': 'qa_request_max_bytes',
        'sync_max_bytes': 'qa_sync_max_bytes',
        'share_sop_ingress_token': 'qa_share_sop_ingress_token',
        'model_retries': 'qa_model_retries',
    },
    'risk_interpretation': {
        'enabled': 'risk_interpretation_enabled',
        'record_history': 'risk_interpretation_record_history',
        'timeout_seconds': 'risk_interpretation_timeout_seconds',
        'context_budget_bytes': 'risk_interpretation_context_budget_bytes',
        'fact_max_bytes': 'risk_interpretation_fact_max_bytes',
        'knowledge_max_bytes': 'risk_interpretation_knowledge_max_bytes',
        'output_tokens': 'risk_interpretation_output_tokens',
        'max_concurrency': 'risk_interpretation_max_concurrency',
        'queue_wait_seconds': 'risk_interpretation_queue_wait_seconds',
        'model_retries': 'risk_interpretation_model_retries',
        'validation_retries': 'risk_interpretation_validation_retries',
        'request_max_bytes': 'risk_interpretation_request_max_bytes',
        'cache_max_entries': 'risk_interpretation_cache_max_entries',
        'cache_ttl_seconds': 'risk_interpretation_cache_ttl_seconds',
        'audit_queue_max_size': 'risk_interpretation_audit_queue_max_size',
        'audit_retention_days': 'risk_interpretation_audit_retention_days',
        'audit_max_rows': 'risk_interpretation_audit_max_rows',
    },
}

_YAML_NESTED_MAP: dict[tuple[str, str], dict[str, str]] = {
    ('model', 'hiagent'): {
        'base_url': 'hiagent_base_url',
        'user_id': 'hiagent_user_id',
        'transport_mode': 'hiagent_transport_mode',
        'prefer_sync_capabilities': 'hiagent_prefer_sync_capabilities',
        'poll_interval_seconds': 'hiagent_poll_interval_seconds',
        'poll_initial_interval_seconds': 'hiagent_poll_initial_interval_seconds',
        'poll_max_interval_seconds': 'hiagent_poll_max_interval_seconds',
        'no_debug': 'hiagent_no_debug',
        'ca_file': 'hiagent_ca_file',
    },
    ('qa', 'docreader'): {
        'address': 'qa_docreader_address',
        'engine': 'qa_docreader_engine',
        'timeout_seconds': 'qa_docreader_timeout_seconds',
    },
    ('qa', 'embedding'): {
        'base_url': 'qa_embedding_base_url',
        'name': 'qa_embedding_name',
        'dimensions': 'qa_embedding_dimensions',
        'timeout_seconds': 'qa_embedding_timeout_seconds',
        'retries': 'qa_embedding_retries',
        'ca_file': 'qa_embedding_ca_file',
        'query_instruction': 'qa_embedding_query_instruction',
    },
    ('qa', 'rerank'): {
        'base_url': 'qa_rerank_base_url',
        'name': 'qa_rerank_name',
        'timeout_seconds': 'qa_rerank_timeout_seconds',
        'retries': 'qa_rerank_retries',
        'ca_file': 'qa_rerank_ca_file',
        'instruction': 'qa_rerank_instruction',
    },
}

_YAML_CAPABILITY_PREFIX: dict[str, str] = {
    'sop_live_review': 'sop_live_review',
    'sop_review': 'sop_review',
    'sop_final_review': 'sop_final_review',
    'minutes_route': 'minutes_route',
    'minutes_compose': 'minutes',
    'qa': 'qa',
    'risk_interpretation': 'risk_interpretation',
}

_YAML_CAPABILITY_FIELDS = ('thinking', 'model_name', 'model_backend')
_YAML_MODEL_BACKEND_CAPABILITIES = frozenset({'risk_interpretation'})


def _put_yaml_value(out: dict[str, Any], field_name: str, value: Any) -> None:
    if value is None and field_name not in _NULLABLE_YAML_FIELDS:
        return
    out[field_name] = value


def _flatten_yaml_config(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('config.yaml root must be a YAML mapping')

    nested_sections: dict[str, set[str]] = {}
    for section, sub in _YAML_NESTED_MAP:
        nested_sections.setdefault(section, set()).add(sub)
    allowed_roots = set(_YAML_SECTION_MAP) | set(nested_sections) | {'model'}
    allowed_cap_fields = set(_YAML_CAPABILITY_FIELDS)

    unknown_paths: list[str] = []
    out: dict[str, Any] = {}

    for section, section_val in raw.items():
        if section not in allowed_roots:
            unknown_paths.append(str(section))
            continue
        if section_val is None:
            continue
        if not isinstance(section_val, dict):
            raise ValueError(f'config.yaml section {section!r} must be a YAML mapping')

        section_map = _YAML_SECTION_MAP.get(section, {})
        sub_names = nested_sections.get(section, set())
        for key, val in section_val.items():
            if section == 'project' and key == 'auth_disabled':
                if val is None:
                    continue
                if val is False or (isinstance(val, str) and val.strip().lower() in ('false', '0', 'no', 'off')):
                    _log.warning(
                        'config.yaml key project.auth_disabled is deprecated and ignored; '
                        'use AUTH_DISABLED environment variable only if explicitly needed'
                    )
                    continue
                raise ValueError(
                    'project.auth_disabled cannot be enabled via config.yaml; '
                    'set AUTH_DISABLED via environment variable instead'
                )
            if key in section_map:
                _put_yaml_value(out, section_map[key], val)
            elif key in sub_names:
                if val is None:
                    continue
                if not isinstance(val, dict):
                    raise ValueError(f'config.yaml section {section}.{key} must be a YAML mapping')
                sub_map = _YAML_NESTED_MAP[(section, key)]
                for sub_key, sub_val in val.items():
                    if sub_key in sub_map:
                        _put_yaml_value(out, sub_map[sub_key], sub_val)
                    else:
                        unknown_paths.append(f'{section}.{key}.{sub_key}')
            elif section == 'sop' and key == 'asr_glossary':
                if val is None:
                    continue
                if not isinstance(val, dict):
                    raise ValueError("config.yaml section 'sop.asr_glossary' must be a YAML mapping")
                glossary: dict[str, str] = {}
                for g_key, g_val in val.items():
                    if not isinstance(g_key, str) or not isinstance(g_val, str):
                        raise ValueError("config.yaml section 'sop.asr_glossary' keys and values must be strings")
                    glossary[g_key] = g_val
                out['asr_glossary'] = glossary
            elif section == 'qa' and key == 'synonyms':
                if val is None:
                    continue
                if not isinstance(val, dict):
                    raise ValueError("config.yaml section 'qa.synonyms' must be a YAML mapping")
                synonyms: dict[str, list[str]] = {}
                for s_key, s_val in val.items():
                    if not isinstance(s_key, str) or not s_key.strip():
                        raise ValueError("config.yaml section 'qa.synonyms' keys must be non-empty strings")
                    if not isinstance(s_val, list) or not all(isinstance(item, str) for item in s_val):
                        raise ValueError("config.yaml section 'qa.synonyms' values must be lists of strings")
                    synonyms[s_key.strip()] = [item.strip() for item in s_val if item.strip()]
                out['qa_synonyms'] = synonyms
            elif section == 'model' and key == 'capabilities':
                if val is None:
                    continue
                if not isinstance(val, dict):
                    raise ValueError("config.yaml section 'model.capabilities' must be a YAML mapping")
                for cap_name, cap_val in val.items():
                    if cap_name not in _YAML_CAPABILITY_PREFIX:
                        unknown_paths.append(f'model.capabilities.{cap_name}')
                        continue
                    if cap_val is None:
                        continue
                    if not isinstance(cap_val, dict):
                        raise ValueError(f"config.yaml section 'model.capabilities.{cap_name}' must be a YAML mapping")
                    prefix = _YAML_CAPABILITY_PREFIX[cap_name]
                    for cap_key, cap_field_val in cap_val.items():
                        if cap_key in allowed_cap_fields and (
                            cap_key != 'model_backend' or cap_name in _YAML_MODEL_BACKEND_CAPABILITIES
                        ):
                            _put_yaml_value(out, f'{prefix}_{cap_key}', cap_field_val)
                        else:
                            unknown_paths.append(f'model.capabilities.{cap_name}.{cap_key}')
            else:
                unknown_paths.append(f'{section}.{key}')

    if unknown_paths:
        raise ValueError(f"unknown config.yaml keys: {', '.join(unknown_paths)}")

    return out


def _resolve_yaml_path(
    init_settings: PydanticBaseSettingsSource,
    dotenv_settings: PydanticBaseSettingsSource,
) -> tuple[Path | None, bool]:
    init_kwargs = getattr(init_settings, 'init_kwargs', {}) or {}
    if 'config_file' in init_kwargs:
        explicit = init_kwargs.get('config_file')
        if explicit is None or str(explicit).strip() == '':
            return None, False
        return Path(explicit), True

    env_path = os.environ.get('CONFIG_FILE', '').strip()
    if env_path:
        return Path(env_path), True

    if getattr(dotenv_settings, 'env_file', None) is None:
        return None, False

    dotenv_values = dotenv_settings()
    dotenv_path = str(dotenv_values.get('config_file') or '').strip()
    if dotenv_path:
        return Path(dotenv_path), True

    return Path('config.yaml'), False


def _load_yaml_config(path: Path | None, *, explicit: bool = False) -> dict[str, Any]:
    if path is None:
        return {}
    if not path.is_file():
        if explicit:
            raise ValueError(f'config file not found: {path}')
        return {}
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    return _flatten_yaml_config(raw)


def _is_numeric_annotation(annotation: Any) -> bool:
    if annotation in (int, float):
        return True
    origin = get_origin(annotation)
    if origin in (types.UnionType, Union):
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        return bool(args) and all(arg in (int, float) for arg in args)
    return False


class _BlankNumericFilteringSource(PydanticBaseSettingsSource):
    """Ignore blank env/dotenv strings for numeric fields so YAML and code defaults apply."""

    def __init__(self, settings_cls: type[BaseSettings], inner: PydanticBaseSettingsSource):
        super().__init__(settings_cls)
        self._inner = inner
        self._numeric_fields = frozenset(
            name for name, info in settings_cls.model_fields.items()
            if _is_numeric_annotation(info.annotation)
        )

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        raw = self._inner()
        return {
            key: val
            for key, val in raw.items()
            if not (key in self._numeric_fields and isinstance(val, str) and not val.strip())
        }


class _YamlConfigSettingsSource(PydanticBaseSettingsSource):
    def __init__(self, settings_cls: type[BaseSettings], yaml_data: dict[str, Any]):
        super().__init__(settings_cls)
        self._data = yaml_data

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        if field_name in self._data:
            return self._data[field_name], field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        return {
            name: self._data[name]
            for name in self.settings_cls.model_fields
            if name in self._data
        }


@dataclass(frozen=True)
class CapabilityRoute:
    """Resolved model and workflow routing parameters for a single capability."""

    capability: str | None
    backend: Literal['hiagent_workflow', 'openai']
    model_name: str
    thinking: Literal['enabled', 'disabled'] | None
    api_key: str
    transport_mode: Literal['async', 'sync']
    timeout_seconds: float | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore', protected_namespaces=())

    config_file: str = ''
    database_url: str = 'sqlite:///./preflight.db'
    service_token: SecretStr = SecretStr('')
    auth_disabled: bool = False
    model_base_url: str = ''
    model_name: str = ''
    model_api_key: SecretStr = SecretStr('')
    model_timeout_seconds: int = Field(180, ge=1, le=600)
    worker_concurrency: int = Field(4, ge=1, le=32)

    sop_protocol: Literal['0.7.0', '0.8.0'] = '0.8.0'
    sop_result_url: str = ''
    sop_result_token: SecretStr = SecretStr('')
    sop_result_ca_file: str = ''
    sop_group_max_points: int = Field(8, ge=1)
    sop_final_group_max_points: int = Field(8, ge=1)
    sop_max_task_calls_cap: int = Field(400, ge=1)
    asr_glossary: dict[str, str] = Field(default_factory=dict)
    main_review_min_segments: int = Field(50, ge=1)
    main_review_max_wait_seconds: float = Field(300, gt=0)
    main_review_overlap_segments: int = Field(10, ge=0)
    supplement_review_min_segments: int = Field(5, ge=1)
    supplement_review_max_wait_seconds: float = Field(30, gt=0)
    supplement_review_overlap_segments: int = Field(2, ge=0)
    v07_request_max_bytes: int = Field(1_048_576, ge=1024)
    v07_lease_seconds: float = Field(75, gt=0)
    v07_review_deadline_seconds: int = Field(180, ge=1)
    v07_final_deadline_seconds: int = Field(300, ge=1)
    v08_main_final_deadline_seconds: int = Field(120, ge=10, le=300)
    v08_main_final_reruns: int = Field(1, ge=0, le=3)
    v08_main_final_rerun_delay_seconds: float = Field(5, ge=0, le=120)
    v07_minutes_deadline_seconds: int = Field(600, ge=1)
    minutes_max_calls: int = Field(40, ge=1)
    v07_max_recoveries: int = Field(2, ge=0)
    v08_final_reruns: int = Field(1, ge=0, le=3)
    v08_final_rerun_delay_seconds: float = Field(30, ge=0)
    v07_model_context_tokens: int = Field(112_000, ge=2048, description='UTF-8 输入字节与协议开销的保守预算，不是实际 token 数。')
    v07_model_output_tokens: int = Field(16_384, ge=256)
    v07_model_max_calls: int = Field(160, ge=1)
    v07_model_retries: int = Field(4, ge=0, le=5)
    v07_model_per_meeting: int = Field(10, ge=1, le=32)
    v07_model_global: int = Field(20, ge=1, le=64)
    v07_model_structure: Literal['auto', 'json_schema', 'function_calling', 'json_mode'] = 'auto'
    v07_model_thinking: Literal['enabled', 'disabled'] | None = None

    model_backend: Literal['hiagent_workflow', 'openai'] = 'hiagent_workflow'

    # HiAgent workflow backend configuration.
    hiagent_base_url: str = ''
    hiagent_api_key: SecretStr = SecretStr('')
    hiagent_user_id: str = 'nanhang-preflight-ai'
    hiagent_transport_mode: Literal['async', 'sync'] = 'async'
    hiagent_prefer_sync_capabilities: tuple[str, ...] = (
        'risk_interpretation',
        'minutes_route',
        'qa',
    )
    hiagent_poll_interval_seconds: float = Field(0.5, gt=0, le=30)
    hiagent_poll_initial_interval_seconds: float = Field(0.4, ge=0, le=30)
    hiagent_poll_max_interval_seconds: float = Field(1.5, gt=0, le=30)
    hiagent_no_debug: bool = True
    hiagent_ca_file: str = ''
    hiagent_sop_review_api_key: SecretStr = SecretStr('')
    hiagent_sop_final_review_api_key: SecretStr = SecretStr('')
    hiagent_minutes_route_api_key: SecretStr = SecretStr('')
    hiagent_minutes_compose_api_key: SecretStr = SecretStr('')
    hiagent_qa_api_key: SecretStr = SecretStr('')
    hiagent_risk_interpretation_api_key: SecretStr = SecretStr('')

    # Per-capability routing overrides (all default to non-thinking to match the unified HiAgent workflow).
    sop_live_review_model_name: str = ''
    sop_live_review_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    sop_review_model_name: str = ''
    sop_review_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    sop_final_review_model_name: str = ''
    sop_final_review_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    minutes_route_model_name: str = ''
    minutes_route_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    minutes_model_name: str = ''
    minutes_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    qa_model_name: str = ''
    qa_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    risk_interpretation_model_backend: Literal['hiagent_workflow', 'openai'] | None = None
    risk_interpretation_model_name: str = ''
    risk_interpretation_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    risk_service_token: SecretStr = SecretStr('')
    risk_interpretation_enabled: bool = False
    risk_interpretation_record_history: bool = True
    risk_interpretation_timeout_seconds: float = Field(30, gt=0, le=300)
    risk_interpretation_context_budget_bytes: int = Field(48_000, ge=1024, le=200_000)
    risk_interpretation_fact_max_bytes: int = Field(44_000, ge=512, le=200_000)
    risk_interpretation_knowledge_max_bytes: int = Field(24_000, ge=0, le=100_000)
    risk_interpretation_output_tokens: int = Field(2048, ge=256, le=16_384)
    risk_interpretation_max_concurrency: int = Field(10, ge=1, le=512)
    risk_interpretation_queue_wait_seconds: float = Field(3, ge=0, le=60)
    risk_interpretation_model_retries: int = Field(3, ge=0, le=5)
    risk_interpretation_validation_retries: int = Field(3, ge=0, le=5)
    risk_interpretation_request_max_bytes: int = Field(262_144, ge=1024, le=4_194_304)
    risk_interpretation_cache_max_entries: int = Field(2048, ge=0, le=100_000)
    risk_interpretation_cache_ttl_seconds: float = Field(600, ge=0, le=86_400)
    risk_interpretation_audit_queue_max_size: int = Field(2000, ge=1, le=100_000)
    risk_interpretation_audit_retention_days: int = Field(30, ge=1, le=3650)
    risk_interpretation_audit_max_rows: int = Field(50_000, ge=100, le=5_000_000)

    qa_enabled: bool = False
    qa_legacy_cutover: bool = False
    qa_synonyms: dict[str, list[str]] = Field(default_factory=dict)
    qa_chunk_max_chars: int = Field(600, ge=200, le=4000)
    qa_chunk_overlap_chars: int = Field(80, ge=0, le=500)
    qa_retrieval_top_k: int = Field(10, ge=1, le=50)
    qa_database_url: str = ''
    qa_service_token: SecretStr = SecretStr('')
    qa_share_sop_ingress_token: bool = False
    qa_provider_base_url: str = ''
    qa_provider_token: SecretStr = SecretStr('')
    qa_provider_ca_file: str = ''
    qa_file_origin: str = ''
    qa_file_token: SecretStr = SecretStr('')
    qa_file_max_bytes: int = Field(100_000_000, ge=1, le=200_000_000)
    qa_file_timeout_seconds: float = Field(300, gt=0, le=1800)
    qa_provider_timeout_seconds: float = Field(15, gt=0, le=60)
    qa_poll_seconds: float = Field(0.25, gt=0, le=5)
    qa_lease_seconds: float = Field(180, gt=0)
    qa_turn_timeout_seconds: float = Field(90, gt=0)
    qa_turn_concurrency: int = Field(4, ge=1, le=8)
    qa_model_retries: int = Field(3, ge=0, le=5)
    qa_request_max_bytes: int = Field(32_768, ge=8192)
    qa_sync_max_bytes: int = Field(1_048_576, ge=8192, le=16_777_216)
    qa_docreader_address: str = ''
    qa_docreader_engine: str = ''
    qa_docreader_timeout_seconds: float = Field(45, gt=0, le=120)
    qa_embedding_base_url: str = ''
    qa_embedding_name: str = ''
    qa_embedding_api_key: SecretStr = SecretStr('')
    qa_embedding_dimensions: int | None = Field(None, ge=1, le=8192)
    qa_embedding_timeout_seconds: float = Field(15, gt=0, le=120)
    qa_embedding_retries: int = Field(3, ge=0, le=5)
    qa_embedding_ca_file: str = ''
    qa_embedding_query_instruction: str = ''
    qa_rerank_base_url: str = ''
    qa_rerank_name: str = ''
    qa_rerank_api_key: SecretStr = SecretStr('')
    qa_rerank_timeout_seconds: float = Field(10, gt=0, le=60)
    qa_rerank_retries: int = Field(3, ge=0, le=5)
    qa_rerank_ca_file: str = ''
    qa_rerank_instruction: str = ''

    @field_validator('config_file', mode='before')
    @classmethod
    def _coerce_config_file(cls, value: Any) -> str:
        if value is None:
            return ''
        return str(value)

    @field_validator('model_backend', mode='before')
    @classmethod
    def _coerce_model_backend(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 'hiagent_workflow'
        return value.strip() if isinstance(value, str) else value

    @field_validator('risk_interpretation_model_backend', mode='before')
    @classmethod
    def _coerce_optional_model_backend(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value.strip() if isinstance(value, str) else value

    @field_validator('qa_synonyms', mode='before')
    @classmethod
    def _coerce_qa_synonyms(cls, value: Any) -> dict[str, list[str]]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError('qa_synonyms must be a mapping of term to list of synonym strings')
        cleaned: dict[str, list[str]] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k.strip():
                raise ValueError('qa_synonyms keys must be non-empty strings')
            if not isinstance(v, list) or not all(isinstance(item, str) for item in v):
                raise ValueError('qa_synonyms values must be lists of strings')
            cleaned[k.strip()] = [item.strip() for item in v if item.strip()]
        return cleaned

    @field_validator('qa_embedding_dimensions', mode='before')
    @classmethod
    def _coerce_optional_embedding_dimensions(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value.strip() if isinstance(value, str) else value

    @field_validator('hiagent_prefer_sync_capabilities', mode='before')
    @classmethod
    def _coerce_prefer_sync_capabilities(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            return tuple(item.strip() for item in stripped.split(',') if item.strip())
        if isinstance(value, (list, tuple, set, frozenset)):
            items: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise ValueError('hiagent_prefer_sync_capabilities entries must be strings')
                cleaned = item.strip()
                if cleaned:
                    items.append(cleaned)
            return tuple(items)
        raise ValueError('hiagent_prefer_sync_capabilities must be a list of capability names or comma-separated string')

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        yaml_path, explicit = _resolve_yaml_path(init_settings, dotenv_settings)
        yaml_data = _load_yaml_config(yaml_path, explicit=explicit)
        return (
            init_settings,
            _BlankNumericFilteringSource(settings_cls, env_settings),
            _BlankNumericFilteringSource(settings_cls, dotenv_settings),
            _YamlConfigSettingsSource(settings_cls, yaml_data),
            file_secret_settings,
        )

    def _first_str(self, prefixes: tuple[str, ...], suffix: str, default: str) -> str:
        for prefix in prefixes:
            value = getattr(self, f'{prefix}_{suffix}', '')
            if value:
                return value
        return default

    def _first_secret(self, prefixes: tuple[str, ...], suffix: str, default: SecretStr) -> str:
        for prefix in prefixes:
            secret = getattr(self, f'{prefix}_{suffix}', None)
            if secret is not None:
                value = secret.get_secret_value()
                if value:
                    return value
        return default.get_secret_value()

    def capability_route(self, capability: str | None = None) -> CapabilityRoute:
        """Resolve backend, workflow, and thinking settings for a capability."""
        prefix = _CAPABILITY_PREFIX.get(capability or '')
        if capability == 'sop_live_review':
            prefixes: tuple[str, ...] = ('sop_live_review', 'sop_review')
            thinking_prefixes: tuple[str, ...] = ('sop_live_review', 'sop_review')
        elif capability == 'minutes_route':
            prefixes = ('minutes_route', 'minutes')
            thinking_prefixes = ('minutes_route',)
        else:
            prefixes = (prefix,) if prefix else ()
            thinking_prefixes = prefixes
        hprefix = _HIAGENT_CAPABILITY_PREFIX.get(capability or '')
        if capability == 'minutes_route':
            hiagent_prefixes: tuple[str, ...] = ('hiagent_minutes_route', 'hiagent_minutes_compose')
        else:
            hiagent_prefixes = (f'hiagent_{hprefix}',) if hprefix else ()
        cap_thinking = next(
            (val for p in thinking_prefixes if (val := getattr(self, f'{p}_thinking', None)) is not None),
            None,
        )

        model_name = self._first_str(prefixes, 'model_name', self.model_name)
        thinking = cap_thinking if cap_thinking is not None else self.v07_model_thinking
        backend = (getattr(self, f'{prefix}_model_backend', None) if prefix else None) or self.model_backend
        timeout_seconds = self.risk_interpretation_timeout_seconds if prefix == 'risk_interpretation' else None

        if backend == 'hiagent_workflow':
            api_key = self._first_secret(hiagent_prefixes, 'api_key', self.hiagent_api_key)
            return CapabilityRoute(
                capability=capability,
                backend=backend,
                model_name=model_name,
                thinking=thinking,
                api_key=api_key,
                transport_mode=self.hiagent_transport_mode,
                timeout_seconds=timeout_seconds,
            )

        return CapabilityRoute(
            capability=capability,
            backend=backend,
            model_name=model_name,
            thinking=thinking,
            api_key=self.model_api_key.get_secret_value(),
            transport_mode='sync',
            timeout_seconds=timeout_seconds,
        )
