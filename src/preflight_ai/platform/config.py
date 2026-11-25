from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    main_review_min_segments: int = Field(20, ge=1)
    main_review_max_wait_seconds: float = Field(180, gt=0)
    supplement_review_min_segments: int = Field(5, ge=1)
    supplement_review_max_wait_seconds: float = Field(30, gt=0)
    v07_request_max_bytes: int = Field(1_048_576, ge=1024)
    v07_lease_seconds: float = Field(75, gt=0)
    v07_review_deadline_seconds: int = Field(180, ge=1)
    v07_final_deadline_seconds: int = Field(300, ge=1)
    v07_minutes_deadline_seconds: int = Field(600, ge=1)
    v07_max_recoveries: int = Field(2, ge=0)
    v07_model_context_tokens: int = Field(500_000, ge=2048)
    v07_model_output_tokens: int = Field(64_000, ge=256)
    v07_model_max_calls: int = Field(160, ge=1)
    v07_model_max_tokens: int | None = Field(None, ge=1024)
    v07_model_retries: int = Field(2, ge=0, le=5)
    v07_model_per_meeting: int = Field(3, ge=1, le=32)
    v07_model_global: int = Field(6, ge=1, le=64)
    v07_model_unix_socket: str = ''
    v07_model_structure: Literal['auto', 'json_schema', 'function_calling', 'json_mode'] = 'auto'
    v07_model_thinking: Literal['enabled', 'disabled'] | None = None
