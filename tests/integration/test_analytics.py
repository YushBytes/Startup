import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from event_contracts.payloads import (
    ArtifactDownloaded,
    OrderItem,
    OrderPaid,
    OrderRefunded,
    Payload,
    ReleasePublished,
)
from fastapi.testclient import TestClient
from platform_ops import analytics, datasets, outbox, search
from platform_ops.analytics import Pseudonymizer
from platform_ops.periodic import Task, run_if_due
from platform_ops.worker import QueueCollector, drain, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.fakes import FakeCore, project

ASHA, RAVI, ADMIN = UUID(int=1), UUID(int=2), UUID(int=3)
PSEUDONYM = Pseudonymizer(b"test")
NOW = datetime.now(UTC)
YESTERDAY = (NOW - timedelta(days=1)).replace(hour=12)


def headers(user: UUID, role: str = "customer") -> dict[str, str]:
    return {"X-Test-User": f"{user}:{role}"}


@pytest.fixture
def listed(db: Engine, core: FakeCore) -> UUID:
    ours = project("Invoice Kit")
    core.add(ours)
    core.owners[ours.project_id] = RAVI
    with Session(db) as session, session.begin():
        search.rebuild(session, core)
    return ours.project_id


def event(project_id: UUID, name: str = "project_view", **changes: Any) -> dict[str, Any]:
    base = {"event_id": uuid4(), "name": name, "occurred_at": NOW, "project_id": project_id}
    return json.loads(json.dumps(base | changes, default=str))  # type: ignore[no-any-return]


def send(client: TestClient, *events: dict[str, Any], user: UUID | None = None) -> Any:
    response = client.post("/api/v1/analytics/events", json={"events": events}, headers=headers(user) if user else {})
    assert response.status_code == 202, response.text
    return response.json()


def consent(client: TestClient, user: UUID, analytics_ok: bool, ml: bool = False) -> None:
    body = {"analytics": analytics_ok, "ml_training": ml}
    assert client.put("/api/v1/privacy/consent", json=body, headers=headers(user)).status_code == 200


def publish(db: Engine, *events: tuple[str, Payload, datetime]) -> None:
    ours = analytics.consumer(PSEUDONYM)
    register(db, [ours])
    with Session(db) as session, session.begin():
        for name, payload, at in events:
            outbox.publish(session, name, payload, occurred_at=at)
    drain(db, [ours])


def paid(buyer: UUID, *amounts: int, project_id: UUID | None = None, order_id: UUID | None = None) -> OrderPaid:
    items = tuple(OrderItem(project_id=project_id or uuid4(), offer_kind="hosted", amount_minor=a) for a in amounts)
    return OrderPaid(order_id=order_id or uuid4(), buyer_id=buyer, currency="INR", items=items)


def refund(order: OrderPaid, amount: int) -> OrderRefunded:
    item = order.items[0].model_copy(update={"amount_minor": amount})
    return OrderRefunded(**order.model_dump(exclude={"items"}), items=(item,), refund_id=uuid4())


def column(db: Engine, sql: str) -> list[Any]:
    with db.connect() as conn:
        return list(conn.scalars(text(sql)))


def test_intake_deduplicates_and_explains_rejections(client: TestClient, listed: UUID) -> None:
    good = event(listed)
    bad = [
        event(listed, occurred_at=NOW - timedelta(days=8)),
        event(listed, occurred_at=NOW + timedelta(hours=1)),
        event(uuid4()),
        event(listed, "install_reported", outcome="success"),
    ]
    result = send(client, good, *bad)
    assert result["accepted"] == 1
    assert [r["reason"] for r in result["rejected"]] == [
        "too_old",
        "in_the_future",
        "unknown_project",
        "sign_in_required",
    ]
    assert send(client, good) == {"accepted": 0, "duplicates": 1, "rejected": []}
    extra = {"events": [event(listed) | {"device_fingerprint": "x"}]}
    assert client.post("/api/v1/analytics/events", json=extra).status_code == 422


def test_people_are_linked_only_with_consent_and_can_withdraw(client: TestClient, db: Engine, listed: UUID) -> None:
    actors = "SELECT actor FROM analytics_events ORDER BY received_at, name"
    send(client, event(listed), user=ASHA)
    assert column(db, actors) == [None]
    consent(client, ASHA, True)
    send(client, event(listed), user=ASHA)
    publish(db, ("order.paid", paid(ASHA, 100), NOW))
    assert column(db, actors) == [None, PSEUDONYM(ASHA), PSEUDONYM(ASHA)]
    assert str(ASHA) not in str(column(db, "SELECT analytics_events::text FROM analytics_events"))
    consent(client, ASHA, False)
    assert column(db, "SELECT name FROM analytics_events WHERE actor IS NOT NULL") == ["purchase"]
    body = {"analytics": False, "ml_training": True}
    assert client.put("/api/v1/privacy/consent", json=body, headers=headers(ASHA)).status_code == 422


