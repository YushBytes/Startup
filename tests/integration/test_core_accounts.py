import base64
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx2
import pytest
from common_utils.logs import JsonFormatter
from common_utils.web import ProblemError
from core_api import limits
from core_api.api import router
from fastapi.routing import APIRoute
from platform_ops.api import router as platform_router
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.core import PASSWORD, Person, World
from tests.unit.test_http_contract import _dependencies

NEW = {"email": "Asha@Example.com", "password": PASSWORD}


def post(world: World, path: str, body: Any, expect: int = 200, **headers: str) -> Any:
    reply = world.client.post(f"/api/v1/auth/{path}", json=body, headers=headers)
    assert reply.status_code == expect, (path, reply.status_code, reply.text)
    return reply.json() if reply.content else None


def test_register_verify_and_become_a_developer(world: World) -> None:
    post(world, "register", NEW, 202)
    token = world.mail.token()
    post(world, "login", NEW, 401)  # not before the address is confirmed
    link = {"token": token, "password": PASSWORD}
    session = post(world, "verify-email", link)["access_token"]
    post(world, "verify-email", link, 400)  # single use

    headers = {"Authorization": f"Bearer {session}"}
    profile = {"username": "asha", "display_name": "Asha"}
    assert world.client.put("/api/v1/me/developer-profile", json=profile, headers=headers).status_code == 200
    me = world.client.get("/api/v1/me", headers=headers).json()
    assert (me["email"], me["email_verified"], me["roles"]) == ("asha@example.com", True, ["customer", "developer"])
    assert world.client.get("/api/v1/developers/asha").json()["verified"] is None


def test_signing_up_does_not_reveal_accounts(world: World) -> None:
    def signs(email: str) -> list[tuple[int, bytes]]:
        body = {"email": email, "password": "a password I just chose"}
        paths = ("register", "login", "forgot-password", "verify-email/resend")
        sent = [{k: v for k, v in body.items() if k == "email" or p in ("register", "login")} for p in paths]
        replies = [world.client.post(f"/api/v1/auth/{p}", json=b) for p, b in zip(paths, sent, strict=True)]
        return [(r.status_code, r.content.split(b'"correlation_id"')[0]) for r in replies]

    asha = world.person("asha")
    assert signs(asha.email.upper()) == signs("nobody@example.com")
    subjects = [m["Subject"] for m in world.mail.messages if m["To"] == asha.email]
    assert subjects == ["You already have an account", "Reset your password"]
    assert world.sign_in(asha.id, asha.email)  # the password did not change


def test_a_stranger_cannot_prepare_an_account_for_someone_else(world: World) -> None:
    victim = "victim@example.com"
    post(world, "register", {"email": victim, "password": "the stranger knows this"}, 202)
    post(world, "verify-email", {"token": world.mail.token(), "password": "the victim's own one"}, 403)
    post(world, "login", {"email": victim, "password": "the stranger knows this"}, 401)

    post(world, "forgot-password", {"email": victim}, 202)
    post(world, "reset-password", {"token": world.mail.token(), "new_password": "the victim's own one"})
    post(world, "login", {"email": victim, "password": "the stranger knows this"}, 401)
    post(world, "login", {"email": victim, "password": "the victim's own one"})


def test_the_same_address_at_once_makes_one_account(world: World, db: Engine) -> None:
    with ThreadPoolExecutor(4) as pool:
        assert set(pool.map(lambda _: post(world, "register", NEW, 202), range(4))) == {None}
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM users")) == 1
        with pytest.raises(IntegrityError, match="ck_users_email_lower"):
            conn.execute(
                text("INSERT INTO users (user_id, email, password_hash) VALUES (:id, 'A@b.c', 'x')"),
                {"id": UUID(int=1)},
            )


def test_expired_links_do_not_work(world: World, db: Engine) -> None:
    asha = world.person("asha")
    post(world, "register", NEW | {"email": "new@example.com"}, 202)
    verify = world.mail.token()
    post(world, "forgot-password", {"email": asha.email}, 202)
    reset = world.mail.token()
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET expires_at = now() - interval '1 second' WHERE purpose <> 'session'"))
    post(world, "verify-email", {"token": verify, "password": PASSWORD}, 400)
    post(world, "reset-password", {"token": reset, "new_password": "another long password"}, 400)


