from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from event_contracts import EventEnvelope
from fastapi.testclient import TestClient
from platform_ops import audit
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tests.fakes import FakeCore

OWNER, REPORTER, MOD, MOD2, ADMIN = (UUID(int=i) for i in range(1, 6))
Call = Callable[..., Any]


def as_user(user: UUID, *roles: str) -> dict[str, str]:
    return {"X-Test-User": f"{user}:{','.join(roles or ('customer',))}"}


HEADERS = {
    MOD: as_user(MOD, "moderator"),
    MOD2: as_user(MOD2, "moderator"),
    ADMIN: as_user(ADMIN, "administrator"),
}


@pytest.fixture
def call(client: TestClient) -> Call:
    def send(user: UUID | None, method: str, path: str, body: Any = None, expect: int = 200) -> Any:
        headers = {} if user is None else HEADERS.get(user, as_user(user))
        response = client.request(method, f"/api/v1{path}", json=body, headers=headers)
        assert response.status_code == expect, response.text
        return response.json() if response.content else None

    return send


@pytest.fixture
def target(core: FakeCore) -> UUID:
    project_id = uuid4()
    core.owners[project_id] = OWNER
    return project_id


def report_body(target: UUID, **changes: Any) -> dict[str, Any]:
    return {"target_type": "project", "target_id": str(target), "reason_code": "spam", **changes}


def open_case(call: Call, target: UUID, moderator: UUID = MOD, **changes: Any) -> str:
    call(REPORTER, "POST", "/reports", report_body(target, **changes), 201)
    case_id: str = call(MOD, "GET", "/moderation/cases")[0]["case_id"]
    call(moderator, "POST", f"/moderation/cases/{case_id}/assign")
    return case_id


def decision(action: str = "suspend_project") -> dict[str, str]:
    return {"action": action, "reason_code": "malware", "note": "Scanner evidence reviewed"}


def events(db: Engine, event_type: str) -> list[EventEnvelope]:
    with db.connect() as conn:
        rows = conn.execute(text("SELECT * FROM outbox_events WHERE event_type = :t ORDER BY seq"), {"t": event_type})
        return [EventEnvelope.model_validate(dict(r._mapping)) for r in rows]


def test_report_to_reversed_decision(call: Call, db: Engine, target: UUID) -> None:
    case_id = open_case(call, target, reason_code="malware")
    decided = call(MOD, "POST", f"/moderation/cases/{case_id}/decision", decision(), 201)
    decision_id = decided["decision"]["decision_id"]
    assert decided["status"] == "decided"
    assert call(REPORTER, "GET", "/reports/mine")[0]["status"] == "decided"
    assert events(db, "moderation.case_decided")[0].payload["action"] == "suspend_project"

    appeal = {"statement": "The flagged file is a test fixture."}
    call(REPORTER, "POST", f"/moderation/decisions/{decision_id}/appeal", appeal, 404)  # not the owner
    call(OWNER, "POST", f"/moderation/decisions/{decision_id}/appeal", appeal, 201)
    call(OWNER, "POST", f"/moderation/decisions/{decision_id}/appeal", appeal, 409)
    assert len(call(MOD2, "GET", "/moderation/appeals")) == 1

    outcome = {"outcome": "overturned", "note": "Confirmed fixture"}
    call(MOD, "POST", f"/moderation/appeals/{decision_id}/decision", outcome, 403)  # reviewing own decision
    call(MOD2, "POST", f"/moderation/appeals/{decision_id}/decision", outcome, 201)
    call(MOD2, "POST", f"/moderation/appeals/{decision_id}/decision", outcome, 409)
    assert events(db, "moderation.appeal_decided")[0].payload["outcome"] == "overturned"

    trail = call(ADMIN, "GET", f"/admin/audit?target_id={target}")
    assert [(e["action"], e["actor"]) for e in trail] == [
        ("moderation.appeal_decided", str(MOD2)),
        ("moderation.case_decided", str(MOD)),
    ]
    assert trail[1]["correlation_id"] == str(events(db, "moderation.case_decided")[0].correlation_id)

    # The case is closed, so a new report opens a new one.
    call(REPORTER, "POST", "/reports", report_body(target), 201)
    assert call(MOD, "GET", "/moderation/cases")[0]["case_id"] != case_id


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/moderation/cases"),
        ("GET", f"/moderation/cases/{UUID(int=9)}"),
        ("POST", f"/moderation/cases/{UUID(int=9)}/assign"),
        ("POST", f"/moderation/cases/{UUID(int=9)}/decision"),
        ("GET", "/moderation/appeals"),
        ("POST", f"/moderation/appeals/{UUID(int=9)}/decision"),
        ("GET", "/admin/audit"),
    ],
)
def test_staff_routes_refuse_customers_and_strangers(call: Call, method: str, path: str) -> None:
    call(REPORTER, method, path, None, 403)
    call(None, method, path, None, 401)