def test_metrics_match_hand_computed_values(client: TestClient, db: Engine, listed: UUID) -> None:
    first, second = paid(ASHA, 1000), paid(ASHA, 500, 250)
    release = ReleasePublished(project_id=listed, owner_id=RAVI, release_id=uuid4(), version_label="1.0")
    publish(
        db,
        ("order.paid", first, YESTERDAY - timedelta(days=3)),
        ("order.paid", second, YESTERDAY),
        ("order.paid", paid(RAVI, 100), YESTERDAY),
        ("order.refunded", refund(second, 200), YESTERDAY + timedelta(hours=1)),
        ("release.published", release, YESTERDAY - timedelta(days=10)),
    )
    at = {"occurred_at": YESTERDAY}
    send(client, *(event(listed, **at) for _ in range(8)))
    installs = ["success", "success", "success", "failure"]
    send(client, *(event(listed, "install_reported", outcome=o, **at) for o in installs), user=ASHA)
    clicked = client.get("/api/v1/search", params={"q": "invoice"}).json()["search_id"]
    client.get("/api/v1/search", params={"q": "nothing"})
    send(client, event(listed, "search_click", search_id=clicked))
    with db.begin() as conn:
        conn.execute(text("UPDATE search_queries SET created_at = :t"), {"t": YESTERDAY})

    with Session(db) as session, session.begin():
        for _ in range(2):  # recomputing changes nothing
            analytics.compute_day(session, YESTERDAY.date())
    day = YESTERDAY.date().isoformat()
    response = client.get(
        "/api/v1/admin/metrics", params={"since": day, "until": day}, headers=headers(ADMIN, "administrator")
    )
    values = {(m["metric"], m["dimension"]): float(m["value"]) for m in response.json()}
    expected = {
        ("orders", ""): 2,
        ("sales_minor", "INR"): 850,
        ("refunds_minor", "INR"): 200,
        ("repeat_buyers", ""): 1,  # Asha; Ravi's first order was yesterday
        ("project_views", ""): 8,
        ("view_to_order_rate", ""): 0.25,
        ("install_success_rate", ""): 0.75,
        ("refund_rate_28d", ""): 1 / 3,
        ("active_developers_28d", ""): 1,
        ("search_click_rate", ""): 0.5,
        ("search_no_result_rate", ""): 0.5,
        ("disputes", ""): 0,
    }
    assert {k: values[k] for k in expected} == pytest.approx(expected)


def test_rates_are_absent_without_a_denominator(db: Engine) -> None:
    with Session(db) as session, session.begin():
        analytics.compute_day(session, YESTERDAY.date())
    names = set(column(db, "SELECT metric FROM daily_metrics"))
    assert "orders" in names
    assert not {n for n in names if "rate" in n}


def test_metrics_and_stats_permissions(client: TestClient, db: Engine, listed: UUID) -> None:
    params = {"since": "2026-01-01", "until": "2026-01-02"}
    assert client.get("/api/v1/admin/metrics", params=params, headers=headers(ASHA)).status_code == 403
    order = paid(ASHA, 700, project_id=listed)
    download = ArtifactDownloaded(artifact_id=uuid4(), project_id=listed, user_id=ASHA)
    publish(db, ("order.paid", order, NOW), ("order.refunded", refund(order, 50), NOW))
    publish(db, ("artifact.downloaded", download, NOW))
    url = f"/api/v1/analytics/projects/{listed}"
    assert client.get(url, headers=headers(ASHA)).status_code == 404
    stats = client.get(url, headers=headers(RAVI)).json()
    assert stats["counts"] == {"purchase": 1, "refund": 1, "download": 1}
    assert (stats["sales_minor"], stats["refunds_minor"]) == ({"INR": 700}, {"INR": 50})


def test_quality_checks_find_planted_faults(db: Engine) -> None:
    with Session(db) as session, session.begin():
        assert set(analytics.check_quality(session).values()) == {0}
    order, orphan, twice = paid(ASHA, 100), paid(ASHA, 100), paid(ASHA, 100)
    publish(
        db,
        ("order.paid", order, NOW),
        ("order.refunded", refund(order, 101), NOW),
        ("order.refunded", refund(orphan, 1), NOW),
        ("order.paid", twice, NOW),
        ("order.paid", twice, NOW),
    )
    with Session(db) as session, session.begin():
        outbox.publish(session, "order.paid", paid(ASHA, 5))  # never consumed
        session.execute(text("UPDATE outbox_events SET created_at = now() - interval '2 hours'"))
        found = analytics.check_quality(session)
    assert found == {
        "order_missing_from_analytics": 1,
        "refund_without_purchase": 1,
        "refund_exceeds_purchase": 1,
        "order_paid_twice": 1,
        "event_in_the_future": 0,
    }
    gauges = {m.name: m.samples for m in QueueCollector(db).collect()}
    assert {s.labels["check"]: s.value for s in gauges["data_quality_violations"]} == found


def test_dataset_holds_only_consenting_people_under_new_names(
    client: TestClient, db: Engine, listed: UUID, tmp_path: Path
) -> None:
    consent(client, ASHA, True, ml=True)
    consent(client, RAVI, True)
    for user in (ASHA, RAVI, None):
        send(client, event(listed), user=user)
    with Session(db) as session, session.begin():
        manifest = datasets.export(
            session,
            tmp_path,
            since=NOW - timedelta(days=1),
            until=NOW + timedelta(days=1),
            purpose="search ranking",
            operator="asha",
        )
    raw = (tmp_path / manifest["file"]).read_bytes()
    assert (manifest["rows"], manifest["rows_excluded"]) == (1, 2)
    assert manifest["sha256"] == hashlib.sha256(raw).hexdigest()
    assert PSEUDONYM(ASHA) not in raw.decode()
    assert column(db, "SELECT action FROM audit_log") == ["dataset.exported"]


def test_periodic_task_runs_once_per_interval_and_retries_after_failure(db: Engine) -> None:
    runs: list[int] = []

    def work(session: Session) -> None:
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError

    task = Task("t", timedelta(hours=1), work)
    with pytest.raises(RuntimeError):
        run_if_due(db, task)
    assert [run_if_due(db, task) for _ in range(3)] == [True, False, False]


def test_every_metric_is_documented() -> None:
    doc = Path("docs/contracts/metrics.md").read_text(encoding="utf-8")
    for name, metric in analytics.METRICS.items():
        assert f"| `{name}` | {metric.formula} |" in doc