def test_a_link_works_once_even_when_used_twice_at_the_same_moment(world: World) -> None:
    asha = world.person("asha")
    post(world, "forgot-password", {"email": asha.email}, 202)
    token = world.mail.token()

    def reset(n: int) -> int:
        body = {"token": token, "new_password": f"another long password {n}"}
        return world.client.post("/api/v1/auth/reset-password", json=body).status_code

    def change(n: int) -> int:  # locks the same rows from the other side
        body = {"current_password": PASSWORD, "new_password": f"changed long password {n}"}
        return world.client.post("/api/v1/me/password", json=body, headers=asha.headers).status_code

    with ThreadPoolExecutor(6) as pool:
        resets, changes = [pool.submit(reset, n) for n in range(4)], [pool.submit(change, n) for n in range(2)]
        codes = [r.result() for r in resets]
        assert codes.count(200) <= 1
        assert set(codes) <= {200, 400}
        assert {c.result() for c in changes} <= {200, 401, 403}


def test_no_secret_is_stored_published_or_logged(world: World, db: Engine, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    post(world, "register", NEW, 202)
    token = world.mail.token()
    session = post(world, "verify-email", {"token": token, "password": PASSWORD})["access_token"]
    formatter = JsonFormatter("core-api")
    logged = "".join(formatter.format(record) for record in caplog.records)
    assert "/api/v1/auth/verify-email" in logged
    secrets = (token, session, PASSWORD)
    assert not any(secret in logged for secret in (*secrets, "asha@example.com"))
    with db.connect() as conn:
        for table in ("users", "user_tokens", "outbox_events", "audit_log", "rate_limits"):
            dump = str(conn.execute(text(f"SELECT * FROM {table}")).all())  # noqa: S608
            assert not any(secret in dump for secret in secrets), table
            assert table == "users" or "asha@example.com" not in dump


def test_old_password_hashes_are_replaced_at_sign_in(world: World) -> None:
    asha = world.person("asha")
    salt = b"0" * 16
    digest = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=2**14, r=8, p=5)
    world.change_user(asha, password_hash=f"scrypt$16384$8$5${salt.hex()}${digest.hex()}")
    post(world, "login", {"email": asha.email, "password": "wrong password"}, 401)
    world.sign_in(asha.id, asha.email)
    assert str(world.user(asha).password_hash).startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    world.sign_in(asha.id, asha.email)


def test_spaces_in_a_password_count(world: World) -> None:
    asha = world.person("asha")
    post(world, "login", {"email": asha.email, "password": f" {PASSWORD}"}, 401)


def test_attempts_are_limited_per_network(world: World) -> None:
    codes = [
        world.client.post("/api/v1/auth/login", json={"email": f"u{n}@example.com", "password": "guess"})
        for n in range(31)
    ]
    assert [c.status_code for c in codes] == [401] * 30 + [429]
    assert codes[-1].json()["code"] == "too_many_attempts"
    assert 0 < int(codes[-1].headers["Retry-After"]) <= 300


def test_emails_to_one_address_are_limited(world: World) -> None:
    asha = world.person("asha")
    for address in (asha.email, "nobody@example.com"):  # the limit does not reveal accounts either
        codes = [
            world.client.post("/api/v1/auth/forgot-password", json={"email": address}).status_code for _ in range(6)
        ]
        assert codes == [202] * 5 + [429]
    assert len(world.mail.messages) == 5


def test_a_stolen_session_cannot_guess_the_password(world: World) -> None:
    asha = world.person("asha")
    guess = {"current_password": "guess", "new_password": "another long password"}
    for path in ("/me/password", "/me/delete", "/me/deactivate", "/me/password", "/me/delete") * 2:
        asha.post(path, guess if "password" in path else {"current_password": "guess"}, 403)
    asha.post("/me/password", guess, 429)


def test_parallel_attempts_are_all_counted(db: Engine) -> None:
    def attempt(_: int) -> bool:
        try:
            with Session(db) as session, session.begin():
                limits.spend(session, SecretStr("key"), "password", "someone")
        except ProblemError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(40))) == 10
    with db.begin() as conn:
        conn.execute(text("UPDATE rate_limits SET resets_at = now()"))
    assert attempt(0)  # a new window


def test_one_ipv6_network_counts_as_one() -> None:
    assert limits.network("2001:db8::1") == limits.network("2001:db8::ffff:2") != limits.network("2001:db8:0:1::1")
    assert limits.network("::ffff:192.0.2.1") == limits.network("192.0.2.1") == "192.0.2.1"


