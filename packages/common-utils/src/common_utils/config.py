"""Environment-based configuration with a hard line between local and shared environments."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_MARKER = "local-only"


class Settings(BaseSettings):
    # Only local runs read .env. Shared environments inject variables from their secret manager.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: Literal["local", "test", "staging", "production"] = "local"
    database_url: SecretStr = Field(description="SQLAlchemy URL, postgresql+psycopg://...")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    otlp_endpoint: str | None = Field(default=None, description="OTLP/HTTP traces URL. Unset: no export")

    @property
    def is_shared(self) -> bool:
        return self.app_env in ("staging", "production")

    @model_validator(mode="after")
    def _refuse_local_secrets(self) -> Self:
        if self.is_shared:
            weak = [
                name
                for name in type(self).model_fields
                if isinstance(value := getattr(self, name), SecretStr)
                and LOCAL_MARKER in value.get_secret_value()
            ]
            if weak:
                raise ValueError(f"local-only secrets are not allowed in {self.app_env}: {', '.join(weak)}")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
