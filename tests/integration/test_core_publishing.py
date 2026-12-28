"""From draft to published: only reviewed text goes live, and nothing else leaks out."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from tests.core import AI, ARTIFACTS, PASSWORD, Person, World


def page(world: World, slug: str = "invoice-kit", expect: int = 200) -> Any:
    reply = world.client.get(f"/api/v1/catalogue/{slug}")
    assert reply.status_code == expect, reply.text
    return reply.json()


def listed(world: World, **query: Any) -> list[str]:
    reply = world.client.get("/api/v1/catalogue", params=query)
    assert reply.status_code == 200, reply.text
    return [p["title"] for p in reply.json()["items"]]


def search(world: World, query: str) -> list[str]:
    world.work()
    return [r["title"] for r in world.client.get("/api/v1/search", params={"q": query}).json()["items"]]


def status(owner: Person, project_id: str) -> str:
    found: str = owner.get(f"/projects/{project_id}")["status"]
    return found


def set_status(admin: Person, project_id: str, to: str) -> None:
    admin.call("PUT", f"/admin/projects/{project_id}/status", {"status": to, "reason_code": "malware"}, 204)


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


@pytest.fixture
def mod(world: World) -> Person:
    return world.person("mod", "moderator")


@pytest.fixture
def admin(world: World) -> Person:
    return world.person("admin", "administrator")


def test_draft_to_published(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    page(world, expect=404)

    first = world.submit(dev, project_id, file)["submission_id"]
    assert dev.call("PATCH", f"/projects/{project_id}", {"title": "Changed"}, 409)["code"] == "in_review"
    dev.post(f"/projects/{project_id}/publish", expect=409)
    assert [s["submission_id"] for s in mod.get("/submissions")] == [first]
    world.review(mod, first, "changes_requested")
    assert dev.get(f"/projects/{project_id}/submissions")[0]["note"] == "Thanks"
    assert "evidence" not in dev.get(f"/projects/{project_id}/submissions")[0]  # only for staff

    dev.call("PATCH", f"/projects/{project_id}", {"summary": "Makes better invoices"})
    second = world.submit(dev, project_id, file)["submission_id"]
    seen = mod.get(f"/submissions/{second}")
    assert (seen["content"]["summary"], seen["live_content"]) == ("Makes better invoices", None)
    assert [e["submission_id"] for e in seen["earlier"]] == [first]
    assert seen["file"]["scan"]["state"] == "passed"
    world.review(mod, second)
    page(world, expect=404)  # an approval alone does not publish
    assert dev.post(f"/projects/{project_id}/publish")["status"] == "published"

    shown = page(world)
    assert (shown["title"], shown["developer_name"], shown["tags"]) == ("Invoice Kit", "Dev", ["pdf", "gst"])
    assert shown["file"]["artifact_id"] == file
    world.work()
    with world.engine.connect() as conn:
        moves = conn.exec_driver_sql(
            "SELECT payload->>'to_status' FROM outbox_events WHERE event_type='project.status_changed' ORDER BY seq"
        )
        assert moves.scalars().all() == [
            *("submitted", "under_review", "changes_requested"),
            *("submitted", "under_review", "approved", "published"),
        ]
        decided = conn.exec_driver_sql(
            "SELECT details->>'decision' FROM audit_log WHERE action='project.decided' ORDER BY id"
        )
        assert decided.scalars().all() == ["changes_requested", "approved"]


def test_the_catalogue_filters_sorts_and_pages(world: World, dev: Person, mod: Person) -> None:
    world.live(dev, mod, "Banana Tool", category="finance", tags=["fruit"])
    world.live(dev, mod, "apple tool", category="games", platforms=["web"])
    world.draft(dev, "Hidden Tool")
    assert listed(world) == ["apple tool", "Banana Tool"]
    assert listed(world, sort="title") == ["apple tool", "Banana Tool"]
    assert listed(world, category="games") == listed(world, platform="web") == ["apple tool"]
    assert listed(world, tag="fruit") == ["Banana Tool"]
    assert listed(world, developer="nobody-here") == []
    assert listed(world, page_size=1, page=2) == ["Banana Tool"]
    for bad in ({"sort": "owner_id"}, {"page_size": 101}, {"page": 0}, {"category": "x"}, {"status": "draft"}):
        assert world.client.get("/api/v1/catalogue", params=bad).status_code == 422
    assert "finance" in world.client.get("/api/v1/catalogue/taxonomy").json()["categories"]


def test_a_submission_lists_everything_that_is_missing(world: World, dev: Person) -> None:
    project_id = dev.post("/projects", {"title": "Empty"}, 201)["project_id"]
    detail = world.submit(dev, project_id, None, 422)["detail"]
    for missing in ("summary", "description", "category", "project_type", "no version with a file"):
        assert missing in detail
    world.submit(dev, project_id, None, 422, rights_confirmed=False)
    world.submit(dev, project_id, None, 409, revision=99)
    other = world.draft(dev, "Other")
    foreign = world.release(dev, other, world.file(other))
    for unknown in (str(uuid4()), foreign):
        world.submit(dev, project_id, None, 404, release_id=unknown)


@pytest.mark.parametrize("scan", ["pending", "failed", "error", "unsupported"])
def test_only_a_passed_scan_is_good_enough(world: World, dev: Person, mod: Person, scan: str) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id, scan)
    assert f"is {scan}" in world.submit(dev, project_id, file, 422)["detail"]
    # The result can also change while the project is reviewed, and after the approval.
    world.file(project_id, "passed", file)
    submission = world.submit(dev, project_id, file)["submission_id"]
    mod.post(f"/submissions/{submission}/start-review")
    world.file(project_id, scan, file)
    decision = {"decision": "approved", "reason_code": "ok", "evidence": "Read it"}
    assert mod.post(f"/submissions/{submission}/decision", decision, 409)["code"] == "check_failed"
    world.file(project_id, "passed", file)
    mod.post(f"/submissions/{submission}/decision", decision)
    world.file(project_id, scan, file)
    assert dev.post(f"/projects/{project_id}/publish", expect=409)["code"] == "check_failed"
    page(world, expect=404)


def test_a_hosted_service_needs_no_file_but_an_attached_one_must_be_clean(world: World, dev: Person) -> None:
    project_id = world.draft(dev, project_type="saas")
    world.submit(dev, project_id, world.file(project_id, "failed"), 422)
    world.submit(dev, project_id, None)


def test_reports_about_files(world: World, dev: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    url, now = f"/projects/{project_id}/files/{file}", datetime.now(UTC)
    scan = {"state": "failed", "tool": "scanner 1", "checked_at": now.isoformat(), "findings": {"critical": 2}}
    body = {"sha256": "ab" * 32, "reported_at": (now - timedelta(hours=1)).isoformat(), "scan": scan}
    assert world.service("PUT", url, ARTIFACTS, body)["scan"]["state"] == "passed"  # an older report changes nothing
    world.service("PUT", url, ARTIFACTS, body | {"sha256": "cd" * 32}, 409)
    world.service("PUT", url, ARTIFACTS, body | {"reported_at": (now + timedelta(days=1)).isoformat()}, 422)
    world.service("PUT", url, ARTIFACTS, body | {"scan": {"state": "passed"}}, 422)  # by which tool, and when?
    claim = {"system": "Ubuntu 24.04", "verdict": "compatible", "basis": "declared"}
    world.service("PUT", url, ARTIFACTS, body | {"compatibility": [claim]}, 422)
    world.service("PUT", f"/projects/{world.draft(dev, 'Other')}/files/{file}", ARTIFACTS, body, 409)
    world.service("PUT", f"/projects/{uuid4()}/files/{uuid4()}", ARTIFACTS, body, 404)
    for key in ({}, AI, {"X-Service-Key": "wrong"}):
        world.service("PUT", url, key, body, 401)
    assert [f["artifact_id"] for f in dev.get(f"/projects/{project_id}/files")] == [file]
    world.person("other").get(f"/projects/{project_id}/files", 404)


def test_rejection_is_final_and_archiving_is_no_way_around_it(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    world.review(mod, world.submit(dev, project_id, file)["submission_id"], "rejected")
    world.submit(dev, project_id, file, 409)
    dev.call("PATCH", f"/projects/{project_id}", {"summary": "Sneaky"}, 409)
    dev.post(f"/projects/{project_id}/archive")
    assert dev.post(f"/projects/{project_id}/restore")["status"] == "rejected"


def test_who_may_review(world: World, mod: Person, admin: Person) -> None:
    owner = world.person("owner", "moderator", developer=True)
    helper = world.person("helper", "moderator", developer=True)
    project_id = world.draft(owner)
    submission = world.submit(owner, project_id, world.file(project_id))["submission_id"]
    invited = owner.post(f"/projects/{project_id}/invitations", {"username": "helper", "role": "viewer"}, 201)
    helper.post(f"/invitations/{invited['invitation_id']}/accept", expect=204)
    decision = {"decision": "approved", "reason_code": "ok", "evidence": "Read it"}
    assert [s["submission_id"] for s in mod.get("/submissions")] == [submission]
    for person in (owner, helper):
        assert person.get("/submissions") == []
        person.get(f"/submissions/{submission}", 403)
        assert person.post(f"/submissions/{submission}/start-review", expect=403)["code"] == "conflict_of_interest"
    world.person("visitor").get("/submissions", 403)
    mod.post(f"/submissions/{submission}/decision", decision, 409)  # nobody has started reading it
    mod.post(f"/submissions/{submission}/start-review")
    mod.post(f"/submissions/{submission}/start-review", expect=409)
    colleague = world.person("colleague", "moderator")
    assert colleague.post(f"/submissions/{submission}/decision", decision, 409)["code"] == "not_assigned"
    mod.post(f"/submissions/{submission}/decision", {"decision": "approved", "reason_code": "ok"}, 422)
    admin.post(f"/submissions/{submission}/decision", decision)  # may take over from someone who is away


def test_an_approval_does_not_outlive_the_submission(world: World, dev: Person, mod: Person) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    world.review(mod, world.submit(dev, project_id, file)["submission_id"])
    dev.post(f"/projects/{project_id}/withdraw")
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Free Money"})
    assert dev.post(f"/projects/{project_id}/publish", expect=409)["code"] == "not_approved"
    submission = world.submit(dev, project_id, file)["submission_id"]
    dev.post(f"/projects/{project_id}/withdraw")
    mod.post(f"/submissions/{submission}/start-review", expect=409)


def test_edits_to_a_live_project_wait_for_review(world: World, dev: Person, mod: Person) -> None:
    project_id = world.live(dev, mod)
    file = page(world)["file"]["artifact_id"]
    assert world.submit(dev, project_id, None, 422)["code"] == "nothing_to_review"
    assert world.submit(dev, project_id, file, 409)["code"] == "release_fixed"
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Free Money"})
    assert page(world)["title"] == "Invoice Kit"
    assert search(world, "free") == []
    world.review(mod, world.submit(dev, project_id, None)["submission_id"], "rejected")
    assert (page(world)["title"], status(dev, project_id)) == ("Invoice Kit", "published")

    assert dev.call("DELETE", f"/projects/{project_id}/pending-changes")["pending_changes"] == {}
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Invoice Kit Pro"})
    newer = world.file(project_id)
    submission = world.submit(dev, project_id, newer)["submission_id"]
    assert mod.get(f"/submissions/{submission}")["live_content"]["title"] == "Invoice Kit"
    world.review(mod, submission)
    assert (page(world)["title"], page(world)["file"]["artifact_id"]) == ("Invoice Kit", file)
    dev.post(f"/projects/{project_id}/publish")
    assert (page(world)["title"], page(world)["file"]["artifact_id"]) == ("Invoice Kit Pro", newer)
    assert search(world, "pro") == ["Invoice Kit Pro"]
    assert dev.call("PATCH", f"/projects/{project_id}", {"slug": "elsewhere"}, 409)["code"] == "slug_fixed"


def test_settings_of_the_owner(world: World, dev: Person) -> None:
    editor = world.person("eddie", developer=True)
    project_id = world.draft(dev)
    invited = dev.post(f"/projects/{project_id}/invitations", {"username": "eddie", "role": "editor"}, 201)
    editor.post(f"/invitations/{invited['invitation_id']}/accept", expect=204)
    path = f"/projects/{project_id}"
    editor.call("PATCH", path, {"summary": "By the editor"})
    for body in ({"visibility": "unlisted"}, {"slug": "other-name"}, {"ai_allowed": True}):
        editor.call("PATCH", path, body, 403)
    for step in ("withdraw", "publish", "archive", "restore"):
        editor.post(f"{path}/{step}", expect=403)
    world.submit(editor, project_id, world.file(project_id), 403)
    dev.call("PATCH", path, {"slug": "Kit"})
    assert dev.post("/projects", {"title": "Another"}, 201)["slug"] == "another"
    taken = dev.get("/projects")[0]["project_id"]
    for project in dev.get("/projects"):
        if project["slug"] == "another":
            taken = project["project_id"]
    assert dev.call("PATCH", f"/projects/{taken}", {"slug": "kit"}, 409)["code"] == "slug_taken"
    for bad in ("taxonomy", "deleted-1", "a b", "-x-", "../x"):
        dev.call("PATCH", path, {"slug": bad}, 422)
    for change in ({"status": "published"}, {"published_at": None}, {"title": None}, {"tags": ["<b>"]}):
        dev.call("PATCH", path, change, 422)


def test_the_same_title_gets_its_own_address(world: World, dev: Person) -> None:
    with ThreadPoolExecutor(6) as pool:
        slugs = {p["slug"] for p in pool.map(lambda _: dev.post("/projects", {"title": "Invoice Kit"}, 201), range(6))}
    assert len(slugs) == 6
    assert "invoice-kit" in slugs
    assert dev.post("/projects", {"title": "Taxonomy"}, 201)["slug"].startswith("p-")
    assert dev.post("/projects", {"title": "চালান"}, 201)["slug"].startswith("project")


def test_unlisted_projects_open_only_by_link(world: World, dev: Person, mod: Person) -> None:
    project_id = world.live(dev, mod, visibility="unlisted")
    page(world)
    assert listed(world) == search(world, "invoice") == []
    dev.call("PATCH", f"/projects/{project_id}", {"visibility": "public"})
    assert listed(world) == search(world, "invoice") == ["Invoice Kit"]
    dev.call("PATCH", f"/projects/{project_id}", {"visibility": "unlisted"})
    assert search(world, "invoice") == []


def test_search_follows_the_developer_and_the_project(world: World, dev: Person, mod: Person, admin: Person) -> None:
    project_id = world.live(dev, mod)
    assert search(world, "invoice") == ["Invoice Kit"]
    dev.call("PUT", "/me/developer-profile", {"username": "dev", "display_name": "Quokka Labs"})
    assert search(world, "quokka") == ["Invoice Kit"]
    admin.call("PUT", f"/admin/users/{dev.id}/status", {"status": "suspended", "reason_code": "fraud"}, 204)
    assert search(world, "invoice") == listed(world) == []
    page(world, expect=404)
    admin.call("PUT", f"/admin/users/{dev.id}/status", {"status": "active", "reason_code": "cleared"}, 204)
    assert search(world, "invoice") == ["Invoice Kit"]
    dev = world.sign_in(dev.id, dev.email)
    dev.post(f"/projects/{project_id}/archive")
    assert search(world, "invoice") == listed(world) == []
    page(world, expect=404)
    assert dev.post(f"/projects/{project_id}/restore")["status"] == "draft"
    page(world, expect=404)


def test_unreviewed_text_cannot_go_live_through_a_reinstatement(
    world: World, dev: Person, mod: Person, admin: Person
) -> None:
    project_id = world.live(dev, mod)
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Free Money"})
    submission = world.submit(dev, project_id, world.file(project_id))["submission_id"]
    set_status(admin, project_id, "suspended")
    page(world, expect=404)
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Other"}, 409)
    dev.post(f"/projects/{project_id}/archive", expect=409)
    mod.post(f"/submissions/{submission}/start-review", expect=409)
    set_status(admin, project_id, "reinstated")
    assert page(world)["title"] == "Invoice Kit"


def test_an_owner_who_leaves_takes_the_project_offline_and_keeps_its_history(
    world: World, dev: Person, mod: Person, db: Engine
) -> None:
    project_id = world.live(dev, mod)
    dev.call("PATCH", f"/projects/{project_id}", {"title": "Next"})
    submission = world.submit(dev, project_id, world.file(project_id))["submission_id"]
    assert search(world, "invoice") == ["Invoice Kit"]
    dev.post("/me/delete", {"current_password": PASSWORD}, 202)
    assert search(world, "invoice") == listed(world) == []
    page(world, expect=404)
    mod.post(f"/submissions/{submission}/start-review", expect=409)
    with db.connect() as conn:
        found = conn.execute(text("SELECT status, title, summary, pending_changes FROM projects")).one()
        assert tuple(found) == ("archived", "Deleted project", "", {})
        kept = conn.execute(text("SELECT number, status, content FROM submissions ORDER BY number")).all()
        assert [tuple(r) for r in kept] == [(1, "published", {}), (2, "withdrawn", {})]


# --- races ------------------------------------------------------------------------------------------------------------


def at_once(world: World, person: Person, calls: list[tuple[str, Any]]) -> Counter[int]:
    def send(call: tuple[str, Any]) -> int:
        return world.client.post(f"/api/v1{call[0]}", json=call[1], headers=person.headers).status_code

    with ThreadPoolExecutor(len(calls)) as pool:
        return Counter(pool.map(send, calls))


def test_simultaneous_steps_count_once(world: World, dev: Person, mod: Person, db: Engine) -> None:
    project_id = world.draft(dev)
    file = world.file(project_id)
    body = {
        "revision": dev.get(f"/projects/{project_id}")["revision"],
        "release_id": world.release(dev, project_id, file),
        "rights_confirmed": True,
        "claims_confirmed": True,
    }
    assert at_once(world, dev, [(f"/projects/{project_id}/submissions", body)] * 5) == {201: 1, 409: 4}
    submission = dev.get(f"/projects/{project_id}/submissions")[0]["submission_id"]
    assert at_once(world, mod, [(f"/submissions/{submission}/start-review", None)] * 5) == {200: 1, 409: 4}
    decisions = [{"decision": d, "reason_code": "x", "evidence": "y"} for d in ("approved", "rejected")] * 3
    assert at_once(world, mod, [(f"/submissions/{submission}/decision", d) for d in decisions]) == {200: 1, 409: 5}
    if dev.get(f"/projects/{project_id}/submissions")[0]["status"] == "approved":
        assert at_once(world, dev, [(f"/projects/{project_id}/publish", None)] * 5) == {200: 1, 409: 4}
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM audit_log WHERE action = 'project.decided'")) == 1


def test_a_withdrawal_and_an_approval_never_both_win(world: World, dev: Person, mod: Person) -> None:
    for n in range(4):
        project_id = world.draft(dev, f"Race {n}")
        submission = world.submit(dev, project_id, world.file(project_id))["submission_id"]
        mod.post(f"/submissions/{submission}/start-review")
        decision = {"decision": "approved", "reason_code": "x", "evidence": "y"}
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(at_once, world, dev, [(f"/projects/{project_id}/withdraw", None)])
            second = pool.submit(at_once, world, mod, [(f"/submissions/{submission}/decision", decision)])
            first.result(30), second.result(30)
        assert status(dev, project_id) == "draft"  # an approved submission can still be withdrawn
        dev.post(f"/projects/{project_id}/publish", expect=409)


# --- suggestions by AI ------------------------------------------------------------------------------------------------


def proposal(field: str, value: Any) -> dict[str, Any]:
    return {"field": field, "value": value, "confidence": 0.9, "evidence": ["README.md"]}


def test_ai_proposals_reach_the_project_only_when_accepted(world: World, dev: Person) -> None:
    project_id = world.draft(dev)
    path, url = f"/projects/{project_id}", f"/projects/{project_id}/analysis"
    world.service("GET", url, AI, expect=403)  # the owner has not allowed it
    dev.call("PATCH", path, {"ai_allowed": True})
    world.service("GET", url, ARTIFACTS, expect=401)
    revision = world.service("GET", url, AI)["revision"]
    run = {
        "run_id": str(uuid4()),
        "revision": revision,
        "source": "model-x prompt-3",
        "proposals": [proposal("title", "Smart Invoices"), proposal("tags", ["PDF", "gst"]), proposal("summary", "Hm")],
        "questions": [{"text": "Which Python versions work?", "required": True}],
    }
    invalid = world.service("POST", url, AI, run | {"proposals": [proposal("category", "not one")]}, 422)
    assert invalid["code"] == "invalid_value"
    world.service("POST", url, AI, run | {"proposals": [proposal("status", "published")]}, 422)
    world.service("POST", url, AI, run | {"proposals": [proposal("title", "x") | {"evidence": []}]}, 422)
    world.service("POST", url, AI, run)
    again = world.service("POST", url, AI, run)  # a retry changes nothing
    assert len(again["proposals"]) == 3
    assert dev.get(path)["title"] == "Invoice Kit"

    detail = world.submit(dev, project_id, world.file(project_id), 422)["detail"]
    assert "AI proposals" in detail
    assert "required questions" in detail

    ids = {p["field"]: p["proposal_id"] for p in again["proposals"]}
    dev.post(f"{path}/proposals/{ids['title']}/decision", {"accept": True})
    dev.post(f"{path}/proposals/{ids['title']}/decision", {"accept": False}, 409)
    dev.post(f"{path}/proposals/{ids['tags']}/decision", {"accept": True, "value": ["invoices"]})
    dev.post(f"{path}/proposals/{ids['summary']}/decision", {"accept": False})
    found = dev.get(path)
    assert (found["title"], found["tags"], found["summary"]) == ("Smart Invoices", ["invoices"], "Makes invoices")
    question = again["questions"][0]["question_id"]
    dev.post(f"{path}/questions/{question}/answer", {"answer": "3.12 and 3.13"})
    assert world.service("GET", url, AI)["questions"][0]["answer"] == "3.12 and 3.13"
    assert dev.get(f"{path}/suggestions")["proposals"] == []

    submission = world.submit(dev, project_id, world.file(project_id))["submission_id"]
    seen = world.person("mod", "moderator").get(f"/submissions/{submission}")
    assert {p["field"] for p in seen["from_ai"]} == {"title", "tags"}
    assert seen["answers"][0]["answer"] == "3.12 and 3.13"


def test_the_team_can_ask_for_an_analysis(world: World, dev: Person, db: Engine) -> None:
    project_id = world.draft(dev)
    url = f"/projects/{project_id}/analysis"
    assert dev.post(url, expect=403)["code"] == "ai_not_allowed"
    dev.call("PATCH", f"/projects/{project_id}", {"ai_allowed": True})
    world.person("eve").post(url, expect=404)
    for _ in range(20):
        dev.post(url, expect=202)
    dev.post(url, expect=429)
    with db.connect() as conn:
        asked = conn.scalar(text("SELECT count(*) FROM outbox_events WHERE event_type = 'analysis.requested'"))
    assert asked == 20


def test_stale_ai_results_are_refused_or_superseded(world: World, dev: Person) -> None:
    project_id = world.draft(dev, ai_allowed=True)
    path, url = f"/projects/{project_id}", f"/projects/{project_id}/analysis"
    old = dev.get(path)["revision"]
    dev.call("PATCH", path, {"summary": "Mine"})
    run = {"run_id": str(uuid4()), "revision": old, "source": "x", "proposals": [proposal("summary", "Theirs")]}
    assert world.service("POST", url, AI, run, 409)["code"] == "stale_analysis"
    found = world.service("POST", url, AI, run | {"revision": old + 1})["proposals"][0]
    dev.call("PATCH", path, {"summary": "Mine again"})
    decide = f"{path}/proposals/{found['proposal_id']}/decision"
    assert dev.post(decide, {"accept": True}, 409)["code"] == "already_decided"
    failed = {"run_id": str(uuid4()), "revision": old + 2, "source": "x", "outcome": "failed"}
    world.service("POST", url, AI, failed | {"proposals": [proposal("title", "Abc")]}, 422)
    assert world.service("POST", url, AI, failed)["last_run"]["outcome"] == "failed"
    other = world.draft(dev, "Other", ai_allowed=True)
    world.service("POST", f"/projects/{other}/analysis", AI, failed, 409)
    dev.post(f"/projects/{other}/proposals/{found['proposal_id']}/decision", {"accept": True}, 404)


def test_the_database_refuses_impossible_projects(world: World, dev: Person, db: Engine) -> None:
    project_id = world.draft(dev)
    world.submit(dev, project_id, world.file(project_id))
    for broken in (
        "UPDATE projects SET status = 'published'",
        "UPDATE projects SET status = 'nonsense'",
        "UPDATE projects SET closed_at = now()",
        "UPDATE artifact_reports SET sha256 = 'short'",
        "INSERT INTO submissions (submission_id, project_id, number, content, submitted_by) "
        "SELECT gen_random_uuid(), project_id, 2, '{}', submitted_by FROM submissions",
        "DELETE FROM projects",
    ):
        with pytest.raises(IntegrityError), db.begin() as conn:
            conn.execute(text(broken))
