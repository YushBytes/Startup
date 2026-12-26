"""Who may do what in a project, and that nobody gets in, stays in or moves up without the owner."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID, uuid4

import pytest
from core_api import accounts, projects
from platform_ops.ports import Principal
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.core import PASSWORD, Person, World

ARTIFACTS = {"X-Service-Key": "local-only-artifacts-service-key"}


def project(owner: Person, title: str = "Invoice Kit") -> str:
    found: str = owner.post("/projects", {"title": title}, 201)["project_id"]
    return found


def invite(owner: Person, project_id: str, username: str, role: str = "editor", expect: int = 201) -> Any:
    return owner.post(f"/projects/{project_id}/invitations", {"username": username, "role": role}, expect)


def join(owner: Person, project_id: str, person: Person, username: str, role: str = "editor") -> None:
    invitation = invite(owner, project_id, username, role)["invitation_id"]
    person.post(f"/invitations/{invitation}/accept", expect=204)


def team(person: Person, project_id: str) -> dict[str, str]:
    return {c["username"]: c["role"] for c in person.get(f"/projects/{project_id}/collaborators")}


def suspend(admin: Person, person: Person, status: str = "suspended") -> None:
    admin.call("PUT", f"/admin/users/{person.id}/status", {"status": status, "reason_code": "spam"}, 204)


def test_a_project_needs_a_developer_profile_and_belongs_to_its_creator(world: World) -> None:
    asha, visitor = world.person("asha", developer=True), world.person("visitor")
    assert visitor.post("/projects", {"title": "Nope"}, 403)["code"] == "developer_profile_required"
    asha.post("/projects", {"title": "Mine", "owner_id": str(visitor.id)}, 422)
    project_id = project(asha)
    found = asha.get(f"/projects/{project_id}")
    assert (found["owner_id"], found["your_role"], found["read_only"]) == (str(asha.id), "owner", False)
    assert world.events("project.created") == ["project.created"]
    asha.call("PATCH", f"/projects/{project_id}", {"owner_id": str(visitor.id)}, 422)
    asha.call("PATCH", f"/projects/{project_id}", {"title": "Invoice Kit 2"})
    assert [p["title"] for p in asha.get("/projects")] == ["Invoice Kit 2"]


def test_the_permission_matrix(world: World) -> None:
    owner, admin = world.person("owner", developer=True), world.person("boss", "administrator", developer=True)
    editor, viewer = world.person("editor", developer=True), world.person("viewer", developer=True)
    outsider = world.person("outsider", developer=True)
    project_id = project(owner)
    join(owner, project_id, editor, "editor")
    join(owner, project_id, viewer, "viewer", "viewer")
    invitation = invite(owner, project_id, "outsider")["invitation_id"]
    path = f"/projects/{project_id}"
    everyone = {"owner": owner, "editor": editor, "viewer": viewer, "outsider": outsider, "admin": admin}
    actions: list[tuple[str, str, Any, tuple[int, int, int]]] = [
        ("GET", path, None, (200, 200, 200)),
        ("GET", f"{path}/collaborators", None, (200, 200, 200)),
        ("PATCH", path, {"title": "New name"}, (200, 200, 403)),
        ("GET", f"{path}/invitations", None, (200, 403, 403)),
        ("POST", f"{path}/invitations", {"username": "boss", "role": "viewer"}, (201, 403, 403)),
        ("PUT", f"{path}/collaborators/{viewer.id}", {"role": "editor"}, (204, 403, 403)),
        ("PUT", f"{path}/collaborators/{editor.id}", {"role": "editor"}, (204, 403, 403)),
        ("DELETE", f"{path}/invitations/{invitation}", None, (204, 403, 403)),
    ]
    for method, url, body, (as_owner, as_editor, as_viewer) in actions:
        expected = {"owner": as_owner, "editor": as_editor, "viewer": as_viewer, "outsider": 404, "admin": 404}
        for name in ("admin", "outsider", "viewer", "editor", "owner"):  # the owner last, whose change counts
            everyone[name].call(method, url, body, expected[name])
    editor.call("DELETE", f"{path}/collaborators/{viewer.id}", expect=403)
    outsider.call("DELETE", f"{path}/collaborators/{viewer.id}", expect=404)
    owner.call("DELETE", f"{path}/collaborators/{owner.id}", expect=404)  # an owner cannot leave
    viewer.call("DELETE", f"{path}/collaborators/{viewer.id}", expect=204)  # a collaborator can
    assert team(owner, project_id) == {"editor": "editor"}


def test_identifiers_of_another_project_do_not_work(world: World) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    mina = world.person("mina", developer=True)
    hers, his = project(asha), project(ravi)
    join(asha, hers, mina, "mina")
    invitation = invite(asha, hers, "ravi")["invitation_id"]
    ravi.call("DELETE", f"/projects/{his}/invitations/{invitation}", expect=404)
    ravi.call("DELETE", f"/projects/{his}/collaborators/{mina.id}", expect=404)
    ravi.call("PUT", f"/projects/{his}/collaborators/{mina.id}", {"role": "viewer"}, 404)
    ravi.get(f"/projects/{hers}", expect=404)  # an invitation alone opens nothing
    mina.post(f"/invitations/{invitation}/accept", expect=404)  # meant for someone else
    ravi.get(f"/projects/{uuid4()}", expect=404)
    assert team(asha, hers) == {"mina": "editor"}


def test_invitations(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = project(asha)
    invite(asha, project_id, "nobody", expect=404)
    invite(asha, project_id, "ravi", "owner", expect=422)
    assert invite(asha, project_id, "asha", expect=409)["code"] == "already_owner"
    first = invite(asha, project_id, "RAVI", "viewer")["invitation_id"]
    assert invite(asha, project_id, "ravi", expect=409)["code"] == "already_invited"
    [seen] = ravi.get("/invitations")
    assert (seen["title"], seen["owner_username"], seen["role"]) == ("Invoice Kit", "asha", "viewer")
    ravi.post(f"/invitations/{first}/accept", {"role": "editor"}, 204)  # what they send changes nothing
    assert team(asha, project_id) == {"ravi": "viewer"}
    ravi.post(f"/invitations/{first}/accept", expect=404)  # once
    assert invite(asha, project_id, "ravi", expect=409)["code"] == "already_collaborator"
    asha.call("DELETE", f"/projects/{project_id}/collaborators/{ravi.id}", expect=204)
    ravi.post(f"/invitations/{first}/accept", expect=404)  # no way back in

    second = invite(asha, project_id, "ravi")["invitation_id"]
    ravi.post(f"/invitations/{second}/decline", expect=204)
    ravi.post(f"/invitations/{second}/accept", expect=404)
    third = invite(asha, project_id, "ravi")["invitation_id"]
    asha.call("DELETE", f"/projects/{project_id}/invitations/{third}", expect=204)
    ravi.post(f"/invitations/{third}/accept", expect=404)
    fourth = invite(asha, project_id, "ravi")["invitation_id"]
    with db.begin() as conn:
        conn.execute(text("UPDATE project_invitations SET expires_at = now()"))
    ravi.post(f"/invitations/{fourth}/accept", expect=404)
    assert (ravi.get("/invitations"), asha.get(f"/projects/{project_id}/invitations")) == ([], [])
    invite(asha, project_id, "ravi")  # an expired one is not in the way
    assert team(asha, project_id) == {}


def test_the_team_changes_are_audited_and_announced(world: World, db: Engine) -> None:
    admin = world.person("admin", "administrator")
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = project(asha, "Secret Plan")
    join(asha, project_id, ravi, "ravi")
    asha.call("PUT", f"/projects/{project_id}/collaborators/{ravi.id}", {"role": "viewer"}, 204)
    asha.call("DELETE", f"/projects/{project_id}/collaborators/{ravi.id}", expect=204)
    entries = admin.get(f"/admin/audit?target_id={project_id}")
    assert [e["details"]["change"] for e in reversed(entries)] == ["invited", "accepted", "role", "removed"]
    assert "Secret" not in str(entries) and asha.email not in str(entries)
    assert world.events("project.membership_changed") == ["project.membership_changed"] * 3
    world.work()
    [notice] = ravi.get("/notifications")["items"]
    assert notice["subject"] == "You were invited to a project"
    assert "Secret" not in str(notice)


def test_only_one_of_many_simultaneous_answers_counts(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = project(asha)
    invitation = invite(asha, project_id, "ravi")["invitation_id"]

    def send(person: Person, method: str, path: str) -> int:
        reply = world.client.request(method, f"/api/v1{path}", headers=person.headers)
        return reply.status_code

    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda _: send(ravi, "POST", f"/invitations/{invitation}/accept"), range(6)))
    assert Counter(codes) == {204: 1, 404: 5}
    asha.call("DELETE", f"/projects/{project_id}/collaborators/{ravi.id}", expect=204)

    with ThreadPoolExecutor(6) as pool:  # two invitations at once
        body = {"username": "ravi", "role": "editor"}
        path = f"/api/v1/projects/{project_id}/invitations"
        replies = list(pool.map(lambda _: world.client.post(path, json=body, headers=asha.headers), range(6)))
    assert Counter(r.status_code for r in replies) == {201: 1, 409: 5}

    [invitation] = [r.json()["invitation_id"] for r in replies if r.status_code == 201]
    with ThreadPoolExecutor(2) as pool:  # accepting against withdrawing: one of them wins
        accept = pool.submit(send, ravi, "POST", f"/invitations/{invitation}/accept")
        withdraw = pool.submit(send, asha, "DELETE", f"/projects/{project_id}/invitations/{invitation}")
        outcome = (accept.result(), withdraw.result())
    assert outcome in ((204, 404), (404, 204))
    assert team(asha, project_id) == ({"ravi": "editor"} if outcome[0] == 204 else {})


def test_removal_applies_at_once_everywhere(world: World) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = project(asha)
    join(asha, project_id, ravi, "ravi")
    url = f"/api/v1/internal/projects/{project_id}/access"

    def access(person: Person, headers: dict[str, str] = ARTIFACTS) -> Any:
        return world.client.post(url, headers=person.headers | headers)

    assert access(ravi, {}).status_code == 401  # a person alone
    assert world.client.post(url, headers=ARTIFACTS).status_code == 401  # the service alone
    assert access(ravi, {"X-Service-Key": "local-only-ai-service-key"}).status_code == 401
    found = access(ravi).json()
    assert (found["role"], found["can_edit"], found["owner_id"]) == ("editor", True, str(asha.id))
    asha.call("PUT", f"/projects/{project_id}/collaborators/{ravi.id}", {"role": "viewer"}, 204)
    assert access(ravi).json()["can_edit"] is False
    asha.call("DELETE", f"/projects/{project_id}/collaborators/{ravi.id}", expect=204)
    ravi.get(f"/projects/{project_id}", expect=404)
    ravi.call("PATCH", f"/projects/{project_id}", {"title": "Still here"}, 404)
    assert ravi.get("/projects") == []
    assert access(ravi).status_code == 404


def test_suspended_and_closed_accounts(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", developer=True)
    ravi, mina = world.person("ravi", developer=True), world.person("mina", developer=True)
    project_id = project(asha)
    path = f"/projects/{project_id}"
    join(asha, project_id, ravi, "ravi")
    waiting = invite(asha, project_id, "mina")["invitation_id"]

    suspend(admin, ravi)
    assert world.sign_in(ravi.id, ravi.email).get(path, expect=403)["code"] == "account_suspended"
    suspend(admin, ravi, "active")
    ravi = world.sign_in(ravi.id, ravi.email)
    ravi.call("PATCH", path, {"title": "Back again"})

    suspend(admin, asha)  # the owner: read-only for the team, and nobody new
    assert ravi.get(path)["read_only"] is True
    assert ravi.call("PATCH", path, {"title": "Taken over"}, 409)["code"] == "owner_unavailable"
    headers = ravi.headers | ARTIFACTS
    assert world.client.post(f"/api/v1/internal{path}/access", headers=headers).json()["can_edit"] is False
    assert mina.get("/invitations") == []
    mina.post(f"/invitations/{waiting}/accept", expect=404)
    ravi.call("DELETE", f"{path}/collaborators/{ravi.id}", expect=204)  # leaving is always possible
    suspend(admin, asha, "active")

    asha = world.sign_in(asha.id, asha.email)
    mina.post("/me/deactivate", {"current_password": PASSWORD}, 204)
    asha.call("DELETE", f"{path}/invitations/{waiting}", expect=204)
    invite(asha, project_id, "mina", expect=404)


def delete_account(person: Person, expect: int = 202, **confirm: bool) -> Any:
    return person.post("/me/delete", {"current_password": PASSWORD, **confirm}, expect)


def test_deleting_an_owner_closes_shared_projects_and_keeps_them(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", developer=True)
    ravi, mina = world.person("ravi", developer=True), world.person("mina", developer=True)
    shared, alone = project(asha, "Shared Kit"), project(asha, "Asha Private Plan")
    join(asha, shared, ravi, "ravi")
    waiting = invite(asha, shared, "mina")["invitation_id"]

    assert delete_account(asha, 409)["code"] == "shared_projects"  # never by surprise
    asha.call("PATCH", f"/projects/{shared}", {"title": "Shared Kit 2"})  # and nothing has happened yet
    delete_account(asha, close_shared_projects=True)
    asha.get(f"/projects/{shared}", expect=401)
    assert ravi.call("PATCH", f"/projects/{shared}", {"title": "Mine now"}, 409)["code"] == "owner_unavailable"
    world.work()

    seen = ravi.get(f"/projects/{shared}")
    assert (seen["title"], seen["owner_id"], seen["your_role"]) == ("Shared Kit 2", str(asha.id), "editor")
    assert seen["read_only"] is True and seen["closed_at"]
    assert team(ravi, shared) == {"ravi": "editor"}
    assert ravi.call("PATCH", f"/projects/{shared}", {"title": "Mine now"}, 409)["code"] == "project_closed"
    ravi.post(f"/projects/{shared}/invitations", {"username": "mina", "role": "viewer"}, 403)
    ravi.call("PUT", f"/projects/{shared}/collaborators/{ravi.id}", {"role": "viewer"}, 403)
    reply = world.client.post(f"/api/v1/internal/projects/{shared}/access", headers=ravi.headers | ARTIFACTS)
    assert reply.json()["can_edit"] is False
    mina.post(f"/invitations/{waiting}/accept", expect=404)
    with db.connect() as conn:
        titles = dict(
            conn.execute(text("SELECT project_id::text, title FROM projects WHERE closed_at IS NOT NULL")).all()
        )
        assert titles == {shared: "Shared Kit 2", alone: "Deleted project"}  # nobody else needs the second one
        assert conn.scalar(text("SELECT count(*) FROM project_invitations")) == 0
    entries = admin.get(f"/admin/audit?target_id={shared}")
    assert (entries[0]["details"]["change"], entries[0]["actor"]) == ("closed", "system")

    ravi.call("DELETE", f"/projects/{shared}/collaborators/{ravi.id}", expect=204)
    with db.connect() as conn:  # the last one left, so nobody needs the title any more
        assert set(conn.execute(text("SELECT title FROM projects")).scalars()) == {"Deleted project"}


def test_deleting_a_collaborator_leaves_the_project_alone(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    mina = world.person("mina", developer=True)
    project_id = project(asha)
    join(asha, project_id, ravi, "ravi")
    join(asha, project_id, mina, "mina", "viewer")
    delete_account(ravi)  # owns nothing that is shared, so nothing to confirm
    world.work()
    assert team(asha, project_id) == {"mina": "viewer"}
    found = asha.get(f"/projects/{project_id}")
    assert (found["title"], found["read_only"], found["closed_at"]) == ("Invoice Kit", False, None)

    delete_account(asha, close_shared_projects=True)
    world.work()
    assert mina.get(f"/projects/{project_id}")["title"] == "Invoice Kit"
    delete_account(mina)
    world.work()
    with db.connect() as conn:
        assert conn.execute(text("SELECT title FROM projects")).scalars().all() == ["Deleted project"]
        assert conn.scalar(text("SELECT count(*) FROM project_collaborators")) == 0


def test_a_legal_hold_keeps_the_projects_as_they_are(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", developer=True)
    ravi = world.person("ravi", developer=True)
    project_id = project(asha)
    join(asha, project_id, ravi, "ravi")
    admin.post("/admin/legal-holds", {"user_id": str(asha.id), "reason": "case 1"}, 201)
    delete_account(asha, close_shared_projects=True)
    world.work()
    found = ravi.get(f"/projects/{project_id}")
    assert (found["title"], found["read_only"], found["closed_at"]) == ("Invoice Kit", True, None)


def test_a_deletion_and_a_change_wait_for_each_other(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = UUID(project(asha))
    join(asha, str(project_id), ravi, "ravi")
    editor = Principal(user_id=ravi.id, roles=frozenset())
    path = f"/projects/{project_id}"
    with ThreadPoolExecutor(1) as pool:
        with Session(db) as session, session.begin():  # a change is under way when the owner deletes the account
            projects.rename(session, editor, project_id, projects.ProjectRequest(title="In time"))
            deletion = pool.submit(delete_account, asha, 202, close_shared_projects=True)
            with pytest.raises(TimeoutError):
                deletion.result(1)
        deletion.result(20)
    assert ravi.call("PATCH", path, {"title": "Too late"}, 409)["code"] == "owner_unavailable"
    assert ravi.get(path)["title"] == "In time"


def test_a_change_waits_for_a_deletion_under_way(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    mina = world.person("mina", developer=True)
    project_id = project(asha)
    join(asha, project_id, ravi, "ravi")
    waiting = invite(asha, project_id, "mina")["invitation_id"]
    confirmed = accounts.DeleteAccountRequest(current_password=SecretStr(PASSWORD), close_shared_projects=True)
    with ThreadPoolExecutor(2) as pool:
        with Session(db) as session, session.begin():
            accounts.request_erasure(session, asha.id, confirmed)
            change = pool.submit(ravi.call, "PATCH", f"/projects/{project_id}", {"title": "Too late"}, 409)
            accept = pool.submit(mina.post, f"/invitations/{waiting}/accept", None, 404)
            with pytest.raises(TimeoutError):
                change.result(1)
        assert change.result(20)["code"] == "owner_unavailable"
        accept.result(20)
    assert team(ravi, project_id) == {"ravi": "editor"}


def test_an_invitation_under_way_does_not_outlive_the_invited_account(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = UUID(project(asha))
    owner = Principal(user_id=asha.id, roles=frozenset())
    with ThreadPoolExecutor(1) as pool:
        with Session(db) as session, session.begin():
            projects.invite(session, owner, project_id, projects.InvitationRequest(username="ravi", role="editor"))
            deletion = pool.submit(delete_account, ravi)
            with pytest.raises(TimeoutError):
                deletion.result(1)
        deletion.result(20)
    world.work()
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM project_invitations")) == 0


def test_erasing_two_accounts_while_their_projects_change(world: World, db: Engine) -> None:
    """Both own a project the other works on, which would deadlock if the locks had no fixed order."""
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    mina = world.person("mina", developer=True)
    shared = []
    for owner, other, name in ((asha, ravi, "ravi"), (ravi, asha, "asha")) * 3:
        shared.append(project(owner))
        join(owner, shared[-1], other, name)
        join(owner, shared[-1], mina, "mina")
    delete_account(asha, close_shared_projects=True)
    delete_account(ravi, close_shared_projects=True)
    modules = world.settings.erasure_modules

    def erase(person: Person) -> None:
        for module in modules:
            with Session(db) as session, session.begin():
                accounts.erase(session, person.id, module, modules)

    with ThreadPoolExecutor(8) as pool:
        done = [pool.submit(erase, p) for p in (asha, ravi)]
        done += [pool.submit(mina.call, "DELETE", f"/projects/{p}/collaborators/{mina.id}", None, 204) for p in shared]
        for result in done:
            result.result(30)
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM project_collaborators")) == 0
        assert (
            conn.execute(text("SELECT title, closed_at IS NOT NULL FROM projects")).all()
            == [("Deleted project", True)] * 6
        )


def test_the_database_refuses_broken_teams(world: World, db: Engine) -> None:
    asha, visitor = world.person("asha", developer=True), world.person("visitor")
    ravi = world.person("ravi", developer=True)
    project_id = project(asha)
    join(asha, project_id, ravi, "ravi")
    statements: list[tuple[str, UUID]] = [
        ("INSERT INTO projects (project_id, owner_id, title) VALUES (gen_random_uuid(), :u, 'x')", visitor.id),
        ("INSERT INTO project_collaborators (project_id, user_id, role) VALUES (:p, :u, 'owner')", asha.id),
        ("INSERT INTO project_collaborators (project_id, user_id, role) VALUES (:p, :u, 'viewer')", visitor.id),
        ("INSERT INTO project_collaborators (project_id, user_id, role) VALUES (:p, :u, 'viewer')", ravi.id),
        ("UPDATE developer_profiles SET username = 'RAVI' WHERE user_id = :u", ravi.id),
        ("DELETE FROM projects WHERE owner_id = :u", asha.id),  # never takes a team with it
    ]
    for statement, user_id in statements:
        values = {"u": user_id} | ({"p": project_id} if ":p" in statement else {})
        with pytest.raises(IntegrityError), db.begin() as conn:
            conn.execute(text(statement), values)


def test_invitations_cannot_be_used_to_pester(world: World) -> None:
    asha = world.person("asha", developer=True)
    project_id = project(asha)
    for _ in range(50):
        invite(asha, project_id, "nobody", expect=404)
    invite(asha, project_id, "nobody", expect=429)
