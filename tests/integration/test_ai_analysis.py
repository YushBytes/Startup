from typing import Any
from uuid import UUID

import httpx2
import pytest
from ai_intelligence import analysis
from ai_intelligence.core_client import CoreClient, ExtractSource
from ai_intelligence.ports import AiUnavailableError, Completion, InvalidOutputError, Prompt
from platform_ops.worker import Consumer, drain, register
from sqlalchemy import Engine, text

from tests.ai import FakeGateway
from tests.core import AI, Person, World

KEY = AI["X-Service-Key"]
README = "# Invoice Kit\n\nCreates PDF invoices with GST. Install it with `pip install invoice-kit`.\n"
IDEAS = {
    "proposals": [
        {"field": "title", "values": ["Invoice Kit for shops"], "confidence": 0.8, "evidence": ["README.md"]},
        {"field": "summary", "values": ["Guaranteed secure"], "confidence": 0.8, "evidence": ["README.md"]},
    ],
    "questions": ["Which invoice layouts are included?"],
}


class Files:
    """Person 3's service, as proposed. It records which files were read."""

    def __init__(self, sha256: str = "ab" * 32) -> None:
        self.read: list[str] = []
        self.sha256 = sha256

    def source(self) -> ExtractSource:
        return ExtractSource(httpx2.Client(transport=httpx2.MockTransport(self._answer)), "http://files", KEY)

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        artifact_id = request.url.path.split("/")[-2]
        self.read.append(artifact_id)
        files = [{"path": "README.md", "kind": "documentation", "text": README}]
        return httpx2.Response(200, json={"artifact_id": artifact_id, "sha256": self.sha256, "files": files})


class Editing(FakeGateway):
    """Someone changes the page while the model is thinking, as often as `times` says."""

    def __init__(self, dev: Person, project_id: str, times: int, **answers: Any) -> None:
        super().__init__(**answers)
        self.dev, self.project_id, self.times = dev, project_id, times

    def complete[T: Any](self, prompt: Prompt[T], data: Any) -> Completion[T]:
        if prompt.task == "copilot" and self.times:
            self.times -= 1
            self.dev.call("PATCH", f"/projects/{self.project_id}", {"summary": f"Edit {self.times}"})
        return super().complete(prompt, data)


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


def ours(world: World, gateway: FakeGateway, files: Files | None = None) -> Consumer:
    made = analysis.consumer(gateway, CoreClient(world.client, "http://testserver", KEY), (files or Files()).source())
    register(world.engine, [made])
    return made


def deliveries(db: Engine) -> list[tuple[Any, ...]]:
    query = "SELECT status, attempts, failure_reason FROM event_deliveries WHERE consumer = 'ai-analysis' ORDER BY id"
    with db.connect() as conn:
        return [tuple(row) for row in conn.execute(text(query))]


def completed(db: Engine) -> list[dict[str, Any]]:
    query = "SELECT payload FROM outbox_events WHERE event_type = 'analysis.completed' ORDER BY seq"
    with db.connect() as conn:
        return list(conn.execute(text(query)).scalars())


def due(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("UPDATE event_deliveries SET next_attempt_at = now() WHERE status = 'pending'"))


def test_a_request_becomes_suggestions(world: World, dev: Person, db: Engine) -> None:
    gateway, files = FakeGateway(profile={}, copilot=IDEAS), Files()
    worker = ours(world, gateway, files)
    project_id = world.draft(dev, ai_allowed=True)
    old = world.file(project_id)
    newest = world.file(project_id)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    world.work()

    found = dev.get(f"/projects/{project_id}/suggestions")
    assert [(p["field"], p["value"], p["evidence"]) for p in found["proposals"]] == [
        ("title", "Invoice Kit for shops", ["README.md"])
    ]
    texts = {q["text"]: q for q in found["questions"]}
    assert "Which invoice layouts are included?" in texts
    assert files.read == [newest] != [old]
    run = found["last_run"]
    assert "copilot-1" in run["source"] and "profile" in run["source"]
    assert completed(db) == [{"run_id": run["run_id"], "project_id": project_id, "outcome": "passed"}]
    with db.connect() as conn:
        query = "SELECT event_type, producer, correlation_id FROM outbox_events WHERE event_type LIKE 'analysis.%'"
        events = {row[0]: row for row in conn.execute(text(query))}
    assert events["analysis.completed"].producer == "ai-intelligence"
    assert events["analysis.completed"].correlation_id == events["analysis.requested"].correlation_id
    assert dev.get(f"/projects/{project_id}")["title"] == "Invoice Kit"  # nobody accepted it yet

    question = texts["Which licence applies to the source code?"]
    dev.post(f"/projects/{project_id}/questions/{question['question_id']}/answer", {"answer": "MIT"})
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    again = dev.get(f"/projects/{project_id}/suggestions")["questions"]
    assert [q["answer"] for q in again if q["text"] == question["text"]] == ["MIT"]
    assert "MIT" in "".join(gateway.calls[-1][1].values())


