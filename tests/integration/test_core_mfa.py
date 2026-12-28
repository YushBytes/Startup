"""Two-factor sign-in, and the ways around it that must not work."""

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from common_utils.logs import JsonFormatter
from core_api import cli
from cryptography.fernet import Fernet
from pyotp import TOTP
from sqlalchemy import Engine, text

from tests.core import PASSWORD, Person, World

CONFIRM = {"current_password": PASSWORD}


def auth(world: World, path: str, body: Any, expect: int = 200) -> Any:
    reply = world.client.post(f"/api/v1/auth/{path}", json=body)
    assert reply.status_code == expect, (path, reply.status_code, reply.text)
    return reply.json() if reply.content else None


def challenge(world: World, person: Person, password: str = PASSWORD) -> str:
    found = auth(world, "login", {"email": person.email, "password": password})
    assert set(found) == {"mfa_required", "challenge", "expires_in"}  # no session yet
    token: str = found["challenge"]
    return token


def enroll(world: World, person: Person) -> tuple[str, list[str]]:
    """Turn it on through the API. Returns the secret and the recovery codes, and renews the session."""
    start = person.post("/me/mfa/start", CONFIRM)
    done = person.post("/me/mfa/confirm", {"token": start["token"], "code": TOTP(start["secret"]).now()})
    person.headers = {"Authorization": f"Bearer {done['access_token']}"}
    return start["secret"], done["recovery_codes"]


def reset_password(world: World, person: Person, password: str) -> Any:
    auth(world, "forgot-password", {"email": person.email}, 202)
    return auth(world, "reset-password", {"token": world.mail.token(), "new_password": password})


# --- enrollment and sign-in -------------------------------------------------------------------------------------------


def test_enrollment_needs_the_password_and_a_code_and_ends_other_sessions(world: World) -> None:
    asha = world.person("asha")
    other = world.sign_in(asha.id, asha.email)
    asha.post("/me/mfa/start", {"current_password": "wrong"}, 403)
    start = asha.post("/me/mfa/start", CONFIRM)
    query = parse_qs(urlsplit(start["otpauth_uri"]).query)
    assert (query["secret"], query["issuer"]) == ([start["secret"]], ["Startup"])
    asha.post("/me/mfa/confirm", {"token": start["token"], "code": "000000"}, 403)
    assert asha.get("/me")["mfa"] == {"enabled": False, "recovery_codes_left": 0}  # nothing changed yet
    other.post("/me/mfa/start", CONFIRM)  # a new start replaces the old one
    asha.post("/me/mfa/confirm", {"token": start["token"], "code": TOTP(start["secret"]).now()}, 400)

    secret, codes = enroll(world, asha)
    assert len(set(codes)) == 10
    assert asha.get("/me")["mfa"] == {"enabled": True, "recovery_codes_left": 10}
    other.get("/me", expect=401)
    assert world.mail.messages[-1]["Subject"] == "Your two-factor sign-in was changed"

    body = {"challenge": challenge(world, asha), "code": "000000"}
    assert auth(world, "mfa", body, 403)["code"] == "wrong_code"
    session = auth(world, "mfa", body | {"code": world.code(asha.id, secret)})  # a typo does not end the sign-in
    Person(world, asha.id, asha.email, session["access_token"]).get("/me")


def test_someone_elses_enrollment_cannot_be_confirmed(world: World) -> None:
    asha, ravi = world.person("asha"), world.person("ravi")
    start = asha.post("/me/mfa/start", CONFIRM)
    ravi.post("/me/mfa/confirm", {"token": start["token"], "code": TOTP(start["secret"]).now()}, 400)
    assert not ravi.get("/me")["mfa"]["enabled"]


