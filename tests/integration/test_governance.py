import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from common_utils.db import Base
from event_contracts.payloads import OrderItem, OrderPaid, UserRef
from fastapi.testclient import TestClient
from platform_ops import analytics, governance, notifications, outbox
from platform_ops.analytics import Pseudonymizer
from platform_ops.governance import RETENTION
from platform_ops.worker import drain, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.fakes import FakeCore

ASHA, RAVI, ADMIN = UUID(int=11), UUID(int=12), UUID(int=13)
PSEUDONYM = Pseudonymizer(b"test")


def headers(user: UUID, role: str = "customer") -> dict[str, str]:
    return {"X-Test-User": f"{user}:{role}"}


ADMIN_HEADERS = headers(ADMIN, "administrator")


def fill(client: TestClient, db: Engine, core: FakeCore, user: UUID) -> None:
    """Give a person at least one row in every table that can hold personal data."""
    target = uuid4()
    core.owners[target] = ADMIN
    for path, body in (
        ("/privacy/consent", {"analytics": True, "ml_training": True}),
        ("/notifications/preferences", {"projects": False}),
    ):
        assert client.put(f"/api/v1{path}", json=body, headers=headers(user)).status_code == 200
    report = {"target_type": "project", "target_id": str(target), "reason_code": "spam", "details": f"I am {user}"}
    assert client.post("/api/v1/reports", json=report, headers=headers(user)).status_code == 201
    consumers = [analytics.consumer(PSEUDONYM), notifications.notifier(core)]
    register(db, consumers)
    item = OrderItem(project_id=uuid4(), offer_kind="hosted", amount_minor=1)
    with Session(db) as session, session.begin():
        outbox.publish(session, "order.paid", OrderPaid(order_id=uuid4(), buyer_id=user, currency="INR", items=(item,)))
    drain(db, consumers)


def request_erasure(db: Engine, user: UUID) -> None:
    eraser = governance.consumer(PSEUDONYM)
    register(db, [eraser])
    with Session(db) as session, session.begin():
        outbox.publish(session, "user.deletion_requested", UserRef(user_id=user))
    drain(db, [eraser])


def tables_mentioning(db: Engine, user: UUID) -> set[str]:
    found = set()
    with db.connect() as conn:
        for table in Base.metadata.tables:
            sql = f"SELECT count(*) FROM {table} t WHERE t::text LIKE :id OR t::text LIKE :actor"  # noqa: S608
            if conn.scalar(text(sql), {"id": f"%{user}%", "actor": f"%{PSEUDONYM(user)}%"}):
                found.add(table)
    return found


# IDs without content: events until they expire, and the proof that the erasure happened.
AFTER_ERASURE = {"outbox_events", "audit_log", "erasure_requests"}


def test_erasure_leaves_no_personal_data(client: TestClient, db: Engine, core: FakeCore) -> None:
    fill(client, db, core, ASHA)
    fill(client, db, core, RAVI)
    ravi_before = tables_mentioning(db, RAVI)
    assert {"notifications", "analytics_events", "analytics_consents", "email_opt_outs", "moderation_reports"} <= (
        tables_mentioning(db, ASHA)
    )
    request_erasure(db, ASHA)
    assert tables_mentioning(db, ASHA) <= AFTER_ERASURE
    assert tables_mentioning(db, RAVI) == ravi_before
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM analytics_events WHERE name = 'purchase'")) == 2
        assert conn.scalar(text("SELECT count(*) FROM outbox_events WHERE event_type = 'user.data_erased'")) == 1


def test_legal_hold_postpones_erasure_until_release(client: TestClient, db: Engine, core: FakeCore) -> None:
    fill(client, db, core, ASHA)
    body = {"user_id": str(ASHA), "reason": "case 2026-1"}
    url = "/api/v1/admin/legal-holds"
    assert client.post(url, json=body, headers=headers(RAVI, "moderator")).status_code == 403
    hold_id = client.post(url, json=body, headers=ADMIN_HEADERS).json()["hold_id"]
    request_erasure(db, ASHA)
    assert "notifications" in tables_mentioning(db, ASHA)
    assert client.post(f"{url}/{hold_id}/release", headers=ADMIN_HEADERS).status_code == 200
    assert client.post(f"{url}/{hold_id}/release", headers=ADMIN_HEADERS).status_code == 404
    assert tables_mentioning(db, ASHA) <= AFTER_ERASURE | {"legal_holds"}
    assert client.get(url, headers=ADMIN_HEADERS).json() == []


def age_everything(db: Engine, days: int) -> None:
    with db.begin() as conn:
        conn.execute(text("ALTER TABLE audit_log DISABLE TRIGGER USER"))
        for table, column in {
            "outbox_events": "created_at",
            "search_queries": "created_at",
            "notifications": "created_at",
            "analytics_events": "occurred_at",
            "moderation_reports": "created_at",
            "audit_log": "occurred_at",
        }.items():
            conn.execute(
                text(f"UPDATE {table} SET {column} = now() - :age"),  # noqa: S608
                {"age": timedelta(days=days)},
            )
        conn.execute(text("ALTER TABLE audit_log ENABLE TRIGGER USER"))


def retention(db: Engine) -> dict[str, int]:
    with Session(db) as session, session.begin():
        return governance.apply_retention(session)


def test_retention_removes_only_what_expired(client: TestClient, db: Engine, core: FakeCore) -> None:
    fill(client, db, core, ASHA)
    client.get("/api/v1/search", params={"q": "x"})
    assert set(retention(db).values()) == {0}
    age_everything(db, 366)
    removed = retention(db)
    assert (removed["search_queries"], removed["notifications"]) == (1, 2)
    # The email request was never delivered, so only the finished order event goes.
    assert removed["outbox_events"] == 2
    age_everything(db, 3000)
    assert retention(db)["analytics_events"] == 0  # orders are kept
    with db.connect() as conn:
        assert conn.scalar(text("SELECT details FROM moderation_reports")) != ""  # the case is still open


def test_retention_spares_people_on_hold(client: TestClient, db: Engine, core: FakeCore) -> None:
    fill(client, db, core, ASHA)
    fill(client, db, core, RAVI)
    body = {"user_id": str(ASHA), "reason": "case 2026-1"}
    assert client.post("/api/v1/admin/legal-holds", json=body, headers=ADMIN_HEADERS).status_code == 201
    age_everything(db, 3000)
    removed = retention(db)
    assert (removed["audit_log"], removed["outbox_events"]) == (0, 0)
    assert "notifications" in tables_mentioning(db, ASHA)
    assert "notifications" not in tables_mentioning(db, RAVI)


def test_export_returns_only_the_callers_data(client: TestClient, db: Engine, core: FakeCore) -> None:
    fill(client, db, core, ASHA)
    fill(client, db, core, RAVI)
    response = client.get("/api/v1/privacy/export", headers=headers(ASHA))
    body: dict[str, Any] = response.json()
    assert [len(body[k]) for k in ("notifications", "activity", "reports")] == [2, 1, 1]
    assert body["consent"] == {"analytics": True, "ml_training": True}
    assert str(RAVI) not in response.text


def test_inventory_covers_every_table_and_matches_the_code() -> None:
    doc = Path("docs/data-inventory.md").read_text(encoding="utf-8")
    kept = dict(re.findall(r"^\| `(\w+)` \|.*\| ([^|]+) \|$", doc, re.MULTILINE))
    assert set(kept) == set(Base.metadata.tables)
    for rule in RETENTION:
        assert f"{rule.days} days" in kept[rule.table], rule.table