def test_an_edit_meanwhile_is_read_again_once_and_then_later(world: World, dev: Person, db: Engine) -> None:
    project_id = world.draft(dev, ai_allowed=True)
    gateway = Editing(dev, project_id, 1, profile={}, copilot=IDEAS)
    worker = ours(world, gateway)
    world.file(project_id)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert deliveries(db) == [("done", 1, None)]
    revision = dev.get(f"/projects/{project_id}")["revision"]
    assert dev.get(f"/projects/{project_id}/suggestions")["last_run"]["revision"] == revision

    gateway.times = 2
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert deliveries(db)[1] == ("pending", 1, "StaleError: stale_analysis")
    due(db)
    drain(db, [worker])
    assert deliveries(db)[1] == ("done", 2, None)
    assert [c["outcome"] for c in completed(db)] == ["passed", "passed"]


def test_without_permission_nothing_is_sent_to_a_model(world: World, dev: Person, db: Engine) -> None:
    gateway = FakeGateway(profile={}, copilot=IDEAS)
    worker = ours(world, gateway)
    project_id = world.draft(dev, ai_allowed=True)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    dev.call("PATCH", f"/projects/{project_id}", {"ai_allowed": False})
    drain(db, [worker])
    assert deliveries(db) == [("done", 1, None)]
    assert (gateway.calls, completed(db)) == ([], [])


def test_an_attempt_that_stored_its_result_and_then_failed_is_repeated_safely(
    world: World, dev: Person, db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(profile={}, copilot=IDEAS)
    worker = ours(world, gateway)
    project_id = world.draft(dev, ai_allowed=True)
    world.file(project_id)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    with monkeypatch.context() as patched:
        patched.setattr(analysis.outbox, "publish", lambda *_: 1 / 0)
        drain(db, [worker])
    first = dev.get(f"/projects/{project_id}/suggestions")
    assert deliveries(db)[0][0] == "pending"
    assert completed(db) == []

    gateway.answers["copilot"] = InvalidOutputError()  # the stored result stays the result
    due(db)
    drain(db, [worker])
    assert dev.get(f"/projects/{project_id}/suggestions") == first
    assert completed(db) == [{"run_id": first["last_run"]["run_id"], "project_id": project_id, "outcome": "passed"}]


def test_text_of_a_file_without_a_passed_scan_is_never_read(world: World, dev: Person, db: Engine) -> None:
    files = Files()
    worker = ours(world, FakeGateway(profile={}, copilot=IDEAS), files)
    project_id = world.draft(dev, ai_allowed=True)
    passed = world.file(project_id)
    for state in ("pending", "failed", "error", "unsupported"):
        world.file(project_id, state)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert files.read == [passed]

    world.file(project_id, "failed", passed)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert files.read == [passed]
    assert dev.get(f"/projects/{project_id}/suggestions")["proposals"] == []  # README.md is no source any more


def test_an_extract_of_other_bytes_is_refused(world: World, dev: Person, db: Engine) -> None:
    gateway = FakeGateway(profile={}, copilot=IDEAS)
    worker = ours(world, gateway, Files("cd" * 32))
    project_id = world.draft(dev, ai_allowed=True)
    world.file(project_id)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert deliveries(db)[0][0] == "pending"
    assert gateway.calls == []


def test_an_outage_is_retried_and_unusable_output_is_reported(world: World, dev: Person, db: Engine) -> None:
    gateway = FakeGateway(profile={}, copilot=AiUnavailableError("budget"))
    worker = ours(world, gateway)
    project_id = world.draft(dev, ai_allowed=True)
    dev.post(f"/projects/{project_id}/analysis", expect=202)
    drain(db, [worker])
    assert deliveries(db)[0][:2] == ("pending", 1)
    assert dev.get(f"/projects/{project_id}/suggestions")["last_run"] is None

    gateway.answers["copilot"] = InvalidOutputError("never in shape")
    due(db)
    drain(db, [worker])
    found = dev.get(f"/projects/{project_id}/suggestions")
    assert (found["last_run"]["outcome"], found["proposals"], found["questions"]) == ("failed", [], [])
    assert [c["outcome"] for c in completed(db)] == ["failed"]
    assert UUID(completed(db)[0]["run_id"]) == UUID(found["last_run"]["run_id"])
