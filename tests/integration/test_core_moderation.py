"""A decision to suspend a person: carried out once, completely, and announced only when it is true."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from event_contracts.payloads import AppealDecided, ModerationDecided
from platform_ops import notifications, outbox
from platform_ops.worker import drain, process_one, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.core import PASSWORD, Person, World

SUSPENDED = "A moderator suspended your account."


def open_case(world: World, admin: Person, target: Person) -> str:
    name = f"reporter-{uuid4().hex[:8]}"
    body = {"target_type": "user", "target_id": str(target.id), "reason_code": "abuse", "details": "Bad."}
    world.person(name).post("/reports", body, 201)
    cases = [c for c in admin.get("/moderation/cases") if c["target_id"] == str(target.id)]
    case: str = cases[0]["case_id"]
    admin.post(f"/moderation/cases/{case}/assign")
    return case


def decide(world: World, admin: Person, target: Person, action: str = "suspend_user") -> str:
    """Record the decision without running the worker."""
    body = {"action": action, "reason_code": "abuse", "note": "Seen"}
    reply = admin.post(f"/moderation/cases/{open_case(world, admin, target)}/decision", body, 201)
    decision: str = reply["decision"]["decision_id"]
    return decision


def overturn(target: Person, other: Person, decision: str) -> None:
    target.post(f"/moderation/decisions/{decision}/appeal", {"statement": "It was a false alarm."}, 201)
    other.post(f"/moderation/appeals/{decision}/decision", {"outcome": "overturned", "note": "Agreed"}, 201)


def state(admin: Person, decision: str) -> tuple[str, str, str]:
    found = admin.get(f"/admin/moderation/decisions/{decision}/enforcement")
    return found["step"], found["state"], found["target_status"]


def notices(db: Engine, person: Person) -> list[str]:
    query = text("SELECT body FROM notifications WHERE user_id = :u AND channel = 'in_app' ORDER BY created_at")
    with db.connect() as conn:
        return list(conn.scalars(query, {"u": person.id}))


def status_changes(admin: Person, person: Person) -> list[dict[str, Any]]:
    entries = admin.get(f"/admin/audit?target_id={person.id}")
    return [e for e in entries if e["action"] == "account.status_changed"]


def publish(db: Engine, event_type: str, payload: Any) -> None:
    with Session(db) as session, session.begin():
        outbox.publish(session, event_type, payload)


def deliveries(db: Engine) -> list[tuple[str, str | None]]:
    query = text("""SELECT d.status, d.failure_reason FROM event_deliveries d JOIN outbox_events USING (event_id)
                    WHERE d.consumer = 'core' AND event_type LIKE 'moderation.%' ORDER BY d.id""")
    with db.connect() as conn:
        return [(r[0], r[1]) for r in conn.execute(query)]


def make_due(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("UPDATE event_deliveries SET next_attempt_at = now() WHERE status = 'pending'"))


def test_a_decision_suspends_the_account_ends_sessions_and_then_tells_the_person(world: World, db: Engine) -> None:
    admin = world.person("admin", "administrator")
    asha = world.person("asha", "moderator", developer=True)
    decision = decide(world, admin, asha)
    # Decided, but not carried out: nothing may say otherwise.
    assert state(admin, decision) == ("apply", "pending", "active")
    assert "moderator" in asha.get("/me")["roles"]
    assert notices(db, asha) == []

    world.work()
    assert state(admin, decision) == ("apply", "completed", "suspended")
    asha.get("/me", expect=401)
    assert world.client.get("/api/v1/developers/asha").status_code == 404
    assert len(notices(db, asha)) == 1 and notices(db, asha)[0].startswith(SUSPENDED)
    [entry] = status_changes(admin, asha)
    assert (entry["actor"], entry["reason"]) == (str(admin.id), "abuse")
    assert entry["details"] == {"from": "active", "to": "suspended"}
    assert world.events("user.status_changed") == ["user.status_changed"]

    asha = world.sign_in(asha.id, asha.email)  # only to read, appeal, secure or leave the account
    assert asha.get("/me")["roles"] == ["customer"]
    asha.get("/moderation/cases", expect=403)
    assert asha.get("/reports/mine", expect=403)["code"] == "account_suspended"


def test_only_an_administrator_can_decide_a_suspension(world: World, db: Engine) -> None:
    admin, mod = world.person("admin", "administrator"), world.person("mod", "moderator")
    asha = world.person("asha")
    body = {"action": "suspend_user", "reason_code": "abuse", "note": "Seen"}
    case = open_case(world, mod, asha)
    mod.post(f"/moderation/cases/{case}/decision", body, 403)
    asha.post(f"/moderation/cases/{case}/decision", body, 403)
    world.work()
    assert (world.user(asha).status, notices(db, asha)) == ("active", [])
    mod.get(f"/admin/moderation/decisions/{uuid4()}/enforcement", expect=403)
    admin.get(f"/admin/moderation/decisions/{uuid4()}/enforcement", expect=404)


def test_an_event_without_a_matching_decision_changes_nothing(world: World, db: Engine) -> None:
    admin, asha, ravi = world.person("admin", "administrator"), world.person("asha"), world.person("ravi")
    harmless = decide(world, admin, asha, "none")
    real = decide(world, admin, ravi)
    base = {"case_id": uuid4(), "target_type": "user", "target_id": asha.id, "action": "suspend_user"}
    for decision in (uuid4(), harmless, real):  # invented, decided otherwise, and about someone else
        forged = ModerationDecided.model_validate({**base, "decision_id": decision, "reason_code": "abuse"})
        publish(db, "moderation.case_decided", forged)
    undo = AppealDecided.model_validate({**base, "target_id": ravi.id, "decision_id": real, "outcome": "overturned"})
    publish(db, "moderation.appeal_decided", undo)
    drain(db, world._consumers)
    assert (world.user(asha).status, world.user(ravi).status) == ("active", "suspended")
    assert notices(db, asha) == []
    assert len(notices(db, ravi)) == 1
    failed = [reason for status, reason in deliveries(db) if status == "dead"]  # at once, and visible to operators
    assert len(failed) == 4 and all("recorded" in (reason or "") for reason in failed)


def test_a_forged_copy_of_a_carried_out_decision_is_reported(world: World, db: Engine) -> None:
    admin, asha, ravi = world.person("admin", "administrator"), world.person("asha"), world.person("ravi")
    decision = decide(world, admin, ravi)
    world.work()
    forged = {"case_id": uuid4(), "decision_id": decision, "target_type": "user", "target_id": asha.id}
    forged |= {"action": "suspend_user", "reason_code": "abuse"}
    publish(db, "moderation.case_decided", ModerationDecided.model_validate(forged))
    drain(db, world._consumers)
    assert [status for status, _ in deliveries(db)] == ["done", "dead"]  # not mistaken for a harmless repeat
    assert (world.user(asha).status, notices(db, asha)) == ("active", [])


def test_a_decision_by_someone_who_lost_the_role_is_not_carried_out(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    second = world.person("second", "administrator")
    decision = decide(world, admin, asha)
    world.change_user(admin, staff_role=None)
    drain(db, world._consumers)
    assert state(second, decision) == ("apply", "failed", "active")
    assert notices(db, asha) == []


def test_repeated_events_change_nothing_more(world: World, db: Engine) -> None:
    admin, second = world.person("admin", "administrator"), world.person("second", "administrator")
    asha = world.person("asha")
    decision = decide(world, admin, asha)
    world.work()

    def again() -> None:
        with db.begin() as conn:  # the same delivery once more, and a copy under a new event ID
            conn.execute(text("UPDATE event_deliveries SET status = 'pending', attempts = 0, next_attempt_at = now()"))
        copy = {"case_id": uuid4(), "decision_id": decision, "target_type": "user", "target_id": asha.id}
        copy |= {"action": "suspend_user", "reason_code": "abuse"}
        publish(db, "moderation.case_decided", ModerationDecided.model_validate(copy))
        world.work()

    again()
    assert (len(notices(db, asha)), len(status_changes(admin, asha))) == (1, 1)

    overturn(world.sign_in(asha.id, asha.email), second, decision)
    world.work()
    assert state(admin, decision) == ("reverse", "completed", "active")
    again()  # an old event must not suspend a person who won their appeal
    assert world.user(asha).status == "active"
    assert (len(notices(db, asha)), len(status_changes(admin, asha))) == (2, 2)


def test_two_workers_with_copies_of_one_decision_suspend_once(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    decision = decide(world, admin, asha)
    copy = {"case_id": uuid4(), "decision_id": decision, "target_type": "user", "target_id": asha.id}
    copy |= {"action": "suspend_user", "reason_code": "abuse"}
    for _ in range(3):
        publish(db, "moderation.case_decided", ModerationDecided.model_validate(copy))
    with Session(db) as session, session.begin():
        outbox.relay(session)
    core = next(c for c in world._consumers if c.name == "core")
    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(lambda _: process_one(db, core), range(4)))
    world.work()
    assert state(admin, decision) == ("apply", "completed", "suspended")
    assert (len(notices(db, asha)), len(status_changes(admin, asha))) == (1, 1)


def test_a_failure_undoes_everything_and_can_be_retried(
    world: World, db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    decision = decide(world, admin, asha)

    def broken(*_: Any) -> None:
        raise RuntimeError("database trouble")  # the last step, after the account has changed

    with monkeypatch.context() as patch:
        patch.setattr(notifications, "notify", broken)
        drain(db, [c for c in world._consumers if c.name == "core"])
        assert state(admin, decision) == ("apply", "pending", "active")
        assert deliveries(db)[0][0] == "pending" and deliveries(db)[0][1]
        asha.get("/me")  # the session still works, because nothing happened
        assert status_changes(admin, asha) == []
        core = next(c for c in world._consumers if c.name == "core")
        for _ in range(core.max_attempts - 1):
            make_due(db)
            assert process_one(db, core)
        assert state(admin, decision) == ("apply", "failed", "active")
    drain(db, world._consumers)
    assert notices(db, asha) == []

    with Session(db) as session, session.begin():
        assert outbox.requeue_dead(session, "core") == 1  # what `platform-ops requeue` does
    world.work()
    assert state(admin, decision) == ("apply", "completed", "suspended")
    assert len(notices(db, asha)) == 1


def test_another_decision_or_an_administrator_keeps_the_account_suspended(world: World, db: Engine) -> None:
    admin, second = world.person("admin", "administrator"), world.person("second", "administrator")
    asha, ravi = world.person("asha"), world.person("ravi")
    first = decide(world, admin, asha)
    world.work()
    later = decide(world, admin, asha)
    world.work()
    asha = world.sign_in(asha.id, asha.email)
    overturn(asha, second, first)
    world.work()
    assert world.user(asha).status == "suspended"
    overturn(asha, second, later)
    world.work()
    assert world.user(asha).status == "active"

    by_hand = {"status": "suspended", "reason_code": "fraud"}
    admin.call("PUT", f"/admin/users/{ravi.id}/status", by_hand, 204)
    decision = decide(world, admin, ravi)
    world.work()
    overturn(world.sign_in(ravi.id, ravi.email), second, decision)
    world.work()
    assert world.user(ravi).status == "suspended"


def test_an_appeal_that_arrives_first_wins(world: World, db: Engine) -> None:
    admin, second = world.person("admin", "administrator"), world.person("second", "administrator")
    asha = world.person("asha")
    decision = decide(world, admin, asha)
    overturn(asha, second, decision)
    with Session(db) as session, session.begin():
        outbox.relay(session)
    with db.begin() as conn:  # hold the decision back
        conn.execute(
            text("""UPDATE event_deliveries d SET next_attempt_at = now() + interval '1 hour' FROM outbox_events o
                    WHERE o.event_id = d.event_id AND o.event_type = 'moderation.case_decided'""")
        )
    drain(db, world._consumers)
    make_due(db)
    world.work()
    assert state(admin, decision) == ("reverse", "completed", "active")
    assert not any(SUSPENDED in body for body in notices(db, asha))
    assert status_changes(admin, asha) == []


def test_closed_accounts(world: World, db: Engine) -> None:
    admin, second = world.person("admin", "administrator"), world.person("second", "administrator")
    asha, ravi = world.person("asha"), world.person("ravi")
    paused, leaving = decide(world, admin, asha), decide(world, admin, ravi)
    asha.post("/me/deactivate", {"current_password": PASSWORD}, 204)
    ravi.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    assert state(admin, paused) == ("apply", "completed", "suspended")  # pausing the account was no way out
    assert state(admin, leaving) == ("apply", "not_applied", "erased")
    assert notices(db, ravi) == []
    overturn(world.sign_in(asha.id, asha.email), second, paused)
    world.work()
    assert world.user(asha).status == "deactivated"  # as its owner left it


def test_without_person_1s_consumer_nobody_is_told(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    decide(world, admin, asha)
    notifier = [notifications.notifier(world.adapter)]
    register(db, notifier)
    drain(db, notifier)
    assert (world.user(asha).status, notices(db, asha)) == ("active", [])


# --- projects ---------------------------------------------------------------------------------------------------------


def decide_project(world: World, admin: Person, project_id: str, action: str) -> str:
    body = {"target_type": "project", "target_id": project_id, "reason_code": "malware", "details": "Bad."}
    world.person(f"reporter-{uuid4().hex[:8]}").post("/reports", body, 201)
    case = next(c["case_id"] for c in admin.get("/moderation/cases") if c["target_id"] == project_id)
    admin.post(f"/moderation/cases/{case}/assign")
    decided = {"action": action, "reason_code": "malware", "note": "Seen"}
    found: str = admin.post(f"/moderation/cases/{case}/decision", decided, 201)["decision"]["decision_id"]
    return found


def project_status(owner: Person, project_id: str) -> str:
    found: str = owner.get(f"/projects/{project_id}")["status"]
    return found


def test_project_decisions_are_carried_out_then_announced_and_reversed(world: World, db: Engine) -> None:
    mod, second = world.person("mod", "moderator"), world.person("second", "administrator")
    asha = world.person("asha", developer=True)
    project_id = world.live(asha, mod)
    for action, down in (("suspend_project", "suspended"), ("request_changes", "changes_requested")):
        decision = decide_project(world, mod, project_id, action)
        assert project_status(asha, project_id) == "published"
        told = len(notices(db, asha))
        world.work()
        assert (project_status(asha, project_id), state(second, decision)) == (down, ("apply", "completed", down))
        assert len(notices(db, asha)) > told
        assert world.client.get("/api/v1/catalogue/invoice-kit").status_code == 404
        overturn(asha, second, decision)
        world.work()
        assert state(second, decision) == ("reverse", "completed", "published")
        assert world.client.get("/api/v1/catalogue/invoice-kit").status_code == 200


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (["changes", "first", "later"], ["suspended", "suspended", "published"]),
        (["later", "first", "changes"], ["suspended", "changes_requested", "published"]),
    ],
)
def test_a_project_stays_down_until_every_reason_is_lifted(world: World, order: list[str], expected: list[str]) -> None:
    mod, second = world.person("mod", "moderator"), world.person("second", "administrator")
    asha = world.person("asha", developer=True)
    project_id = world.live(asha, mod)
    changes = decide_project(world, mod, project_id, "request_changes")
    world.work()
    first = decide_project(world, mod, project_id, "suspend_project")
    world.work()
    later = decide_project(world, mod, project_id, "suspend_project")
    world.work()
    seen = []
    for decision in order:
        overturn(asha, second, {"changes": changes, "first": first, "later": later}[decision])
        world.work()
        seen.append(project_status(asha, project_id))
    assert seen == expected


def test_forged_and_repeated_project_events(world: World, db: Engine) -> None:
    mod = world.person("mod", "moderator")
    asha = world.person("asha", developer=True)
    project_id, other = world.live(asha, mod), world.live(asha, mod, "Other Kit")
    decision = decide_project(world, mod, project_id, "suspend_project")
    world.work()
    fields = {"decision_id": decision, "case_id": uuid4(), "target_type": "project"}
    real = {**fields, "target_id": project_id, "action": "suspend_project", "reason_code": "malware"}
    forged = [
        real | {"target_id": other},
        real | {"decision_id": uuid4(), "target_id": other},
        real | {"action": "request_changes"},
    ]
    told = len(notices(db, asha))
    publish(db, "moderation.case_decided", ModerationDecided.model_validate(real))
    for values in forged:
        publish(db, "moderation.case_decided", ModerationDecided.model_validate(values))
    drain(db, world._consumers)
    assert project_status(asha, other) == "published"
    assert sorted(s for s, _ in deliveries(db)) == ["dead"] * 3 + ["done"] * 2
    assert len(notices(db, asha)) == told


def test_an_appeal_does_not_undo_what_the_owner_did_since(world: World) -> None:
    mod, second = world.person("mod", "moderator"), world.person("second", "administrator")
    asha = world.person("asha", developer=True)
    project_id = world.live(asha, mod)
    decision = decide_project(world, mod, project_id, "request_changes")
    world.work()
    asha.post(f"/projects/{project_id}/archive")
    asha.post(f"/projects/{project_id}/restore")
    overturn(asha, second, decision)
    world.work()
    assert project_status(asha, project_id) == "draft"


def test_drafts_cannot_be_probed_by_reporting_them(world: World) -> None:
    asha, visitor = world.person("asha", developer=True), world.person("visitor")
    body = {"target_type": "project", "target_id": world.draft(asha), "reason_code": "abuse", "details": "?"}
    unknown = visitor.post("/reports", body | {"target_id": str(uuid4())}, 404)
    assert visitor.post("/reports", body, 404)["detail"] == unknown["detail"]
