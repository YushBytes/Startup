"""Developer profiles: what may be written, what strangers see, and what "verified" means."""

from typing import Any

import pytest
from sqlalchemy import Engine, text

from tests.core import PASSWORD, Person, World

SITE = "https://asha.dev/"


def profile(**changes: Any) -> dict[str, Any]:
    return {"username": "asha", "display_name": "Asha", "portfolio_url": SITE} | changes


def save(person: Person, expect: int = 200, **changes: Any) -> Any:
    return person.call("PUT", "/me/developer-profile", profile(**changes), expect)


def public(world: World, username: str = "asha", expect: int = 200) -> Any:
    reply = world.client.get(f"/api/v1/developers/{username}")
    assert reply.status_code == expect, reply.text
    return reply.json()


def verify(admin: Person, person: Person, result: str = "verified", expect: int = 200, claim: str | None = SITE) -> Any:
    body = {"result": result, "method": "domain", "claim": claim, "evidence": "TXT record, seen today"}
    return admin.post(f"/admin/developers/{person.id}/verification", body, expect)


@pytest.mark.parametrize(
    "name", ["ab", "a" * 40, "-asha", "asha-", "as ha", "asha_1", "ash\u0430", "a/b", "admin", "Support"]
)
def test_bad_usernames_are_refused(world: World, name: str) -> None:
    save(world.person("asha"), 422, username=name)


