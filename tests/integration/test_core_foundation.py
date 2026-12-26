import httpx2
import pytest
from common_utils.db import make_engine
from core_api.api import Core
from core_api.app import build
from core_api.mail import ConsoleSender
from core_api.settings import CoreSettings
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

NO_DATABASE = "postgresql+psycopg://app:hunter2@127.0.0.1:1/startup"


def client_for(engine: Engine) -> TestClient:
    settings = CoreSettings.model_validate({"database_url": NO_DATABASE})
    return TestClient(build(settings, engine, Core(settings, ConsoleSender(), httpx2.Client())))


def test_liveness_ignores_the_database_and_readiness_depends_on_it(engine: Engine) -> None:
    with client_for(engine) as up, client_for(make_engine(NO_DATABASE)) as down:
        assert (up.get("/healthz").status_code, up.get("/readyz").status_code) == (200, 200)
        assert down.get("/healthz").status_code == 200
        refused = down.get("/readyz")
        assert (refused.status_code, refused.json()) == (503, {"status": "database unavailable"})


def test_a_database_failure_tells_the_caller_nothing() -> None:
    with client_for(make_engine(NO_DATABASE)) as down:
        reply = down.get("/api/v1/developers/asha")
    assert (reply.status_code, reply.json()["code"]) == (500, "internal_error")
    assert not any(leak in reply.text for leak in ("hunter2", "127.0.0.1", "psycopg", "SELECT"))


def test_invalid_input_names_the_field_and_never_repeats_the_value(api: TestClient) -> None:
    reply = api.post("/api/v1/auth/register", json={"email": "a@example.com", "password": "hunter2"})
    assert reply.status_code == 422
    assert reply.headers["content-type"].startswith("application/problem+json")
    assert [e["field"] for e in reply.json()["errors"]] == ["body.password"]
    assert "hunter2" not in reply.text


@pytest.fixture
def api(db: Engine) -> TestClient:
    return client_for(db)


def test_start_up_stops_when_a_required_setting_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(ValidationError, match="database_url"):
        CoreSettings(_env_file=None)  # type: ignore[call-arg]


def test_only_our_website_may_call_the_api_from_a_browser(api: TestClient) -> None:
    ask = {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
    ours = api.options("/api/v1/me", headers=ask | {"Origin": "http://localhost:3000"})
    assert (ours.status_code, ours.headers["Access-Control-Allow-Origin"]) == (200, "http://localhost:3000")
    assert "Access-Control-Allow-Credentials" not in ours.headers
    theirs = api.options("/api/v1/me", headers=ask | {"Origin": "https://evil.example"})
    assert (theirs.status_code, "Access-Control-Allow-Origin" in theirs.headers) == (400, False)


def test_cookies_never_sign_anyone_in(api: TestClient) -> None:
    """So a form on another website cannot act for a visitor, and CSRF tokens are not needed."""
    reply = api.post("/api/v1/me/deactivate", json={}, headers={"Cookie": "access_token=x; session=x"})
    assert reply.status_code == 401
    assert "Set-Cookie" not in api.post("/api/v1/auth/login", json={"email": "a@example.com", "password": "x"}).headers


def test_a_stuck_request_gives_up(db: Engine) -> None:
    engine = make_engine(db.url.render_as_string(hide_password=False), statement_seconds=1)
    with pytest.raises(OperationalError, match="statement timeout"), engine.connect() as conn:
        conn.execute(text("SELECT pg_sleep(3)"))
    engine.dispose()
