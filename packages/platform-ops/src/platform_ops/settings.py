from functools import lru_cache
from typing import Self

from common_utils.config import Settings
from pydantic import Field, SecretStr, model_validator

from platform_ops.search import DEFAULT_RANKING, RANKINGS

NO_CORE = "platform_ops.ports:NoCore"


class PlatformSettings(Settings):
    core_adapter: str = Field(default=NO_CORE, description="package.module:factory for Person 1's adapter")
    public_base_url: str = "http://localhost:3000"
    search_ranking: str = DEFAULT_RANKING
    analytics_pseudonym_key: SecretStr = Field(
        default=SecretStr("local-only-pseudonym-key"),
        min_length=16,
        description="Changing it breaks the link between past and future activity",
    )
    worker_threads: int = Field(default=4, ge=1, le=64)
    worker_metrics_port: int = 9100

    smtp_host: str | None = Field(default=None, description="Unset: emails stay queued and no sender runs")
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True
    email_from: str = "Startup <no-reply@localhost>"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.search_ranking not in RANKINGS:
            raise ValueError(f"search_ranking must be one of: {', '.join(RANKINGS)}")
        if self.is_shared:
            if self.core_adapter == NO_CORE:
                raise ValueError(f"core_adapter is required in {self.app_env}")
            if self.smtp_host and not self.smtp_starttls:
                raise ValueError(f"smtp_starttls cannot be off in {self.app_env}")
            if not self.public_base_url.startswith("https://"):
                raise ValueError(f"public_base_url must use https in {self.app_env}")
        return self


@lru_cache
def get_settings() -> PlatformSettings:
    return PlatformSettings()  # type: ignore[call-arg]  # values come from the environment