def test_password_reset_signs_out_everywhere(world: World) -> None:
    asha = world.person("asha")
    post(world, "forgot-password", {"email": asha.email}, 202)
    body = {"token": world.mail.token(), "new_password": "another long password"}
    post(world, "reset-password", body)
    asha.get("/me", expect=401)
    assert world.mail.messages[-1]["Subject"] == "Your password was changed"
    old = {"email": asha.email, "password": PASSWORD}
    assert world.client.post("/api/v1/auth/login", json=old).status_code == 401
    assert world.client.post("/api/v1/auth/login", json=old | {"password": "another long password"}).status_code == 200


def test_logout_and_expiry_end_a_session(world: World, db: Engine) -> None:
    asha = world.person("asha")
    asha.post("/auth/logout", expect=204)
    asha.get("/me", expect=401)
    again = world.sign_in(asha.id, asha.email)
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET expires_at = now() - interval '1 second'"))
    again.get("/me", expect=401)


def test_changing_the_password_ends_other_sessions(world: World) -> None:
    asha = world.person("asha")
    other = world.sign_in(asha.id, asha.email)
    new = asha.post("/me/password", {"current_password": PASSWORD, "new_password": "another long password"})
    asha.get("/me", expect=401)
    other.get("/me", expect=401)
    asha.headers = {"Authorization": f"Bearer {new['access_token']}"}
    asha.get("/me")


def test_changing_the_email_needs_the_password_and_the_new_mailbox(world: World) -> None:
    asha, ravi, admin = world.person("asha"), world.person("ravi"), world.person("admin", "administrator")
    asha.post("/me/email", {"current_password": "wrong", "new_email": "new@example.com"}, 403)
    asha.post("/me/email", {"current_password": PASSWORD, "new_email": ravi.email}, 202)
    assert world.mail.messages[-1]["Subject"] == "You already have an account"  # only its owner learns this

    asha.post("/me/email", {"current_password": PASSWORD, "new_email": "New@example.com"}, 202)
    token = world.mail.token()
    assert asha.get("/me")["email"] == asha.email
    ravi.post("/me/email/confirm", {"token": token}, 400)
    new = asha.post("/me/email/confirm", {"token": token})["access_token"]
    assert (world.mail.messages[-1]["To"], world.mail.messages[-1]["Subject"]) == (
        asha.email,
        "Your email address was changed",
    )
    asha.get("/me", expect=401)
    asha.headers = {"Authorization": f"Bearer {new}"}
    assert asha.get("/me")["email"] == "new@example.com"
    entry = admin.get(f"/admin/audit?target_id={asha.id}")[0]
    assert entry["action"] == "account.email_changed"
    assert "@" not in str(entry)


def test_deactivation_can_be_undone_only_by_the_owner(world: World) -> None:
    asha, admin = world.person("asha", developer=True), world.person("admin", "administrator")
    login = {"email": asha.email, "password": PASSWORD}
    asha.post("/me/deactivate", {"current_password": PASSWORD}, 204)
    asha.get("/me", expect=401)
    assert world.client.get("/api/v1/developers/asha").status_code == 404
    post(world, "login", login | {"password": "wrong password"}, 401)
    assert post(world, "login", login, 403)["code"] == "account_deactivated"
    status = f"/admin/users/{asha.id}/status"
    admin.call("PUT", status, {"status": "active", "reason_code": "cleared"}, 409)
    post(world, "reactivate", login)
    assert world.client.get("/api/v1/developers/asha").status_code == 200

    asha = world.sign_in(asha.id, asha.email)
    asha.post("/me/deactivate", {"current_password": PASSWORD}, 204)
    admin.call("PUT", status, {"status": "suspended", "reason_code": "fraud"}, 204)
    post(world, "reactivate", login)
    assert world.user(asha).status == "suspended"  # closing the account was no way out


def test_staff_sessions_are_short_and_staff_need_a_ready_account(world: World, db: Engine) -> None:
    admin, asha, ravi = world.person("admin", "administrator"), world.person("asha"), world.person("ravi")
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET mfa_at = mfa_at - interval '13 hours'"))
    admin.get("/me", expect=401)
    asha.get("/me")
    admin = world.sign_in(admin.id, admin.email)
    world.change_user(ravi, email_verified_at=None)
    body = {"role": "moderator", "reason": "joins the team"}
    assert admin.call("PUT", f"/admin/users/{ravi.id}/role", body, 409)["code"] == "account_not_ready"


ADMIN_ROUTES = [r for r in [*router.routes, *platform_router.routes] if isinstance(r, APIRoute)]


