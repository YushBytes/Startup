import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from event_contracts.payloads import ProjectRef, ProjectStatusChanged
from fastapi.testclient import TestClient
from platform_ops import outbox, search
from platform_ops.relevance import evaluate, load_judgments
from platform_ops.worker import drain, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.fakes import FakeCore, project

DATASET = Path("data/evaluation-datasets/search.json")


def rebuild(db: Engine, core: FakeCore) -> int:
    with Session(db) as session, session.begin():
        return search.rebuild(session, core)


def titles(client: TestClient, **params: Any) -> list[str]:
    response = client.get("/api/v1/search", params=params)
    assert response.status_code == 200, response.text
    return [item["title"] for item in response.json()["items"]]


def index_rows(db: Engine) -> list[tuple[Any, ...]]:
    with db.connect() as conn:
        return [tuple(r) for r in conn.execute(text("SELECT * FROM search_documents ORDER BY project_id"))]


def test_events_keep_the_index_in_step_and_rebuild_agrees(db: Engine, core: FakeCore) -> None:
    index = search.consumer(core)
    register(db, [index])
    kept, removed = project("Kept"), project("Removed")
    core.add(kept, removed)

    def announce(p_id: Any, event_type: str) -> None:
        ref = {"project_id": p_id, "owner_id": uuid4()}
        payload = (
            ProjectRef(**ref)
            if event_type == "project.updated"
            else ProjectStatusChanged(**ref, from_status="approved", to_status="published")
        )
        with Session(db) as session, session.begin():
            outbox.publish(session, event_type, payload)

    announce(kept.project_id, "project.status_changed")
    announce(removed.project_id, "project.status_changed")
    drain(db, [index])
    assert len(index_rows(db)) == 2

    core.add(kept.model_copy(update={"title": "Renamed"}))
    del core.projects[removed.project_id]  # suspended or unpublished
    announce(kept.project_id, "project.updated")
    announce(removed.project_id, "project.status_changed")
    drain(db, [index])
    incremental = index_rows(db)
    assert [row[1] for row in incremental] == ["Renamed"]

    assert rebuild(db, core) == 1
    assert index_rows(db) == incremental


def test_filters_combine(client: TestClient, db: Engine, core: FakeCore) -> None:
    core.add(
        project("A", category="ai", tags=("LLM", "Python"), platforms=("linux",), distributions=("hosted",)),
        project("B", category="ai", tags=("llm",), is_free=False, distributions=("source_code",)),
        project("C", category="finance", project_type="saas"),
    )
    rebuild(db, core)
    assert set(titles(client, category="ai")) == {"A", "B"}
    assert titles(client, category="ai", free=True) == ["A"]
    assert titles(client, tag=["llm", "PYTHON"]) == ["A"]
    assert titles(client, platform="Linux") == ["A"]
    assert titles(client, distribution="source_code") == ["B"]
    assert titles(client, project_type="saas") == ["C"]


def test_title_beats_description_and_hyphenated_names_split(client: TestClient, db: Engine, core: FakeCore) -> None:
    core.add(project("Other", description="works with auth"), project("fastapi-auth"))
    rebuild(db, core)
    assert titles(client, q="auth") == ["fastapi-auth", "Other"]


def test_typo_returns_similar_titles_and_says_so(client: TestClient, db: Engine, core: FakeCore) -> None:
    core.add(project("Invoice Generator"))
    rebuild(db, core)
    body = client.get("/api/v1/search", params={"q": "invoise"}).json()
    assert body["approximate"] is True
    assert body["items"][0]["title"] == "Invoice Generator"
    assert client.get("/api/v1/search", params={"q": "zzzz"}).json()["total"] == 0


def test_unmatched_word_is_tolerated_but_operators_are_respected(
    client: TestClient, db: Engine, core: FakeCore
) -> None:
    core.add(project("Ledger", description="accounting"))
    rebuild(db, core)
    assert titles(client, q="accounting software") == ["Ledger"]
    assert titles(client, q='"accounting software"') == []
    assert titles(client, q="software -accounting") == []


@pytest.mark.parametrize("q", ["'; DROP TABLE x;--", '"unclosed', "a & | ! b", ":*", "\x00", "%_\\", "((("])
def test_hostile_queries_are_harmless(client: TestClient, db: Engine, core: FakeCore, q: str) -> None:
    assert client.get("/api/v1/search", params={"q": q}).status_code == 200


def test_pages_do_not_overlap_and_limits_hold(client: TestClient, db: Engine, core: FakeCore) -> None:
    core.add(*(project(f"Tool {i}") for i in range(25)))
    rebuild(db, core)
    pages = [titles(client, q="tool", page=n, page_size=10) for n in (1, 2, 3)]
    assert [len(p) for p in pages] == [10, 10, 5]
    assert len({t for p in pages for t in p}) == 25
    assert client.get("/api/v1/search", params={"page_size": 51}).status_code == 422
    assert client.get("/api/v1/search", params={"q": "x" * 201}).status_code == 422


def test_query_log_holds_no_personal_data(client: TestClient, db: Engine, core: FakeCore) -> None:
    first = client.get("/api/v1/search", params={"q": "Asha@Example.com invoices", "category": "ai"}).json()
    second = client.get("/api/v1/search", params={"q": "x", "page": 2}).json()
    with db.connect() as conn:
        rows = conn.execute(text("SELECT search_id::text, query, filters, result_count FROM search_queries")).all()
    assert [tuple(r) for r in rows] == [(first["search_id"], "[email] invoices", ["category"], 0)]
    assert second["search_id"] is None


def test_relevance_does_not_regress(db: Engine, core: FakeCore) -> None:
    now = datetime.now(UTC)
    for i, fields in enumerate(json.loads(DATASET.read_text(encoding="utf-8"))["projects"]):
        core.add(project(**fields, updated_at=now - timedelta(days=i)))
    rebuild(db, core)
    with Session(db) as session:
        scores = {name: evaluate(session, load_judgments(DATASET), name) for name in search.RANKINGS}
    print(scores)
    assert scores[search.DEFAULT_RANKING].ndcg_at_10 >= 0.9
    assert scores[search.DEFAULT_RANKING].without_results == 0
