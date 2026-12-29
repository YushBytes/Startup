import re
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from common_utils.config import Settings
from pydantic import Field, SecretStr, model_validator

from artifact_processing.compatibility import SystemProfile
from artifact_processing.sandbox import Image, Runtime, SandboxLimits

MB = 1024 * 1024


class ArtifactSettings(Settings):
    # The first opens Person 1's routes for this service, the second opens our one route for the AI service.
    artifacts_service_key: SecretStr = Field(default=SecretStr("local-only-artifacts-service-key"), min_length=16)
    ai_service_key: SecretStr = Field(default=SecretStr("local-only-ai-service-key"), min_length=16)
    core_api_url: str = "http://127.0.0.1:8000"
    # A real one is chosen here, once a provider is approved. See `open_storage` in app.py.
    artifacts_storage: Literal["local"] = "local"
    artifacts_storage_dir: Path = Field(default=Path(".artifacts"), description="For local. Never a web root")

    max_upload_bytes: int = Field(default=200 * MB, ge=1)
    max_project_bytes: int = Field(default=2048 * MB, ge=1, description="All files of one project together")
    max_expanded_bytes: int = Field(default=1024 * MB, ge=1, description="Everything in one archive, unpacked")
    max_entries: int = Field(default=20_000, ge=1, description="Files and folders in one archive")
    max_ratio: int = Field(default=200, ge=2, description="Unpacked size divided by packed size")
    max_uploads: int = Field(default=8, ge=1, description="Uploads at the same time, per process")
    max_uploads_per_person: int = Field(default=2, ge=1, description="So that nobody can take all of them")
    min_free_bytes: int = Field(default=1024 * MB, ge=0, description="No uploads when the disk has less than this")
    upload_seconds: int = Field(default=900, ge=1)
    # All limits of one scan together must stay below LEASE in pipeline.py.
    inspection_seconds: int = Field(default=300, ge=1, le=600)

    clamav_host: str | None = Field(default=None, description="Unset: nothing looks for malware, so no file can pass")
    clamav_port: int = 3310
    signatures_max_age_days: int = Field(
        default=3, ge=1, description="With older ones the malware check does not count"
    )
    osv_api_url: str | None = Field(
        default=None,
        description="For example https://api.osv.dev. Receives names and versions of packages. Unset: not checked",
    )
    vulnerabilities_block_from: Literal["critical", "high"] = "high"
    # A check named here may be missing. It is still shown as skipped, never as passed.
    optional_checks: frozenset[Literal["malware", "vulnerabilities"]] = frozenset()
    rescan_days: int = Field(default=0, ge=0, description="Scan finished files again after so many days. 0: never")

    compatibility_systems: list[SystemProfile] = Field(
        default=[], max_length=20, description="Systems that the public page says something about, as a JSON list"
    )
    sandbox_limits: SandboxLimits = SandboxLimits()
    max_runs_per_day: int = Field(default=5, ge=1, le=20, description="For one file")
    sandbox_images: dict[Runtime, Image] = Field(default={}, description="Used once there is an execution adapter")

    artifact_metrics_port: int = 9101

    # The same settings as in the core API, because the same website uses both.
    public_base_url: str = "http://localhost:3000"
    cors_origins: list[str] = Field(default=[], description="Empty: only public_base_url")

    @property
    def allowed_origins(self) -> list[str]:
        return self.cors_origins or ["/".join(self.public_base_url.split("/")[:3])]

    @model_validator(mode="after")
    def _check(self) -> Self:
        if any(not re.fullmatch(r"https?://[^/*\s]+", origin) for origin in self.allowed_origins):
            raise ValueError("cors_origins must be exact origins, like https://startup.example")
        for system in self.compatibility_systems:
            if not (system.os and system.architecture and system.runtimes) or system.packages or system.settings:
                raise ValueError("compatibility_systems need os, architecture and runtimes, and nothing else")
        if self.is_shared:
            keys = {self.artifacts_service_key.get_secret_value(), self.ai_service_key.get_secret_value()}
            if len(keys) < 2 or min(map(len, keys)) < 32:
                raise ValueError("artifacts_service_key and ai_service_key must differ and have 32 characters or more")
            if "malware" in self.optional_checks or not self.clamav_host:
                raise ValueError(f"the malware check is required in {self.app_env}: set clamav_host")
            if not self.osv_api_url and "vulnerabilities" not in self.optional_checks:
                raise ValueError("set osv_api_url, or decide with optional_checks that vulnerabilities are not checked")
            if self.osv_api_url and not self.osv_api_url.startswith("https://"):
                raise ValueError(f"osv_api_url must use https in {self.app_env}")
            if any(not origin.startswith("https://") for origin in self.allowed_origins):
                raise ValueError(f"public_base_url and cors_origins must use https in {self.app_env}")
            if self.artifacts_storage == "local":
                raise ValueError(f"artifacts_storage local is a development adapter and cannot run in {self.app_env}")
        return self


@lru_cache
def get_settings() -> ArtifactSettings:
    return ArtifactSettings()  # type: ignore[call-arg]  # values come from the environment