def test_every_restricted_route_refuses_everyone_else(world: World) -> None:
    people = {"asha": world.person("asha", developer=True), "mod": world.person("mod", "moderator")}
    seen = {"admin": 0, "moderator": 0, "internal": 0, "signed_in": 0}
    for route in ADMIN_ROUTES:
        used = set(_dependencies(route.dependant))
        method = next(iter(route.methods))
        path = re.sub(r"{[a-z]+_id}", str(UUID(int=0)), route.path).replace("{username}", "x").replace("{slug}", "x")

        def status(headers: dict[str, str], method: str = method, path: str = path) -> int:
            return world.client.request(method, path, headers=headers).status_code

        if used & {"_ai_service", "_artifacts_service"}:
            seen["internal"] += 1
            wrong = "artifacts" if "_ai_service" in used else "ai"
            for key in ("", "guess", f"local-only-{wrong}-service-key"):
                assert status(people["mod"].headers | {"X-Service-Key": key}) == 401, path
        elif "_user" in used:
            seen["signed_in"] += 1
            assert status({}) == 401, path
            assert status({"Authorization": "Bearer guess"}) == 401, path
            if used & {"_administrator", "_moderator"}:
                assert status(people["asha"].headers) == 403, path
                seen["moderator"] += 1
            if "_administrator" in used:
                assert status(people["mod"].headers) == 403, path
                seen["admin"] += 1
        else:
            assert not path.startswith(("/api/v1/admin", "/api/v1/internal", "/api/v1/me")), path
    assert all(seen.values()), seen