def test_secrets_and_codes_are_not_readable_in_the_database_or_the_logs(
    world: World, db: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    asha = world.person("asha")
    start = asha.post("/me/mfa/start", CONFIRM)
    with db.connect() as conn:
        pending = str(conn.execute(text("SELECT * FROM user_tokens")).all())
    done = asha.post("/me/mfa/confirm", {"token": start["token"], "code": TOTP(start["secret"]).now()})
    code = done["recovery_codes"][0]
    with db.connect() as conn:
        tables = ("mfa_factors", "mfa_recovery_codes", "user_tokens", "audit_log", "outbox_events")
        stored = "".join(str(conn.execute(text(f"SELECT * FROM {t}")).all()) for t in tables)  # noqa: S608
    logged = "".join(JsonFormatter("core-api").format(record) for record in caplog.records)
    for hidden in (start["secret"], start["token"], code, code.replace("-", "")):
        assert hidden not in pending + stored + logged


def test_an_encryption_key_can_be_replaced(db: Engine) -> None:
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    before = World(db, mfa_encryption_keys=[old])
    asha = before.person("asha")
    secret, codes = enroll(before, asha)
    after = World(db, mfa_encryption_keys=[new, old])
    auth(after, "mfa", {"challenge": challenge(after, asha), "code": after.code(asha.id, secret)})
    lost = World(db, mfa_encryption_keys=[new])
    body = {"challenge": challenge(lost, asha), "code": lost.code(asha.id, secret)}
    assert auth(lost, "mfa", body, 503)["code"] == "mfa_unavailable"
    auth(lost, "mfa", body | {"code": codes[0]})


# --- replay, guessing and expiry --------------------------------------------------------------------------------------


def test_a_code_works_once_even_at_the_same_moment(world: World) -> None:
    asha = world.person("asha")
    secret, _ = enroll(world, asha)
    used_at_enrollment = {"challenge": challenge(world, asha), "code": TOTP(secret).now()}
    auth(world, "mfa", used_at_enrollment, 403)

    challenges = [challenge(world, asha) for _ in range(4)]
    code = world.code(asha.id, secret)

    def enter(token: str) -> int:
        return world.client.post("/api/v1/auth/mfa", json={"challenge": token, "code": code}).status_code

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(enter, challenges)) == [200, 403, 403, 403]


def test_an_earlier_code_is_refused_after_a_later_one(world: World) -> None:
    asha = world.person("asha")
    secret, _ = enroll(world, asha)
    now = TOTP(secret).timecode(time.time())
    first, second = challenge(world, asha), challenge(world, asha)
    world.code(asha.id, secret)
    auth(world, "mfa", {"challenge": first, "code": TOTP(secret).generate_otp(now + 1)})
    auth(world, "mfa", {"challenge": second, "code": TOTP(secret).generate_otp(now)}, 403)


def test_a_challenge_expires_works_once_and_is_not_a_session(world: World, db: Engine) -> None:
    asha = world.person("asha")
    secret, codes = enroll(world, asha)
    token = challenge(world, asha)
    Person(world, asha.id, asha.email, token).get("/me", expect=401)
    auth(world, "mfa", {"challenge": token, "code": world.code(asha.id, secret)})
    auth(world, "mfa", {"challenge": token, "code": codes[0]}, 400)

    late = challenge(world, asha)
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET expires_at = now() WHERE purpose = 'mfa_challenge'"))
    auth(world, "mfa", {"challenge": late, "code": codes[0]}, 400)


def test_guessing_codes_is_stopped_and_reported_but_recovery_codes_still_work(world: World) -> None:
    asha = world.person("asha")
    secret, codes = enroll(world, asha)
    world.mail.messages.clear()
    token = challenge(world, asha)
    for _ in range(10):
        auth(world, "mfa", {"challenge": token, "code": "000000"}, 403)
    assert [m["Subject"] for m in world.mail.messages] == ["Someone may know your password"]
    right = {"challenge": challenge(world, asha), "code": world.code(asha.id, secret)}
    assert auth(world, "mfa", right, 429)["code"] == "too_many_attempts"
    auth(world, "mfa", right | {"code": codes[0]})