def test_usernames_are_unique_whatever_the_case(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha"), world.person("ravi")
    assert save(asha, username="  Asha ")["username"] == "asha"
    assert save(ravi, 409, username="ASHA")["code"] == "username_taken"
    assert public(world, "ASHA")["username"] == "asha"


@pytest.mark.parametrize(
    "changes",
    [
        {"portfolio_url": "http://asha.dev"},
        {"portfolio_url": "javascript:alert(1)"},
        {"portfolio_url": "https://github.com@evil.example"},
        {"portfolio_url": "https://127.0.0.1/"},
        {"portfolio_url": "https://[::1]/"},
        {"portfolio_url": "https://localhost/"},
        {"portfolio_url": "https://asha.dev:8443/"},
        {"links": ["data:text/html,hi"]},
        {"links": ["https://a.example/"] * 11},
        {"social_links": {"github": "https://evil.example/asha"}},
        {"social_links": {"github": "https://github.com.evil.example/asha"}},
        {"social_links": {"myspace": "https://myspace.com/asha"}},
        {"display_name": "Asha\u202egnp.exe"},
        {"display_name": "   "},
        {"display_name": "Asha\nAdmin"},
        {"headline": "x" * 121},
        {"bio": "x" * 2001},
        {"verification": "verified"},
        {"user_id": "00000000-0000-0000-0000-000000000001"},
    ],
)
def test_unsafe_profile_values_are_refused(world: World, changes: dict[str, Any]) -> None:
    save(world.person("asha"), 422, **changes)


def test_the_public_profile_holds_only_what_the_developer_wrote(world: World) -> None:
    asha = world.person("asha")
    social = {"github": "https://github.com/asha", "x": "https://www.twitter.com/asha"}
    save(asha, headline="Backend engineer", bio="Line one\nनमस्ते", social_links=social, links=["https://blog.example/a"])
    seen = public(world)
    assert set(seen) == {
        "user_id", "username", "display_name", "headline", "bio", "portfolio_url", "social_links", "links", "verified",
    }  # fmt: skip
    assert (seen["social_links"], seen["verified"]) == (social, None)
    assert asha.email not in str(seen)

    save(asha, is_public=False)
    public(world, expect=404)
    assert asha.get("/me")["developer"]["is_public"] is False


def test_only_the_owner_edits_a_profile_and_only_while_active(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    assert world.client.put("/api/v1/me/developer-profile", json=profile()).status_code == 401
    save(asha)
    admin.call("PUT", f"/admin/users/{asha.id}/status", {"status": "suspended", "reason_code": "spam"}, 204)
    public(world, expect=404)
    save(world.sign_in(asha.id, asha.email), 403)
    admin.call("PUT", f"/admin/users/{asha.id}/status", {"status": "active", "reason_code": "cleared"}, 204)
    public(world)
    world.sign_in(asha.id, asha.email).post("/me/deactivate", {"current_password": PASSWORD}, 204)
    public(world, expect=404)
    assert verify(admin, asha, expect=409)["code"] == "account_not_active"


def test_verification_is_a_checked_link_and_ends_when_it_changes(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    save(asha)
    assert verify(admin, asha, claim="https://other.example/", expect=409)["code"] == "claim_not_shown"
    verify(admin, asha, claim=None, expect=422)
    verify(admin, asha)
    seen = public(world)["verified"]
    assert (seen["method"], seen["claim"]) == ("domain", SITE)
    assert set(seen) == {"method", "claim", "decided_at"}  # neither the evidence nor who decided

    save(asha, bio="New text")
    assert public(world)["verified"]
    for change in ({"portfolio_url": "https://evil.example/"}, {"display_name": "Bank"}, {"username": "bank"}):
        save(asha)
        verify(admin, asha)
        assert save(asha, **change)["verification"] == "unverified"
        assert public(world, change.get("username", "asha"))["verified"] is None

    save(asha)
    verify(admin, asha)
    verify(admin, asha, "unverified", claim=None)
    assert public(world)["verified"] is None
    verify(admin, asha, "rejected", claim=None)
    assert "rejected" not in str(public(world))
    assert asha.get("/me")["developer"]["verification"] == "rejected"

    history = admin.get(f"/admin/developers/{asha.id}/verifications")
    assert [h["result"] for h in history[:3]] == ["rejected", "unverified", "verified"]
    assert (history[2]["decided_by"], history[2]["claim"]) == (str(admin.id), SITE)
    entries = [e for e in admin.get(f"/admin/audit?target_id={asha.id}") if e["action"].startswith("developer.")]
    assert {e["actor"] for e in entries} == {str(admin.id), str(asha.id)}
    assert "TXT record" not in str(entries)


def test_only_an_administrator_with_a_second_factor_verifies(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    mod = world.person("mod", "moderator")
    save(asha)
    save(admin, username="boss")
    verify(admin, admin, expect=403)
    for person in (mod, asha):
        verify(person, asha, expect=403)
        person.get(f"/admin/developers/{asha.id}/verifications", expect=403)
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET mfa_at = NULL WHERE user_id = :u"), {"u": admin.id})
    verify(admin, asha, expect=401)
    assert public(world)["verified"] is None


def test_a_username_that_was_given_up_brings_nothing_with_it(world: World) -> None:
    """Whoever takes the name gets the name only: no badge, project, invitation or profile text."""
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    ravi, mina = world.person("ravi"), world.person("mina", developer=True)
    save(asha, bio="Ten years of invoices")
    verify(admin, asha)
    hers = asha.post("/projects", {"title": "Invoice Kit"}, 201)["project_id"]
    his = mina.post("/projects", {"title": "Mina Kit"}, 201)["project_id"]
    invitation = mina.post(f"/projects/{his}/invitations", {"username": "asha", "role": "editor"}, 201)["invitation_id"]
    save(asha, username="asha-new")
    save(ravi, display_name="Someone else", portfolio_url=None)

    seen = public(world)
    assert (seen["user_id"], seen["verified"], seen["bio"]) == (str(ravi.id), None, "")
    ravi.get(f"/projects/{hers}", expect=404)
    ravi.post(f"/invitations/{invitation}/accept", expect=404)
    asha.post(f"/invitations/{invitation}/accept", expect=204)  # it was meant for the person, not the name


def test_nobody_can_pose_as_a_deleted_developer(world: World, db: Engine) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi")
    asha.post("/me/delete", {"current_password": PASSWORD}, 202)
    save(ravi, 409)  # not free while the account is being erased
    world.work()
    with db.connect() as conn:
        placeholder = conn.scalar(text("SELECT username FROM developer_profiles WHERE user_id = :u"), {"u": asha.id})
    assert placeholder == f"deleted-{asha.id}"
    save(ravi, 422, username=placeholder)
    public(world, placeholder, expect=404)