def test_only_administrators_change_roles_and_never_their_own(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", "moderator")
    body = {"role": "administrator", "reason": "leads the team"}
    asha.call("PUT", f"/admin/users/{asha.id}/role", body, 403)
    admin.call("PUT", f"/admin/users/{admin.id}/role", body, 403)
    admin.call("PUT", f"/admin/users/{asha.id}/role", body, 204)
    asha.get("/me", expect=401)  # new rights need a new sign-in
    assert "administrator" in world.sign_in(asha.id, asha.email).get("/me")["roles"]
    entry = admin.get(f"/admin/audit?target_id={asha.id}")[0]
    assert (entry["action"], entry["details"]) == (
        "account.roles_changed",
        {"from": "moderator", "to": "administrator"},
    )


def test_a_suspended_person_can_only_read_and_appeal(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", "moderator", developer=True)
    admin.call("PUT", f"/admin/users/{asha.id}/status", {"status": "suspended", "reason_code": "spam"}, 204)
    asha.get("/me", expect=401)
    asha = world.sign_in(asha.id, asha.email)
    assert asha.get("/me")["roles"] == ["customer"]
    asha.get("/notifications")
    profile = {"username": "asha", "display_name": "Buy at evil.example"}
    asha.call("PUT", "/me/developer-profile", profile, 403)
    asha.post("/me/deactivate", {"current_password": PASSWORD}, 403)
    assert asha.get("/reports/mine", expect=403)["code"] == "account_suspended"
    admin.call("PUT", f"/admin/users/{asha.id}/status", {"status": "active", "reason_code": "cleared"}, 204)
    asha.call("PUT", "/me/developer-profile", profile)
    assert world.events("user.status_changed") == ["user.status_changed"] * 2


def test_developer_verification_needs_evidence_from_someone_else(world: World, db: Engine) -> None:
    admin, asha = world.person("boss", "administrator", developer=True), world.person("asha", developer=True)
    profile = {"username": "asha", "display_name": "Asha", "portfolio_url": "https://asha.dev"}
    asha.call("PUT", "/me/developer-profile", profile)
    body = {"result": "verified", "method": "domain", "claim": "https://asha.dev", "evidence": "TXT record on asha.dev"}
    admin.post(f"/admin/developers/{admin.id}/verification", body, 403)
    asha.post(f"/admin/developers/{asha.id}/verification", body, 403)
    assert admin.post(f"/admin/developers/{asha.id}/verification", body)["verification"] == "verified"
    with db.connect() as conn:
        assert conn.execute(text("SELECT evidence, decided_by FROM developer_verifications")).one() == (
            body["evidence"],
            admin.id,
        )


class Github:
    """Answers like github.com. The code is accepted only with the verifier that belongs to the challenge."""

    def __init__(self) -> None:
        self.challenge = ""
        self.revoked: list[str] = []
        self.down = False

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/login/oauth/access_token":
            sent = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            digest = hashlib.sha256(sent["code_verifier"].encode()).digest()
            proven = base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
            assert sent["redirect_uri"] == "http://localhost:3000/github/callback"
            good = sent["code"] == "good" and proven
            return httpx2.Response(200, json={"access_token": "gho_secret"} if good else {"error": "bad_code"})
        if request.method == "DELETE":
            assert request.url.path == "/applications/client/grant"
            assert request.headers["Authorization"].startswith("Basic ")
            self.revoked.append(json.loads(request.content)["access_token"])
            return httpx2.Response(503 if self.down else 204)
        return httpx2.Response(200, json={"id": 42, "login": "asha-gh"})

    def start(self, person: Person) -> str:
        query = parse_qs(urlsplit(person.post("/me/github/start")["authorize_url"]).query)
        assert "scope" not in query
        assert query["code_challenge_method"] == ["S256"]
        self.challenge = query["code_challenge"][0]
        return query["state"][0]


def test_github_link_encrypts_the_token_and_only_artifacts_may_read_it(db: Engine) -> None:
    github = Github()
    world = World(db, httpx2.MockTransport(github))
    asha, ravi = world.person("asha"), world.person("ravi")

    ravi.post("/me/github/finish", {"code": "good", "state": github.start(asha)}, 400)  # someone else's state
    assert asha.post("/me/github/finish", {"code": "bad", "state": github.start(asha)}, 400)["code"] == "github_refused"
    state = github.start(asha)
    github.challenge = "a code that was issued for another sign-in"
    asha.post("/me/github/finish", {"code": "good", "state": state}, 400)
    state = github.start(asha)
    asha.post("/me/github/finish", {"code": "good", "state": state}, 204)
    asha.post("/me/github/finish", {"code": "good", "state": state}, 400)  # replay
    assert asha.get("/me")["github_login"] == "asha-gh"
    taken = {"code": "good", "state": github.start(ravi)}
    assert ravi.post("/me/github/finish", taken, 409)["code"] == "github_taken"

    with db.connect() as conn:
        assert "gho_secret" not in str(conn.execute(text("SELECT * FROM github_links")).all())
    url = f"/api/v1/internal/users/{asha.id}/github-token"
    keys = {"local-only-artifacts-service-key": 200, "local-only-ai-service-key": 401, "": 401}
    for key, status in keys.items():
        assert world.client.get(url, headers={"X-Service-Key": key}).status_code == status
    artifacts = {"X-Service-Key": "local-only-artifacts-service-key"}
    world.change_user(asha, status="suspended")
    assert world.client.get(url, headers=artifacts).status_code == 404
    world.change_user(asha, status="active")
    asha.call("DELETE", "/me/github", expect=204)
    assert github.revoked == ["gho_secret"]
    assert world.client.get(url, headers=artifacts).status_code == 404


def test_deleting_an_account_withdraws_github_access_even_if_github_is_down(db: Engine) -> None:
    github = Github()
    github.down = True
    world = World(db, httpx2.MockTransport(github))
    asha = world.person("asha")
    asha.post("/me/github/finish", {"code": "good", "state": github.start(asha)}, 204)
    asha.post("/me/delete", {"current_password": PASSWORD}, 202)
    assert github.revoked == ["gho_secret"]
    world.work()
    assert world.user(asha).status == "erased"


def test_deletion_waits_for_every_module_and_keeps_the_empty_row(world: World, db: Engine) -> None:
    asha = world.person("asha", developer=True)
    asha.post("/me/delete", {"current_password": "wrong"}, 403)
    asha.post("/me/delete", {"current_password": PASSWORD}, 202)
    asha.get("/me", expect=401)
    post(world, "reactivate", {"email": asha.email, "password": PASSWORD}, 401)
    assert world.user(asha).email == asha.email  # nothing is erased before the other modules have finished
    world.work()
    erased = world.user(asha)
    assert (erased.status, erased.email, erased.password_hash) == ("erased", None, None)
    with db.connect() as conn:
        assert conn.scalar(text("SELECT display_name FROM developer_profiles")) == "Deleted developer"
    post(world, "register", {"email": asha.email, "password": PASSWORD}, 202)
    assert world.mail.messages[-1]["Subject"] == "Confirm your email address"  # the address is free again


def test_a_legal_hold_stops_the_erasure(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    hold = admin.post("/admin/legal-holds", {"user_id": str(asha.id), "reason": "case 1"}, 201)
    asha.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    assert world.user(asha).email == asha.email
    admin.post(f"/admin/legal-holds/{hold['hold_id']}/release")
    world.work()
    assert world.user(asha).email is None


@pytest.mark.parametrize(
    "change", [{"password": "short"}, {"email": "not an email"}, {"password": PASSWORD, "role": "administrator"}]
)
def test_bad_registrations_are_refused(world: World, change: dict[str, str]) -> None:
    assert world.client.post("/api/v1/auth/register", json=NEW | change).status_code == 422