# --- recovery ---------------------------------------------------------------------------------------------------------


def test_a_recovery_code_works_once_even_at_the_same_moment(world: World) -> None:
    asha = world.person("asha")
    _, codes = enroll(world, asha)
    challenges = [challenge(world, asha) for _ in range(4)]

    def enter(token: str) -> int:
        body = {"challenge": token, "code": codes[0].lower().replace("-", " ")}
        return world.client.post("/api/v1/auth/mfa", json=body).status_code

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(enter, challenges)) == [200, 403, 403, 403]
    assert asha.get("/me")["mfa"]["recovery_codes_left"] == 9
    assert world.mail.messages[-1]["Subject"] == "A recovery code was used"


def test_replacing_and_turning_off_need_the_password_and_a_code(world: World) -> None:
    asha, admin = world.person("asha"), world.person("admin", "administrator")
    old, codes = enroll(world, asha)
    asha.post("/me/mfa/start", CONFIRM, 403)
    asha.post("/me/mfa/disable", CONFIRM | {"code": "000000"}, 403)
    asha.post("/me/mfa/disable", {"current_password": "wrong", "code": codes[0]}, 403)
    fresh = asha.post("/me/mfa/recovery-codes", CONFIRM | {"code": codes[0]})["recovery_codes"]
    asha.post("/me/mfa/disable", CONFIRM | {"code": codes[1]}, 403)  # the old ones stopped working

    start = asha.post("/me/mfa/start", CONFIRM | {"code": fresh[0]})
    auth(world, "mfa", {"challenge": challenge(world, asha), "code": world.code(asha.id, old)})  # still the old app
    done = asha.post("/me/mfa/confirm", {"token": start["token"], "code": TOTP(start["secret"]).now()})
    asha.headers = {"Authorization": f"Bearer {done['access_token']}"}
    auth(world, "mfa", {"challenge": challenge(world, asha), "code": world.code(asha.id, old)}, 403)

    code = world.code(asha.id, start["secret"])
    off = asha.post("/me/mfa/disable", CONFIRM | {"code": code})
    asha.get("/me", expect=401)
    asha.headers = {"Authorization": f"Bearer {off['access_token']}"}
    assert not asha.get("/me")["mfa"]["enabled"]
    trail = [e["reason"] for e in admin.get(f"/admin/audit?target_id={asha.id}")]
    assert trail == [
        "turned off",
        "authenticator replaced",
        "recovery code used",
        "recovery codes replaced",
        "recovery code used",
        "turned on",
    ]


def test_recovery_operations_at_the_same_moment_leave_one_valid_result(world: World) -> None:
    asha = world.person("asha")
    _, codes = enroll(world, asha)

    def renew(code: str) -> Any:
        reply = world.client.post("/api/v1/me/mfa/recovery-codes", json=CONFIRM | {"code": code}, headers=asha.headers)
        return reply.json()["recovery_codes"] if reply.status_code == 200 else reply.status_code

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(renew, codes[:4]))
    done = [r for r in results if r != 403]
    assert len(done) == 1  # the first one replaced the codes that the others used
    assert asha.get("/me")["mfa"]["recovery_codes_left"] == 10
    auth(world, "mfa", {"challenge": challenge(world, asha), "code": done[0][0]})


def test_an_administrator_can_reset_a_lost_factor_and_that_removes_the_role(world: World) -> None:
    admin, mod = world.person("admin", "administrator"), world.person("mod", "moderator")
    reason = {"reason": "checked their ID on a call"}
    mod.post(f"/admin/users/{mod.id}/mfa/reset", reason, 403)
    admin.post(f"/admin/users/{admin.id}/mfa/reset", reason, 403)  # not their own
    waiting = challenge(world, mod)
    admin.post(f"/admin/users/{mod.id}/mfa/reset", reason, 204)
    assert world.mail.messages[-1]["To"] == mod.email
    mod.get("/me", expect=401)
    auth(world, "mfa", {"challenge": waiting, "code": "000000"}, 400)
    mod = world.sign_in(mod.id, mod.email)
    assert mod.get("/me")["roles"] == ["customer"]
    admin.post(f"/admin/users/{mod.id}/mfa/reset", reason, 409)


