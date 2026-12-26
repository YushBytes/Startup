import base64
import re
from functools import lru_cache
from typing import Literal, Self

from cryptography.fernet import Fernet
from platform_ops.settings import PlatformSettings
from pydantic import Field, SecretStr, model_validator

ProjectType = Literal[
    "saas", "ai_agent", "api", "library", "mobile_app", "desktop_app", "web_app", "extension", "template",
    "developer_tool",
]  # fmt: skip

# Not a secret: a fixed key for development, refused in shared environments.
_LOCAL_MFA_KEY = SecretStr(base64.urlsafe_b64encode(b"local-only-mfa-key-do-not-deploy").decode())


class CoreSettings(PlatformSettings):
    ai_service_key: SecretStr = Field(default=SecretStr("local-only-ai-service-key"), min_length=16)
    artifacts_service_key: SecretStr = Field(default=SecretStr("local-only-artifacts-service-key"), min_length=16)

    cors_origins: list[str] = Field(
        default=[], description="JSON list of websites that may call the API. Empty: only public_base_url"
    )

    # Modules that must report user.data_erased before the account itself is erased. Add a module when it stores
    # personal data.
    erasure_modules: frozenset[str] = frozenset({"platform_ops"})

    # What must be true of a file before a project can go live. A file that is attached always needs a passed scan.
    unscanned_project_types: frozenset[ProjectType] = Field(
        default=frozenset({"saas", "api", "web_app"}), description="Types that may be published without a file"
    )
    built_project_types: frozenset[ProjectType] = Field(
        default=frozenset(), description="Types whose file must also pass Person 3's test build"
    )

    # Three letters each. All have two decimals; others need a review of how prices are shown.
    offer_currencies: frozenset[Literal["USD", "EUR", "GBP", "INR"]] = frozenset({"USD", "EUR", "INR"})
    hosted_offers: bool = Field(default=False, description="Allow hosted offers to be published. Not integrated yet")

    # "local" is a test double that moves no money. A real provider needs an adapter, see docs/p1/orders.md.
    payment_provider: Literal["none", "local"] = "none"
    commission_bps: int | None = Field(
        default=None, ge=0, le=5000, description="Our share in hundredths of a percent. Unset: nothing can be sold"
    )
    checkout_minutes: int = Field(default=60, ge=10, le=1440, description="How long a buyer can pay an order")

    github_client_id: str | None = None
    github_client_secret: SecretStr | None = None
    token_encryption_key: SecretStr | None = Field(default=None, description="Fernet key for stored GitHub tokens")

    mfa_encryption_keys: list[SecretStr] = Field(
        default=[_LOCAL_MFA_KEY],
        min_length=1,
        description="JSON list of Fernet keys for authenticator secrets. The first encrypts, all decrypt",
    )
    breached_password_check: bool = Field(default=True, description="Ask Have I Been Pwned about new passwords")
    # Uvicorn reads this variable itself. It is here to refuse a value that lets callers invent their address.
    forwarded_allow_ips: str = "127.0.0.1"

    @property
    def allowed_origins(self) -> list[str]:
        """An origin has no path, so public_base_url is cut down to scheme and host."""
        return self.cors_origins or ["/".join(self.public_base_url.split("/")[:3])]

    @property
    def github_enabled(self) -> bool:
        return self.github_client_id is not None

    @model_validator(mode="after")
    def _check_core(self) -> Self:
        github = [self.github_client_id, self.github_client_secret, self.token_encryption_key]
        if any(github) and not all(github):
            raise ValueError("set github_client_id, github_client_secret and token_encryption_key together")
        if self.token_encryption_key:
            try:
                Fernet(self.token_encryption_key.get_secret_value())
            except ValueError:
                raise ValueError("token_encryption_key is not a Fernet key") from None
        try:
            for key in self.mfa_encryption_keys:
                Fernet(key.get_secret_value())
        except ValueError:
            raise ValueError("mfa_encryption_keys must contain Fernet keys") from None
        for origin in self.cors_origins:
            if not re.fullmatch(r"https?://[^/*\s]+", origin):
                raise ValueError("cors_origins must be exact origins, like https://startup.example")
        if self.is_shared:
            if self.payment_provider == "local":
                raise ValueError(f"payment_provider local is a test double and cannot run in {self.app_env}")
            if any(not origin.startswith("https://") for origin in self.cors_origins):
                raise ValueError(f"cors_origins must use https in {self.app_env}")
            keys = {self.ai_service_key.get_secret_value(), self.artifacts_service_key.get_secret_value()}
            if len(keys) < 2 or min(map(len, keys)) < 32:
                raise ValueError("ai_service_key and artifacts_service_key must differ and have 32 characters or more")
            if _LOCAL_MFA_KEY in self.mfa_encryption_keys:
                raise ValueError(f"mfa_encryption_keys must be set in {self.app_env}")
            if "*" in self.forwarded_allow_ips:
                raise ValueError("forwarded_allow_ips must name the proxy, or callers could invent their address")
            if "localhost" in self.email_from:
                raise ValueError(f"email_from must be a real sender in {self.app_env}")
            if not self.smtp_host:
                raise ValueError(f"smtp_host is required in {self.app_env}: accounts are verified by email")
        return self


@lru_cache
def get_settings() -> CoreSettings:
    return CoreSettings()  # type: ignore[call-arg]  # values come from the environment
