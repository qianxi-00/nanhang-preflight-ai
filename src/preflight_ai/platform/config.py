from dataclasses import dataclass
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


_CAPABILITY_PREFIX = {
    'sop_review': 'sop_review',
    'sop_final_review': 'sop_final_review',
    'sop_adjudicate': 'sop_adjudicate',
    'minutes_compose': 'minutes',
    'minutes': 'minutes',
    'qa': 'qa',
    'qa_answer': 'qa',
    'risk': 'risk',
    'risk_interpret': 'risk',
}

_HIAGENT_CAPABILITY_PREFIX = {
    'sop_review': 'sop_review',
    'sop_final_review': 'sop_final_review',
    'sop_adjudicate': 'sop_adjudicate',
    'minutes_compose': 'minutes_compose',
    'minutes': 'minutes_compose',
    'qa': 'qa',
    'qa_answer': 'qa',
}


@dataclass(frozen=True)
class CapabilityRoute:
    """Resolved model and workflow routing parameters for a single capability."""

    capability: str | None
    backend: Literal['openai', 'dify_workflow', 'hiagent_workflow']
    model_name: str
    thinking: Literal['enabled', 'disabled'] | None
    workflow_id: str
    api_key: str
    profile_id: str
    transport_mode: Literal['blocking', 'streaming', 'async', 'sync']
    timeout_seconds: float | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore', protected_namespaces=())
    database_url: str = 'sqlite:///./preflight.db'
    service_token: SecretStr = SecretStr('')
    model_base_url: str = ''
    model_name: str = ''
    model_api_key: SecretStr = SecretStr('')
    model_timeout_seconds: int = Field(45, ge=1, le=300)
    worker_concurrency: int = Field(2, ge=1, le=32)
    precheck_seconds: int = Field(600, ge=1)
    supplement_pause_seconds: float = Field(2, gt=0)
    supplement_window_seconds: float = Field(10, gt=0)

    sop_protocol: Literal['0.7.0', '0.8.0'] = '0.7.0'
    sop_result_url: str = ''
    sop_result_token: SecretStr = SecretStr('')
    sop_result_ca_file: str = ''
    sop_group_max_points: int = Field(15, ge=1)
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
    v07_minutes_deadline_seconds: int = Field(600, ge=1)
    v07_max_recoveries: int = Field(2, ge=0)
    v08_final_reruns: int = Field(1, ge=0, le=3)
    v08_final_rerun_delay_seconds: float = Field(30, ge=0)
    v07_model_context_tokens: int = Field(500_000, ge=2048, description='UTF-8 输入字节与协议开销的保守预算，不是实际 token 数。')
    v07_model_output_tokens: int = Field(64_000, ge=256)
    v07_model_max_calls: int = Field(160, ge=1)
    v07_model_max_tokens: int | None = Field(None, ge=1024, description='历史混合预算：输入字节估算加输出 token 预留，不代表实际用量。')
    v07_model_retries: int = Field(4, ge=0, le=5)
    v07_model_per_meeting: int = Field(6, ge=1, le=32)
    v07_model_global: int = Field(12, ge=1, le=64)
    v07_model_unix_socket: str = ''
    v07_model_structure: Literal['auto', 'json_schema', 'function_calling', 'json_mode'] = 'auto'
    v07_model_thinking: Literal['enabled', 'disabled'] | None = None

    model_backend: Literal['openai', 'dify_workflow', 'hiagent_workflow'] = 'openai'
    dify_base_url: str = ''
    dify_api_key: SecretStr = SecretStr('')
    dify_workflow_id: str = ''
    dify_profile_id: str = ''
    dify_ca_file: str = ''
    dify_user: str = 'preflight-ai-test'
    dify_transport_mode: Literal['blocking', 'streaming'] = 'blocking'

    # HiAgent workflow backend configuration.
    hiagent_base_url: str = ''
    hiagent_api_key: SecretStr = SecretStr('')
    hiagent_user_id: str = 'nanhang-preflight-ai'
    hiagent_transport_mode: Literal['async', 'sync'] = 'async'
    hiagent_poll_interval_seconds: float = Field(0.5, gt=0, le=30)
    hiagent_no_debug: bool = True
    hiagent_ca_file: str = ''
    hiagent_sop_review_api_key: SecretStr = SecretStr('')
    hiagent_sop_final_review_api_key: SecretStr = SecretStr('')
    hiagent_sop_adjudicate_api_key: SecretStr = SecretStr('')
    hiagent_minutes_compose_api_key: SecretStr = SecretStr('')
    hiagent_qa_api_key: SecretStr = SecretStr('')
    hiagent_sop_review_transport_mode: Literal['async', 'sync'] | None = None
    hiagent_sop_final_review_transport_mode: Literal['async', 'sync'] | None = None
    hiagent_minutes_compose_transport_mode: Literal['async', 'sync'] | None = None
    hiagent_qa_transport_mode: Literal['async', 'sync'] | None = None
    hiagent_sop_review_timeout_seconds: float | None = Field(None, gt=0, le=600)
    hiagent_sop_final_review_timeout_seconds: float | None = Field(None, gt=0, le=600)
    hiagent_minutes_compose_timeout_seconds: float | None = Field(None, gt=0, le=600)
    hiagent_qa_timeout_seconds: float | None = Field(None, gt=0)

    # Per-capability routing overrides (fall back to default dify_* / model_name when unset).
    sop_review_workflow_id: str = ''
    sop_review_api_key: SecretStr = SecretStr('')
    sop_review_profile_id: str = ''
    sop_review_model_name: str = ''
    sop_review_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    sop_final_review_workflow_id: str = ''
    sop_final_review_api_key: SecretStr = SecretStr('')
    sop_final_review_profile_id: str = ''
    sop_final_review_model_name: str = ''
    sop_final_review_thinking: Literal['enabled', 'disabled'] | None = 'enabled'

    # Backward-compatible aliases for sop_final_review_*.
    sop_adjudicate_workflow_id: str = ''
    sop_adjudicate_api_key: SecretStr = SecretStr('')
    sop_adjudicate_profile_id: str = ''
    sop_adjudicate_model_name: str = ''
    sop_adjudicate_thinking: Literal['enabled', 'disabled'] | None = None

    minutes_workflow_id: str = ''
    minutes_api_key: SecretStr = SecretStr('')
    minutes_profile_id: str = ''
    minutes_model_name: str = ''
    minutes_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    qa_workflow_id: str = ''
    qa_api_key: SecretStr = SecretStr('')
    qa_profile_id: str = ''
    qa_model_name: str = ''
    qa_thinking: Literal['enabled', 'disabled'] | None = 'disabled'
    risk_workflow_id: str = ''
    risk_api_key: SecretStr = SecretStr('')
    risk_profile_id: str = ''

    qa_enabled: bool = False
    qa_database_url: str = ''
    qa_service_token: SecretStr = SecretStr('')
    qa_share_sop_ingress_token: bool = False
    qa_provider_base_url: str = ''
    qa_provider_token: SecretStr = SecretStr('')
    qa_provider_ca_file: str = ''
    qa_file_origin: str = ''
    qa_file_token: SecretStr = SecretStr('')
    qa_file_max_bytes: int = Field(100_000_000, ge=1, le=200_000_000)
    qa_provider_timeout_seconds: float = Field(15, gt=0, le=60)
    qa_poll_seconds: float = Field(0.25, gt=0, le=5)
    qa_lease_seconds: float = Field(180, gt=0)
    qa_turn_timeout_seconds: float = Field(90, gt=0)
    qa_turn_concurrency: int = Field(4, ge=1, le=8)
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
    qa_rerank_base_url: str = ''
    qa_rerank_name: str = ''
    qa_rerank_api_key: SecretStr = SecretStr('')
    qa_rerank_timeout_seconds: float = Field(10, gt=0, le=60)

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

    def _first_opt(self, prefixes: tuple[str, ...], suffix: str, default):
        for prefix in prefixes:
            value = getattr(self, f'{prefix}_{suffix}', None)
            if value is not None:
                return value
        return default

    def capability_route(self, capability: str | None = None) -> CapabilityRoute:
        """Resolve backend, workflow, and thinking settings for a capability."""
        if capability == 'sop_final_review':
            prefixes = ('sop_final_review', 'sop_adjudicate')
            hiagent_prefixes = ('hiagent_sop_final_review', 'hiagent_sop_adjudicate')
            if 'sop_final_review_thinking' in self.model_fields_set:
                cap_thinking = self.sop_final_review_thinking
            elif 'sop_adjudicate_thinking' in self.model_fields_set or self.sop_adjudicate_thinking is not None:
                cap_thinking = self.sop_adjudicate_thinking
            else:
                cap_thinking = self.sop_final_review_thinking
        elif capability == 'sop_adjudicate':
            prefixes = ('sop_adjudicate', 'sop_final_review')
            hiagent_prefixes = ('hiagent_sop_adjudicate', 'hiagent_sop_final_review')
            if 'sop_adjudicate_thinking' in self.model_fields_set or self.sop_adjudicate_thinking is not None:
                cap_thinking = self.sop_adjudicate_thinking
            else:
                cap_thinking = self.sop_final_review_thinking
        else:
            prefix = _CAPABILITY_PREFIX.get(capability or '')
            prefixes = (prefix,) if prefix else ()
            hprefix = _HIAGENT_CAPABILITY_PREFIX.get(capability or '')
            hiagent_prefixes = (f'hiagent_{hprefix}',) if hprefix else ()
            cap_thinking = getattr(self, f'{prefix}_thinking', None) if prefix else None

        model_name = self._first_str(prefixes, 'model_name', self.model_name)
        thinking = cap_thinking if cap_thinking is not None else self.v07_model_thinking

        if self.model_backend == 'hiagent_workflow':
            api_key = self._first_secret(hiagent_prefixes, 'api_key', self.hiagent_api_key)
            transport_mode = self._first_opt(hiagent_prefixes, 'transport_mode', self.hiagent_transport_mode)
            timeout_seconds = self._first_opt(hiagent_prefixes, 'timeout_seconds', None)
            return CapabilityRoute(
                capability=capability, backend=self.model_backend, model_name=model_name, thinking=thinking,
                workflow_id='', api_key=api_key, profile_id='', transport_mode=transport_mode,
                timeout_seconds=timeout_seconds,
            )

        workflow_id = self._first_str(prefixes, 'workflow_id', self.dify_workflow_id)
        api_key = self._first_secret(prefixes, 'api_key', self.dify_api_key)
        profile_id = self._first_str(prefixes, 'profile_id', self.dify_profile_id)
        return CapabilityRoute(
            capability=capability, backend=self.model_backend, model_name=model_name, thinking=thinking,
            workflow_id=workflow_id, api_key=api_key, profile_id=profile_id, transport_mode=self.dify_transport_mode,
        )

    def configured_workflow_routes(self) -> dict[str, dict[str, str]]:
        """Return non-sensitive per-capability workflow bindings that explicitly override defaults."""
        routes = {}
        for capability, prefixes in (
            ('sop_review', ('sop_review',)),
            ('sop_final_review', ('sop_final_review', 'sop_adjudicate')),
            ('minutes_compose', ('minutes',)),
            ('qa', ('qa',)),
            ('risk', ('risk',)),
        ):
            workflow_id = self._first_str(prefixes, 'workflow_id', '')
            profile_id = self._first_str(prefixes, 'profile_id', '')
            if workflow_id or profile_id:
                routes[capability] = {
                    'workflow_id': workflow_id or self.dify_workflow_id,
                    'profile_id': profile_id or self.dify_profile_id,
                }
        return routes