# --- ways around it ---------------------------------------------------------------------------------------------------


def test_a_password_reset_keeps_the_second_factor(world: World) -> None:
    mod = world.person("mod", "moderator")
    waiting = challenge(world, mod)
    done = reset_password(world, mod, "another long password")
    assert set(done) == {"device_token"}  # nobody is signed in by a reset
    Person(world, mod.id, mod.email, done["device_token"]).get("/me", expect=401)
    auth(world, "mfa", {"challenge": waiting, "code": world.code(mod.id)}, 400)
    challenge(world, mod, "another long password")


def test_an_old_confirmation_link_does_not_skip_the_second_factor(world: World, db: Engine) -> None:
    new = {"email": "asha@example.com", "password": PASSWORD}
    auth(world, "register", new, 202)
    link = world.mail.token()
    with db.connect() as conn:
        row = conn.execute(text("SELECT token_hash, user_id FROM user_tokens")).one()
    session = auth(world, "verify-email", {"token": link, "password": PASSWORD})
    asha = Person(world, row.user_id, new["email"], session["access_token"])
    enroll(world, asha)
    with db.begin() as conn:  # as if this link had survived
        insert = "INSERT INTO user_tokens (token_hash, user_id, purpose, expires_at)"
        conn.execute(
            text(f"{insert} VALUES (:h, :u, 'verify_email', now() + interval '1 hour')"),
            {"h": row.token_hash, "u": row.user_id},
        )
    auth(world, "verify-email", {"token": link, "password": PASSWORD}, 400)


def test_staff_rights_need_a_session_with_two_factors(world: World, db: Engine) -> None:
    """Every stored session without the second factor is useless to a thief."""
    mod = world.person("mod", "moderator")
    mod.get("/moderation/cases")
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET mfa_at = NULL"))
    mod.get("/me", expect=401)
    mod.get("/moderation/cases", expect=401)
    # A role without any factor cannot be granted, but if it were in the database it would give nothing.
    with db.begin() as conn:
        conn.execute(text("DELETE FROM mfa_factors"))
    assert mod.get("/me")["roles"] == ["customer"]
    mod.get("/moderation/cases", expect=403)
    assert mod.post("/me/mfa/start", CONFIRM, 409)["code"] == "role_blocks_mfa"


def test_a_role_needs_a_second_factor_and_ends_earlier_sessions(world: World) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha")
    grant = {"role": "moderator", "reason": "joins the team"}
    path = f"/admin/users/{asha.id}/role"
    assert admin.call("PUT", path, grant, 409)["code"] == "account_not_ready"
    secret, codes = enroll(world, asha)
    waiting = challenge(world, asha)
    admin.call("PUT", path, grant, 204)
    asha.get("/me", expect=401)
    auth(world, "mfa", {"challenge": waiting, "code": codes[0]}, 400)
    done = auth(world, "mfa", {"challenge": challenge(world, asha), "code": world.code(asha.id, secret)})
    asha.headers = {"Authorization": f"Bearer {done['access_token']}"}
    asha.get("/moderation/cases")
    assert asha.post("/me/mfa/disable", CONFIRM | {"code": codes[0]}, 409)["code"] == "mfa_required"
    assert asha.get("/me")["mfa"]["recovery_codes_left"] == 10  # a refused change uses up no code
    admin.call("PUT", path, grant | {"role": None}, 204)
    asha.get("/moderation/cases", expect=403)  # losing a role works at once


