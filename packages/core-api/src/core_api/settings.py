from functools import lru_cache

from platform_ops.settings import PlatformSettings
from pydantic import Field, SecretStr


class CoreSettings(PlatformSettings):
    ai_service_key: SecretStr = Field(default=SecretStr("local-only-ai-service-key"), min_length=16)
    artifacts_service_key: SecretStr = Field(default=SecretStr("local-only-artifacts-service-key"), min_length=16)


@lru_cache
def get_settings() -> CoreSettings:
    return CoreSettings()  # type: ignore[call-arg]  # values come from the environment