def test_audit_needs_an_administrator(call: Call) -> None:
    call(MOD, "GET", "/admin/audit", None, 403)


def test_report_rules(call: Call, target: UUID, core: FakeCore) -> None:
    call(None, "POST", "/reports", report_body(target), 401)
    call(REPORTER, "POST", "/reports", report_body(uuid4()), 404)
    call(OWNER, "POST", "/reports", report_body(target), 422)
    call(REPORTER, "POST", "/reports", report_body(target), 201)
    call(REPORTER, "POST", "/reports", report_body(target), 409)
    for _ in range(19):
        other = uuid4()
        core.owners[other] = OWNER
        call(REPORTER, "POST", "/reports", report_body(other), 201)
    another = uuid4()
    core.owners[another] = OWNER
    call(REPORTER, "POST", "/reports", report_body(another), 429)


def test_takedown_needs_a_complete_statement(call: Call, target: UUID) -> None:
    notice = {
        "claimant_name": "Asha Rao",
        "claimant_contact": "asha@example.com",
        "work": "The icon set at https://example.com/icons",
        "good_faith_statement": True,
    }
    body = report_body(target, reason_code="copyright", takedown=notice)
    call(REPORTER, "POST", "/reports", body | {"takedown": notice | {"good_faith_statement": False}}, 422)
    call(REPORTER, "POST", "/reports", body | {"reason_code": "spam"}, 422)
    call(REPORTER, "POST", "/reports", body, 201)
    case_id = call(MOD, "GET", "/moderation/cases")[0]["case_id"]
    assert call(MOD, "GET", f"/moderation/cases/{case_id}")["reports"][0]["takedown"] == notice


def test_many_reports_raise_priority_but_never_act(call: Call, db: Engine, target: UUID) -> None:
    for i in range(5):
        call(UUID(int=100 + i), "POST", "/reports", report_body(target), 201)
    cases = call(MOD, "GET", "/moderation/cases")
    assert [(c["priority"], c["status"]) for c in cases] == [(2, "open")]
    assert events(db, "moderation.case_decided") == []


def test_only_the_assigned_uninvolved_moderator_decides(call: Call, target: UUID, core: FakeCore) -> None:
    case_id = open_case(call, target)
    call(MOD2, "POST", f"/moderation/cases/{case_id}/assign", None, 409)
    call(MOD2, "POST", f"/moderation/cases/{case_id}/decision", decision(), 409)
    core.owners[target] = MOD
    call(MOD, "POST", f"/moderation/cases/{case_id}/decision", decision(), 403)
    call(ADMIN, "POST", f"/moderation/cases/{case_id}/assign")
    call(ADMIN, "POST", f"/moderation/cases/{case_id}/decision", decision("remove_review"), 422)
    call(ADMIN, "POST", f"/moderation/cases/{case_id}/decision", decision(), 201)
    call(ADMIN, "POST", f"/moderation/cases/{case_id}/decision", decision(), 409)


def test_suspending_a_user_needs_an_administrator(call: Call) -> None:
    user = uuid4()
    case_id = open_case(call, user, target_type="user")
    call(MOD, "POST", f"/moderation/cases/{case_id}/decision", decision("suspend_user"), 403)


def test_audit_log_cannot_be_changed_and_hides_secrets(db: Engine) -> None:
    with Session(db) as session, session.begin():
        audit.record(
            session,
            audit.Action.PAYOUT_CHANGED,
            actor="cli:asha",
            target_type="user",
            target_id="u1",
            details={"api_key": "SECRET", "currency": "INR"},
        )
        assert audit.find(session)[0].details == {"api_key": "[redacted]", "currency": "INR"}
    for statement in ("UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
        with pytest.raises(DBAPIError, match="append-only"), db.begin() as conn:
            conn.execute(text(statement))