def test_changing_the_password_does_not_extend_a_staff_session(world: World, db: Engine) -> None:
    admin = world.person("admin", "administrator")
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET mfa_at = now() - interval '11 hours'"))
    new = admin.post("/me/password", CONFIRM | {"new_password": "another long password"})
    admin.headers = {"Authorization": f"Bearer {new['access_token']}"}
    admin.get("/admin/audit")
    with db.begin() as conn:
        conn.execute(text("UPDATE user_tokens SET mfa_at = mfa_at - interval '2 hours'"))
    admin.get("/me", expect=401)


def test_reactivation_waits_for_the_second_factor(world: World) -> None:
    asha = world.person("asha")
    _, codes = enroll(world, asha)
    asha.post("/me/deactivate", CONFIRM, 204)
    login = {"email": asha.email, "password": PASSWORD}
    auth(world, "login", login, 403)
    waiting = auth(world, "reactivate", login)["challenge"]
    assert world.user(asha).status == "deactivated"
    auth(world, "mfa", {"challenge": waiting, "code": codes[0]})
    assert world.user(asha).status == "active"


def test_an_operator_can_reset_the_only_administrator(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = world.person("admin", "administrator")
    monkeypatch.setattr(cli, "get_settings", lambda: world.settings)
    monkeypatch.setattr(cli, "make_engine", lambda _: world.engine)
    monkeypatch.setattr(type(world.engine), "dispose", lambda _: None)
    who = ["--operator", "asha", "--reason", "lost phone"]
    cli.main(["reset-mfa", admin.email, *who])
    with pytest.raises(SystemExit, match="two-factor"):
        cli.main(["set-role", admin.email, "administrator", *who])
    admin = world.sign_in(admin.id, admin.email)
    enroll(world, admin)
    cli.main(["set-role", admin.email, "administrator", *who])
    assert world.user(admin).staff_role == "administrator"


# --- breached passwords -----------------------------------------------------------------------------------------------


class Breaches:
    """Answers like Have I Been Pwned: PASSWORD is known, and "padded password" appears only as padding."""

    def __init__(self, status: int = 200) -> None:
        self.status, self.asked = status, list[httpx2.Request]()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.asked.append(request)
        if self.status == 0:
            raise httpx2.ConnectTimeout("no answer")
        rows = "\r\n".join(f"{digest(p)[5:]}:{n}" for p, n in ((PASSWORD, 7), ("padded password", 0)))
        return httpx2.Response(self.status, text=rows)


def digest(password: str) -> str:
    return hashlib.sha1(password.encode(), usedforsecurity=False).hexdigest().upper()


def test_known_passwords_are_refused_without_revealing_them(db: Engine, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    breaches = Breaches()
    world = World(db, httpx2.MockTransport(breaches), breached_password_check=True)
    new = {"email": "new@example.com", "password": PASSWORD}
    assert auth(world, "register", new, 422)["code"] == "password_compromised"
    request = breaches.asked[0]
    assert str(request.url) == f"https://api.pwnedpasswords.com/range/{digest(PASSWORD)[:5]}"
    assert request.headers["Add-Padding"] == "true"
    assert digest(PASSWORD)[5:] not in str(request.headers) + str(request.content)
    logged = "".join(JsonFormatter("core-api").format(record) for record in caplog.records)
    assert digest(PASSWORD)[:5] not in logged

    auth(world, "register", new | {"password": "padded password"}, 202)
    asha = world.person("asha")
    asha.post("/me/password", CONFIRM | {"new_password": PASSWORD}, 422)
    auth(world, "forgot-password", {"email": asha.email}, 202)
    link = world.mail.token()
    auth(world, "reset-password", {"token": link, "new_password": PASSWORD}, 422)
    auth(world, "reset-password", {"token": link, "new_password": "padded password"})  # the link was not used up


@pytest.mark.parametrize("status", [0, 503, 429])
def test_an_outage_of_the_breach_service_does_not_stop_anyone(
    db: Engine, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    world = World(db, httpx2.MockTransport(Breaches(status)), breached_password_check=True)
    auth(world, "register", {"email": "new@example.com", "password": PASSWORD}, 202)
    assert "breached password check skipped" in caplog.text
