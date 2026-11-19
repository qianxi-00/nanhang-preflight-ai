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
