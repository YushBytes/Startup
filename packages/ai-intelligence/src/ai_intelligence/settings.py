from functools import lru_cache
from typing import Self

from common_utils.config import Settings
from pydantic import Field, SecretStr, model_validator


class AiSettings(Settings):
    ai_service_key: SecretStr = Field(default=SecretStr("local-only-ai-service-key"), min_length=16)
    core_api_url: str = "http://127.0.0.1:8000"
    artifacts_api_url: str | None = Field(default=None, description="Person 3's service. Unset: only project text")

    gemini_api_key: SecretStr | None = Field(default=None, description="Unset: no analysis and no embeddings")
    ai_model: str = "gemini-3.8-flash"
    embedding_model: str = "gemini-embedding-2"
    # A second provider for text, used when the first one fails. Any server with OpenAI's chat completions format.
    fallback_base_url: str | None = None
    fallback_api_key: SecretStr | None = None
    fallback_model: str | None = None

    # USD per million tokens. Prices change, so check the provider's page before relying on the cost figures.
    ai_input_price: float = Field(default=1.5, ge=0)
    ai_output_price: float = Field(default=7.5, ge=0)
    embedding_price: float = Field(default=0.2, ge=0)
    fallback_input_price: float | None = Field(default=None, ge=0)
    fallback_output_price: float | None = Field(default=None, ge=0)
    ai_daily_budget_usd: float = Field(default=10, ge=0, description="No calls once a UTC day has cost this much")
    ai_timeout_seconds: float = Field(default=60, gt=0)
    ai_requests_per_minute: int = Field(default=60, ge=1, description="Per process")

    ai_worker_threads: int = Field(default=2, ge=1, le=16)

    @model_validator(mode="after")
    def _check(self) -> Self:
        fallback = (self.fallback_base_url, self.fallback_api_key, self.fallback_model)
        prices = (self.fallback_input_price, self.fallback_output_price)
        if any(fallback) and (not all(fallback) or None in prices):
            # Without prices, the fallback would never use up the budget. A free server says 0.
            raise ValueError("set every fallback_ setting together, also the two prices")
        if self.is_shared and not self.gemini_api_key:
            raise ValueError(f"gemini_api_key is required in {self.app_env}")
        return self


@lru_cache
def get_settings() -> AiSettings:
    return AiSettings()  # type: ignore[call-arg]  # values come from the environment
