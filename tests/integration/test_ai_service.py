from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
from ai_intelligence import rag
from ai_intelligence.app import Ai, build, forget_calls
from ai_intelligence.core_client import CoreClient, ExtractSource
from ai_intelligence.ports import AiUnavailableError
from ai_intelligence.settings import AiSettings
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.ai import FakeGateway

KEY = {"X-Service-Key": "local-only-ai-service-key"}
ARTIFACT = str(uuid4())
PYPROJECT = '[project]\nname = "kit"\nrequires-python = ">=3.12"\n'


def artifacts(request: httpx2.Request) -> httpx2.Response:
    if ARTIFACT not in request.url.path:
        return httpx2.Response(404)
    files = [{"path": "pyproject.toml", "kind": "manifest", "text": PYPROJECT}]
    return httpx2.Response(200, json={"artifact_id": ARTIFACT, "sha256": "ab" * 32, "files": files})


SCANNED, UNSCANNED, PRIVATE = (str(uuid4()) for _ in range(3))


def core(request: httpx2.Request) -> httpx2.Response:
    project_id = request.url.path.split("/")[-2]
    if project_id == PRIVATE:
        return httpx2.Response(403, json={"code": "ai_not_allowed"})
    state = "passed" if project_id == SCANNED else "failed"
    file = {"artifact_id": ARTIFACT, "sha256": "ab" * 32, "scan": {"state": state}}
    body = {"project_id": project_id, "revision": 1, "content": {}, "files": [file], "questions": []}
    return httpx2.Response(200, json=body)


def service(db: Engine, **answers: Any) -> TestClient:
    settings = AiSettings.model_validate({"database_url": "unused"})
    http = httpx2.Client(transport=httpx2.MockTransport(artifacts))
    extracts = ExtractSource(http, "http://artifacts", KEY["X-Service-Key"])
    client = CoreClient(httpx2.Client(transport=httpx2.MockTransport(core)), "http://core", KEY["X-Service-Key"])
    return TestClient(build(Ai(settings, db, FakeGateway(**answers), client, extracts)))


def index(db: Engine, project_id: UUID, words: str) -> None:
    with Session(db) as session, session.begin():
        rag.index_project(session, FakeGateway(), project_id, [rag.Document("page", "page", words)], model="fake-1")


def test_every_route_needs_the_service_key(db: Engine) -> None:
    client = service(db)
    found = [
        ("POST", "/api/v1/internal/ai/compatibility"),
        ("POST", "/api/v1/internal/ai/answers"),
        ("GET", f"/api/v1/internal/ai/projects/{uuid4()}/similar"),
    ]
    for method, path in found:
        for headers in ({}, {"X-Service-Key": "guess"}, {"X-Service-Key": "local-only-artifacts-service-key"}):
            reply = client.request(method, path, headers=headers)
            assert (reply.status_code, reply.json()["code"]) == (401, "invalid_service_key"), path
    assert client.get("/readyz").status_code == 200


@pytest.mark.parametrize(
    ("version", "verdict"), [("3.13.1", "likely_compatible"), ("3.9", "incompatible"), (None, "unknown")]
)
def test_compatibility_comes_from_rules_also_without_a_model(db: Engine, version: str | None, verdict: str) -> None:
    client = service(db, compatibility=AiUnavailableError())
    system = {"os": "linux", "runtimes": {"python": version} if version else {}}
    url, body = "/api/v1/internal/ai/compatibility", {"project_id": SCANNED, "artifact_id": ARTIFACT, "system": system}
    reply = client.post(url, json=body, headers=KEY).json()
    assert reply["result"]["verdict"] == verdict
    assert reply["explanation"]
    assert client.post(url, json=body | {"artifact_id": str(uuid4())}, headers=KEY).status_code == 404
    assert client.post(url, json=body | {"project_id": UNSCANNED}, headers=KEY).status_code == 404
    assert client.post(url, json=body | {"project_id": PRIVATE}, headers=KEY).status_code == 403


def test_answers_stay_inside_one_project(db: Engine) -> None:
    ours, other = uuid4(), uuid4()
    index(db, ours, "export invoices as pdf files")
    index(db, other, "export invoices as csv files")
    client = service(db, answer={"text": "It exports PDF files.", "passages": [1]})
    body = {"question": "export invoices", "project_id": str(ours)}
    reply = client.post("/api/v1/internal/ai/answers", json=body, headers=KEY).json()
    assert reply["supported"]
    assert {s["project_id"] for s in reply["sources"]} == {str(ours)}
    empty = client.post("/api/v1/internal/ai/answers", json=body | {"project_id": str(uuid4())}, headers=KEY)
    assert empty.json() == {"supported": False, "text": "", "sources": []}
    similar = client.get(f"/api/v1/internal/ai/projects/{ours}/similar", headers=KEY)
    assert similar.json() == [str(other)]


def test_an_outage_is_a_temporary_error(db: Engine) -> None:
    project_id = uuid4()
    index(db, project_id, "export invoices")
    client = service(db, answer=AiUnavailableError())
    body = {"question": "export invoices", "project_id": str(project_id)}
    reply = client.post("/api/v1/internal/ai/answers", json=body, headers=KEY)
    assert (reply.status_code, reply.json()["code"]) == (503, "ai_unavailable")
    assert reply.headers["Retry-After"]


def test_records_of_calls_are_deleted_after_90_days(db: Engine) -> None:
    row = (
        "INSERT INTO ai_calls (call_id, provider, model, task, prompt_version, outcome, input_tokens, output_tokens, "
        "cost_usd, duration_ms, created_at) VALUES (gen_random_uuid(), 'p', 'm', 't', '1', 'ok', 1, 1, 0, 1, "
        "now() - make_interval(days => :age))"
    )
    with Session(db) as session, session.begin():
        session.execute(text(row), [{"age": 89}, {"age": 91}])
        forget_calls(session)
        assert session.scalar(text("SELECT count(*) FROM ai_calls")) == 1
