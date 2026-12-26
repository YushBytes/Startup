"""Versions and offers: what is published stays as it was reviewed, and only safe versions can be taken."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from core_api.licences import flags
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from tests.core import PASSWORD, Person, World
from tests.integration.test_core_moderation import overturn, state
from tests.integration.test_core_publishing import listed, page, search

OFFER: dict[str, Any] = {}
CUSTOM = {
    "licence_code": "custom",
    "licence_version": "2026-1",
    "licence_text": "You may use this software in one company. You may not resell it.",
}


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


@pytest.fixture
def mod(world: World) -> Person:
    return world.person("mod", "moderator")


def test_a_version_and_an_offer_go_live_together(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    offer = world.offer(dev, project_id, update_months=12, support="Email, two working days")
    submission = world.submit(dev, project_id, file, offer_ids=[offer["offer_id"]])
    release_id = submission["release_id"]
    path = f"/projects/{project_id}"
    assert dev.call("PATCH", f"{path}/releases/{release_id}", {"notes": "x"}, 409)["code"] == "in_review"
    terms = {"kind": "source_code", "name": "Other", "amount_minor": 0, "currency": "USD", "licence_code": "MIT"}
    dev.call("PUT", f"{path}/offers/{offer['offer_id']}", terms, 409)
    dev.post(f"{path}/offers/{offer['offer_id']}/retire", expect=409)
    seen = mod.get(f"/submissions/{submission['submission_id']}")
    assert (seen["release"]["version_label"], seen["offers"][0]["amount_minor"], seen["flags"]) == ("1.0.0", 1900, [])
    world.review(mod, submission["submission_id"])
    dev.post(f"{path}/publish")

    shown = page(world)
    assert [(r["release_id"], r["is_latest"], r["file"]["sha256"]) for r in shown["releases"]] == [
        (release_id, True, "ab" * 32)
    ]
    assert [(o["offer_id"], o["update_months"]) for o in shown["offers"]] == [(offer["offer_id"], 12)]
    assert "status" not in shown["offers"][0]
    assert world.events("project.status_changed", "release.published")[-2:] == [
        "project.status_changed",
        "release.published",
    ]
    assert dev.call("PATCH", f"{path}/releases/{release_id}", {"notes": "x"}, 409)["code"] == "release_fixed"
    assert dev.call("PUT", f"{path}/offers/{offer['offer_id']}", terms, 409)["code"] == "offer_fixed"


def test_version_labels_are_never_used_again(world: World, dev: Person) -> None:
    project_id = world.draft(dev)
    path = f"/projects/{project_id}/releases"
    first = dev.post(path, {"version_label": "v1.0-RC1"}, 201)
    assert first["version_label"] == "1.0-RC1"
    for same in ("1.0-RC1", "V1.0-rc1"):
        assert dev.post(path, {"version_label": same}, 409)["code"] == "version_exists"
    for bad in ("", "1 0", "../1", "é"):
        dev.post(path, {"version_label": bad}, 422)
    file = world.file(project_id)
    dev.call("PATCH", f"{path}/{first['release_id']}", {"artifact_id": file, "has_components": False})
    assert dev.post(path, {"version_label": "2", "artifact_id": file}, 409)["code"] == "file_in_use"
    other = world.draft(dev, "Other")
    dev.post(f"/projects/{other}/releases", {"version_label": "1", "artifact_id": file}, 404)
    dev.call("PATCH", f"/projects/{other}/releases/{first['release_id']}", {"notes": "x"}, 404)
    dev.post(path, {"version_label": "3", "component_licences": ["MIT"]}, 422)

    def make(_: int) -> int:
        body = {"version_label": "9.9"}
        return world.client.post(f"/api/v1{path}", json=body, headers=dev.headers).status_code

    with ThreadPoolExecutor(5) as pool:
        assert sorted(pool.map(make, range(5))) == [201, 409, 409, 409, 409]


def test_a_submission_needs_a_complete_version(world: World, dev: Person) -> None:
    project_id = world.draft(dev)
    release = dev.post(f"/projects/{project_id}/releases", {"version_label": "1"}, 201)["release_id"]
    detail = world.submit(dev, project_id, None, 422, release_id=release)["detail"]
    assert "no file" in detail
    assert "work by others" in detail
    hosted_type = world.draft(dev, "Service", project_type="saas")
    offer = world.offer(dev, hosted_type)["offer_id"]
    assert "without a version" in world.submit(dev, hosted_type, None, 422, offer_ids=[offer])["detail"]


def test_who_may_change_versions_and_offers(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    path = f"/projects/{project_id}"
    people = {}
    for name, role in (("eddie", "editor"), ("vera", "viewer")):
        people[name] = world.person(name, developer=True)
        invited = dev.post(f"{path}/invitations", {"username": name, "role": role}, 201)
        people[name].post(f"/invitations/{invited['invitation_id']}/accept", expect=204)
    offer = world.offer(dev, project_id)["offer_id"]
    people["eddie"].post(f"{path}/releases", {"version_label": "1"}, 201)
    people["vera"].post(f"{path}/releases", {"version_label": "2"}, 403)
    assert len(people["vera"].get(f"{path}/offers")) == 1
    for person, code in ((people["eddie"], 403), (people["vera"], 403), (mod, 404)):
        world.offer(person, project_id, code)
        person.post(f"{path}/offers/{offer}/retire", expect=code)
        person.post(f"{path}/offers/{offer}/reprice", {"amount_minor": 100, "currency": "USD"}, code)
    mod.get(f"{path}/releases", 404)
    other = world.draft(dev, "Other")
    dev.post(f"/projects/{other}/offers/{offer}/retire", expect=404)


@pytest.mark.parametrize(
    "bad",
    [
        {"amount_minor": -1},
        {"amount_minor": 49},
        {"amount_minor": 19.5},
        {"amount_minor": 10**10},
        {"currency": "usd"},
        {"currency": "JPY"},
        {"licence_code": "Made-Up-1.0"},
        {"licence_code": "custom"},
        {"licence_text": "MIT, but only on Sundays"},
        {"max_users": 5},
        {"billing": "monthly"},
        {"hosted_url": "https://app.example.com"},
        {"kind": "hosted"},
        {"kind": "hosted", "hosted_url": "http://app.example.com"},
        {"status": "active"},
    ],
)
def test_offers_that_make_no_sense_are_refused(world: World, dev: Person, bad: dict[str, Any]) -> None:
    world.offer(dev, world.draft(dev), 422, **bad)


def test_hosted_offers_can_be_prepared_but_not_published(world: World, dev: Person) -> None:
    project_id = world.draft(dev, project_type="saas")
    hosted = {"kind": "hosted", "hosted_url": "https://app.example.com", "billing": "monthly"} | CUSTOM
    offer = world.offer(dev, project_id, **hosted)["offer_id"]
    found = world.submit(dev, project_id, None, 409, offer_ids=[offer])
    assert found["code"] == "hosted_not_available"


def test_a_new_price_is_a_new_offer_with_the_same_terms(world: World, dev: Person, mod: Person) -> None:
    project_id = world.live(dev, mod, offers=[CUSTOM | {"max_users": 5}])
    old = page(world)["offers"][0]
    url = f"/projects/{project_id}/offers"
    dev.post(f"{url}/{old['offer_id']}/reprice", {"amount_minor": 0, "currency": "USD", "licence_text": "All"}, 422)
    dev.post(f"{url}/{old['offer_id']}/reprice", {"amount_minor": 0, "currency": "USD"}, 201)
    new = page(world)["offers"]
    assert len(new) == 1
    changed = {k for k in old if old[k] != new[0][k]}
    assert changed == {"offer_id", "amount_minor"}
    dev.post(f"{url}/{old['offer_id']}/reprice", {"amount_minor": 100, "currency": "USD"}, 409)
    assert listed(world, free=True) == listed(world, distribution="source_code") == ["Invoice Kit"]
    assert listed(world, free=False) == listed(world, distribution="hosted") == []
    world.work()
    hit = world.client.get("/api/v1/search", params={"q": "invoice", "free": True}).json()["items"][0]
    assert hit["distributions"] == ["source_code"]
    dev.post(f"{url}/{new[0]['offer_id']}/retire")
    assert page(world)["offers"] == []
    world.work()
    assert world.client.get("/api/v1/search", params={"q": "invoice", "free": True}).json()["items"] == []


def test_a_new_version_replaces_the_old_one_and_both_stay(world: World, dev: Person, mod: Person) -> None:
    project_id = world.live(dev, mod)
    submission = world.submit(dev, project_id, world.file(project_id))["submission_id"]
    world.review(mod, submission)
    assert len(page(world)["releases"]) == 1
    dev.post(f"/projects/{project_id}/publish")
    shown = page(world)["releases"]
    assert [(r["version_label"], r["is_latest"]) for r in shown] == [("1.1.0", True), ("1.0.0", False)]
    dev.post(f"/projects/{project_id}/releases/{shown[0]['release_id']}/withdraw")
    dev.post(f"/projects/{project_id}/releases/{shown[0]['release_id']}/withdraw", expect=409)
    assert [(r["version_label"], r["is_latest"]) for r in page(world)["releases"]] == [("1.0.0", True)]
    mine = dev.get(f"/projects/{project_id}/releases")
    assert [r["status"] for r in mine] == ["withdrawn", "published"]
    dev.post(f"/projects/{project_id}/releases", {"version_label": "1.1.0"}, 409)


@pytest.mark.parametrize("scan", ["failed", "pending", "error", "unsupported"])
def test_a_later_scan_result_stops_new_customers(world: World, dev: Person, mod: Person, db: Engine, scan: str) -> None:
    project_id = world.live(dev, mod, offers=[OFFER])
    file = page(world)["file"]["artifact_id"]
    world.file(project_id, scan, file)
    shown = page(world)
    assert (shown["offers"], shown["releases"][0]["file"]["scan"]["state"]) == ([], scan)
    assert listed(world, distribution="source_code") == []
    world.file(project_id, scan, file)
    world.file(project_id, "passed", file)
    assert len(page(world)["offers"]) == 1
    with db.connect() as conn:
        query = text("SELECT details->>'to' FROM audit_log WHERE action = 'release.changed' ORDER BY id")
        assert conn.scalars(query).all() == [scan, "passed"]


def test_what_the_developer_declares_is_not_called_tested(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    tested = {
        "system": "Ubuntu 24.04",
        "verdict": "compatible",
        "basis": "tested",
        "checked_at": "2026-12-01T10:00:00Z",
    }
    file = world.file(project_id, compatibility=[tested])
    world.release(dev, project_id, file, declared_systems=["Ubuntu 24.04", "Windows 11"])
    world.review(mod, world.submit(dev, project_id, file)["submission_id"])
    dev.post(f"/projects/{project_id}/publish")
    shown = page(world)["releases"][0]["compatibility"]
    assert [(c["system"], c["verdict"], c["basis"]) for c in shown] == [
        ("Ubuntu 24.04", "compatible", "tested"),
        ("Windows 11", "unknown", "declared"),
    ]


def test_licence_warnings() -> None:
    assert flags(False, [], ["MIT"]) == []
    assert flags(True, ["MIT", "Apache-2.0"], ["custom"]) == []
    assert flags(True, [], ["MIT"]) == ["components_not_listed"]
    assert flags(True, ["Nobody-Knows"], ["MIT"]) == ["unknown_component_licence"]
    assert flags(True, ["GPL-3.0-only"], ["custom"]) == ["copyleft_component"]
    assert flags(True, ["GPL-3.0-only"], ["GPL-3.0-only"]) == []
    assert flags(True, ["LGPL-3.0-only", "x"], ["MIT", "custom"]) == [
        "unknown_component_licence",
        "copyleft_component",
        "mixed_offer_licences",
    ]


def test_a_reviewer_cannot_overlook_a_licence_warning(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    offer = world.offer(dev, project_id, **CUSTOM)["offer_id"]
    world.release(dev, project_id, file, has_components=True, component_licences=["GPL-3.0-only"])
    found = world.submit(dev, project_id, file, offer_ids=[offer])
    assert found["flags"] == ["copyleft_component"]  # the developer sees it too
    url = f"/submissions/{found['submission_id']}"
    mod.post(f"{url}/start-review")
    body = {"decision": "approved", "reason_code": "ok", "evidence": "Asked for the exception in writing"}
    assert mod.post(f"{url}/decision", body, 409)["code"] == "flags_open"
    mod.post(f"{url}/decision", body | {"flags_accepted": ["copyleft_component"]})


def test_an_offer_added_later_is_compared_with_the_published_version(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    world.release(dev, project_id, file, has_components=True, component_licences=["GPL-3.0-only"])
    world.review(mod, world.submit(dev, project_id, file)["submission_id"])
    dev.post(f"/projects/{project_id}/publish")
    offer = world.offer(dev, project_id, **CUSTOM)["offer_id"]
    assert world.submit(dev, project_id, None, offer_ids=[offer])["flags"] == ["copyleft_component"]


def test_moderation_of_a_version(world: World, dev: Person, mod: Person) -> None:
    second = world.person("second", "administrator")
    project_id = world.live(dev, mod, offers=[OFFER])
    release_id = page(world)["releases"][0]["release_id"]

    def decide(action: str) -> str:
        body = {"target_type": "release", "target_id": release_id, "reason_code": "malware", "details": "Bad."}
        world.person(f"reporter-{uuid4().hex[:8]}").post("/reports", body, 201)
        case = next(c["case_id"] for c in mod.get("/moderation/cases") if c["target_id"] == release_id)
        mod.post(f"/moderation/cases/{case}/assign")
        decided = {"action": action, "reason_code": "malware", "note": "Seen"}
        found: str = mod.post(f"/moderation/cases/{case}/decision", decided, 201)["decision"]["decision_id"]
        world.work()
        return found

    changes = decide("request_changes")
    assert state(second, changes) == ("apply", "completed", "withdrawn")
    assert (page(world)["releases"], page(world)["offers"]) == ([], [])
    revoked = decide("revoke_access")
    assert state(second, revoked) == ("apply", "completed", "suspended")
    dev.post(f"/projects/{project_id}/releases/{release_id}/withdraw", expect=409)
    overturn(dev, second, revoked)
    world.work()
    assert state(second, revoked) == ("reverse", "completed", "withdrawn")
    overturn(dev, second, changes)
    world.work()
    assert state(second, changes) == ("reverse", "completed", "published")
    assert len(page(world)["offers"]) == 1
    assert search(world, "invoice") == ["Invoice Kit"]


def test_drafts_of_versions_cannot_be_reported(world: World, dev: Person) -> None:
    project_id = world.draft(dev)
    release = dev.post(f"/projects/{project_id}/releases", {"version_label": "1"}, 201)["release_id"]
    body = {"target_type": "release", "target_id": release, "reason_code": "abuse", "details": "?"}
    world.person("visitor").post("/reports", body, 404)


def test_when_the_owner_leaves_sales_end_and_versions_stay(world: World, dev: Person, mod: Person, db: Engine) -> None:
    world.live(dev, mod, offers=[CUSTOM])
    dev.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    with db.connect() as conn:
        assert tuple(conn.execute(text("SELECT status, licence_text FROM offers")).one()) == ("retired", "")
        kept = conn.execute(text("SELECT status, version_label, artifact_id IS NOT NULL FROM releases")).one()
        assert tuple(kept) == ("published", "1.0.0", True)


def test_the_database_refuses_broken_versions_and_offers(world: World, dev: Person, db: Engine) -> None:
    project_id = world.draft(dev)
    dev.post(f"/projects/{project_id}/releases", {"version_label": "1"}, 201)
    world.offer(dev, project_id)
    for broken in (
        "UPDATE releases SET status = 'published'",
        "UPDATE offers SET amount_minor = -1",
        "UPDATE offers SET currency = 'dollar'",
        "UPDATE offers SET billing = 'monthly'",
        "UPDATE offers SET status = 'active'",
        "INSERT INTO releases (release_id, project_id, version_label) "
        "SELECT gen_random_uuid(), project_id, '1' FROM releases",
    ):
        with pytest.raises(IntegrityError), db.begin() as conn:
            conn.execute(text(broken))
