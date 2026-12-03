from dataclasses import dataclass
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


_CAPABILITY_PREFIX = {
    'sop_review': 'sop_review',
    'sop_adjudicate': 'sop_adjudicate',
    'minutes_compose': 'minutes',
    'minutes': 'minutes',
    'qa': 'qa',
    'qa_answer': 'qa',
    'risk': 'risk',
    'risk_interpret': 'risk',
}


@dataclass(frozen=True)
class CapabilityRoute:
    """Resolved model and workflow routing parameters for a single capability."""

    capability: str | None
    backend: Literal['openai', 'dify_workflow']
    model_name: str
    thinking: Literal['enabled', 'disabled'] | None
    workflow_id: str
    api_key: str
    profile_id: str
    transport_mode: Literal['blocking', 'streaming']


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
    main_review_min_segments: int = Field(50, ge=1)
    main_review_max_wait_seconds: float = Field(300, gt=0)
    supplement_review_min_segments: int = Field(5, ge=1)
    supplement_review_max_wait_seconds: float = Field(30, gt=0)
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

    model_backend: Literal['openai', 'dify_workflow'] = 'openai'
    dify_base_url: str = ''
    dify_api_key: SecretStr = SecretStr('')
    dify_workflow_id: str = ''
    dify_profile_id: str = ''
    dify_ca_file: str = ''
    dify_user: str = 'preflight-ai-test'
    dify_transport_mode: Literal['blocking', 'streaming'] = 'blocking'

    # Per-capability routing overrides (fall back to default dify_* / model_name when unset).
    sop_review_workflow_id: str = ''
    sop_review_api_key: SecretStr = SecretStr('')
    sop_review_profile_id: str = ''
    sop_review_model_name: str = ''
    sop_review_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    sop_adjudicate_workflow_id: str = ''
    sop_adjudicate_api_key: SecretStr = SecretStr('')
    sop_adjudicate_profile_id: str = ''
    sop_adjudicate_model_name: str = ''
    sop_adjudicate_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    minutes_workflow_id: str = ''
    minutes_api_key: SecretStr = SecretStr('')
    minutes_profile_id: str = ''
    minutes_model_name: str = ''
    minutes_thinking: Literal['enabled', 'disabled'] | None = 'disabled'

    qa_workflow_id: str = ''
    qa_api_key: SecretStr = SecretStr('')
    qa_profile_id: str = ''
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
    qa_file_max_bytes: int = Field(20_000_000, ge=1, le=100_000_000)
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

    def capability_route(self, capability: str | None = None) -> CapabilityRoute:
        """Resolve backend, workflow, and thinking settings for a capability."""
        prefix = _CAPABILITY_PREFIX.get(capability or '')
        workflow_id = (getattr(self, f'{prefix}_workflow_id', '') if prefix else '') or self.dify_workflow_id
        secret = getattr(self, f'{prefix}_api_key', None) if prefix else None
        api_key = (secret.get_secret_value() if secret else '') or self.dify_api_key.get_secret_value()
        profile_id = (getattr(self, f'{prefix}_profile_id', '') if prefix else '') or self.dify_profile_id
        model_name = (getattr(self, f'{prefix}_model_name', '') if prefix else '') or self.model_name
        cap_thinking = getattr(self, f'{prefix}_thinking', None) if prefix else None
        thinking = cap_thinking if cap_thinking is not None else self.v07_model_thinking
        return CapabilityRoute(
            capability=capability, backend=self.model_backend, model_name=model_name, thinking=thinking,
            workflow_id=workflow_id, api_key=api_key, profile_id=profile_id, transport_mode=self.dify_transport_mode,
        )

    def configured_workflow_routes(self) -> dict[str, dict[str, str]]:
        """Return non-sensitive per-capability workflow bindings that explicitly override defaults."""
        routes = {}
        for capability, prefix in (
            ('sop_review', 'sop_review'),
            ('sop_adjudicate', 'sop_adjudicate'),
            ('minutes_compose', 'minutes'),
            ('qa', 'qa'),
            ('risk', 'risk'),
        ):
            workflow_id = getattr(self, f'{prefix}_workflow_id', '')
            profile_id = getattr(self, f'{prefix}_profile_id', '')
            if workflow_id or profile_id:
                routes[capability] = {
                    'workflow_id': workflow_id or self.dify_workflow_id,
                    'profile_id': profile_id or self.dify_profile_id,
                }
        return routes
