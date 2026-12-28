import json
import logging
from collections.abc import Iterator
from uuid import uuid4

import pytest
from common_utils import tracing
from common_utils.correlation import current_correlation_id
from common_utils.logs import JsonFormatter
from common_utils.web import CORRELATION_HEADER, ProblemError, install
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from opentelemetry import trace
from pydantic import BaseModel


class Body(BaseModel):
    age: int


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    tracing.setup_tracing("test", "test", None)
    app = FastAPI()
    install(app)

    @app.get("/things/{thing_id}")
    def thing(thing_id: str) -> dict[str, str | None]:
        return {"correlation": str(current_correlation_id()), "trace": tracing.current_trace_parent()}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("password=hunter2")

    @app.get("/conflict")
    def conflict() -> None:
        raise ProblemError(409, "already_decided", "The case is closed.")

    @app.get("/forbidden")
    def forbidden() -> None:
        raise HTTPException(403, "Not yours")

    @app.post("/body")
    def body(data: Body) -> Body:
        return data

    with TestClient(app) as test_client:
        yield test_client


def test_correlation_id_is_kept_or_created(client: TestClient) -> None:
    sent = str(uuid4())
    response = client.get("/things/1", headers={CORRELATION_HEADER: sent})
    assert response.headers[CORRELATION_HEADER] == sent == response.json()["correlation"]
    bad = client.get("/things/1", headers={CORRELATION_HEADER: "x\\ninjected"})
    assert bad.headers[CORRELATION_HEADER] == bad.json()["correlation"] != "x\\ninjected"


def test_incoming_trace_is_continued(client: TestClient) -> None:
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    response = client.get("/things/1", headers={"traceparent": f"00-{trace_id}-b7ad6b7169203331-01"})
    assert trace_id in response.json()["trace"]
    assert not trace.get_current_span().get_span_context().is_valid


def test_unhandled_error_is_safe_for_the_caller_and_logged_with_the_same_id(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    sent = str(uuid4())
    caplog.handler.setFormatter(JsonFormatter("api"))
    with caplog.at_level(logging.INFO):
        response = client.get("/boom", headers={CORRELATION_HEADER: sent})
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers[CORRELATION_HEADER] == sent == response.json()["correlation_id"]
    assert "hunter2" not in response.text + caplog.text
    lines = [json.loads(text) for text in caplog.text.splitlines()]
    ours = [entry for entry in lines if entry["logger"] == "common_utils.web"]
    assert [entry["message"] for entry in ours] == ["unhandled error", "request"]
    assert {entry["correlation_id"] for entry in ours} == {sent}


def test_errors_share_one_format(client: TestClient) -> None:
    conflict = client.get("/conflict").json()
    assert (conflict["status"], conflict["code"]) == (409, "already_decided")
    assert client.get("/forbidden").json()["code"] == "forbidden"
    assert client.get("/nowhere").json()["code"] == "not_found"
    invalid = client.post("/body", json={"age": "SECRET"})
    assert invalid.status_code == 422
    assert invalid.json()["errors"][0]["field"] == "body.age"
    assert "SECRET" not in invalid.text


def test_metrics_use_route_templates(client: TestClient) -> None:
    client.get("/things/some-private-id")
    text = client.get("/metrics").text
    assert 'route="/things/{thing_id}"' in text
    assert "some-private-id" not in text
