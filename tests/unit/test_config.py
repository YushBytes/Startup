import pytest
from common_utils.config import Settings
from pydantic import ValidationError

LOCAL_URL = "postgresql+psycopg://startup:startup-local-only@127.0.0.1/startup"
REAL_URL = "postgresql+psycopg://startup:hunter2-real@db.internal/startup"


@pytest.mark.parametrize("env", ["staging", "production"])
def test_shared_environments_refuse_local_secrets(env: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", env)
    monkeypatch.setenv("DATABASE_URL", LOCAL_URL)
    with pytest.raises(ValidationError, match="database_url") as caught:
        Settings(_env_file=None)  # type: ignore[call-arg]
    assert "startup-local-only" not in str(caught.value)


def test_production_accepts_managed_secret_and_hides_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", REAL_URL)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.is_shared
    assert "hunter2" not in repr(settings)


def test_unknown_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("DATABASE_URL", REAL_URL)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
