import pytest
from common_utils.db import make_engine
from core_api.app import build
from core_api.settings import CoreSettings
from fastapi.testclient import TestClient
from platform_ops.ports import NoCore
from pydantic import ValidationError
from sqlalchemy import Engine

NO_DATABASE = "postgresql+psycopg://app:hunter2@127.0.0.1:1/startup"


def client_for(engine: Engine) -> TestClient:
    settings = CoreSettings.model_validate({"database_url": NO_DATABASE})
    return TestClient(build(settings, engine, NoCore()))


def test_liveness_ignores_the_database_and_readiness_depends_on_it(engine: Engine) -> None:
    with client_for(engine) as up, client_for(make_engine(NO_DATABASE)) as down:
        assert (up.get("/healthz").status_code, up.get("/readyz").status_code) == (200, 200)
        assert down.get("/healthz").status_code == 200
        refused = down.get("/readyz")
        assert (refused.status_code, refused.json()) == (503, {"status": "database unavailable"})


def test_a_database_failure_tells_the_caller_nothing() -> None:
    with client_for(make_engine(NO_DATABASE)) as down:
        reply = down.get("/api/v1/search?q=x")
    assert (reply.status_code, reply.json()["code"]) == (500, "internal_error")
    assert not any(leak in reply.text for leak in ("hunter2", "127.0.0.1", "psycopg", "SELECT"))


def test_invalid_input_names_the_field_and_never_repeats_the_value(api: TestClient) -> None:
    reply = api.get("/api/v1/search?page=hunter2")
    assert reply.status_code == 422
    assert reply.headers["content-type"].startswith("application/problem+json")
    assert [e["field"] for e in reply.json()["errors"]] == ["query.page"]
    assert "hunter2" not in reply.text


@pytest.fixture
def api(engine: Engine) -> TestClient:
    return client_for(engine)


def test_start_up_stops_when_a_required_setting_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(ValidationError, match="database_url"):
        CoreSettings(_env_file=None)  # type: ignore[call-arg]
