"""Strangers must not be able to keep people out of their accounts, take them over early, or escape limits."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from tests.core import PASSWORD, Person, World

PROXY = "10.0.0.5"


def behind(world: World, client: str, trusted: str = PROXY) -> TestClient:
    """The API as Uvicorn serves it: FORWARDED_ALLOW_IPS is `trusted`, and requests come from `client`."""
    return TestClient(ProxyHeadersMiddleware(world.app, trusted_hosts=trusted), client=(client, 50000))  # type: ignore[arg-type]


def attempt(client: TestClient, email: str, password: str = "wrong", **extra: Any) -> httpx2.Response:  # noqa: S107
    forwarded = extra.pop("forwarded", None)
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    return client.post("/api/v1/auth/login", json={"email": email, "password": password, **extra}, headers=headers)


def lock(world: World, email: str) -> None:
    """Fail from many networks until every new device is refused."""
    for n in range(5):
        stranger = behind(world, f"198.51.100.{n}")
        codes = [attempt(stranger, email).status_code for _ in range(10)]
    assert codes[-1] == 429


# --- lockout ----------------------------------------------------------------------------------------------------------


def test_one_stranger_cannot_lock_the_owner_out(world: World) -> None:
    asha = world.person("asha")
    stranger = behind(world, "198.51.100.1")
    assert [attempt(stranger, asha.email).status_code for _ in range(12)] == [401] * 10 + [429] * 2
    assert attempt(stranger, asha.email, PASSWORD).status_code == 429  # even with the right guess
    assert attempt(behind(world, "203.0.113.7"), asha.email, PASSWORD).status_code == 200


def test_many_strangers_cannot_lock_out_a_known_device_or_the_mailbox_owner(world: World) -> None:
    asha = world.person("asha")
    home = behind(world, "203.0.113.7")
    device = attempt(home, asha.email, PASSWORD).json()["device_token"]
    lock(world, asha.email)
    away = behind(world, "203.0.113.99")
    assert attempt(away, asha.email, PASSWORD).status_code == 429  # guessing is still stopped everywhere
    known = attempt(away, asha.email, PASSWORD, device_token=device)
    assert (known.status_code, known.json()["device_token"]) == (200, None)

    # Someone without a known device proves they own the mailbox. Strangers cannot use up these emails' links.
    for _ in range(5):
        world.client.post("/api/v1/auth/register", json={"email": asha.email, "password": PASSWORD})
        world.client.post("/api/v1/auth/forgot-password", json={"email": asha.email})
    body = {"token": world.mail.token(), "new_password": "another long password"}
    fresh = world.client.post("/api/v1/auth/reset-password", json=body).json()["device_token"]
    assert attempt(away, asha.email, "another long password", device_token=device).status_code == 429  # ended
    assert attempt(away, asha.email, "another long password", device_token=fresh).status_code == 200


def test_a_device_token_only_helps_its_own_account_and_has_a_limit(world: World) -> None:
    asha, ravi = world.person("asha"), world.person("ravi")
    client = behind(world, "203.0.113.7")
    device = attempt(client, asha.email, PASSWORD).json()["device_token"]
    lock(world, ravi.email)
    assert attempt(client, ravi.email, PASSWORD, device_token=device).status_code == 429
    codes = [attempt(client, asha.email, device_token=device).status_code for _ in range(11)]
    assert codes == [401] * 10 + [429]


def test_limits_do_not_reveal_accounts(world: World) -> None:
    asha = world.person("asha")
    client = behind(world, "203.0.113.7")
    seen = [[attempt(client, e).status_code for _ in range(11)] for e in (asha.email, "nobody@example.com")]
    assert seen[0] == seen[1] == [401] * 10 + [429]


def test_parallel_guesses_do_not_get_past_the_limit(world: World) -> None:
    asha = world.person("asha")
    client = behind(world, "198.51.100.1")
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: attempt(client, asha.email).status_code, range(20)))
    assert sorted(codes) == [401] * 10 + [429] * 10


# --- taking an address before its owner -------------------------------------------------------------------------------


def test_the_mailbox_owner_recovers_an_address_and_the_stranger_keeps_nothing(world: World, db: Engine) -> None:
    victim, theirs = "victim@example.com", "the stranger knows this"
    client = world.client
    client.post("/api/v1/auth/register", json={"email": victim, "password": theirs})
    confirm = world.mail.token()
    client.post("/api/v1/auth/verify-email/resend", json={"email": victim})
    resent = world.mail.token()
    assert attempt(client, victim, theirs).status_code == 401

    # The owner signs up later, is told that the address is taken, and follows that email.
    client.post("/api/v1/auth/register", json={"email": victim, "password": "the owner's password"})
    assert "/forgot-password" in world.mail.messages[-1].get_content()
    client.post("/api/v1/auth/forgot-password", json={"email": victim})
    body = {"token": world.mail.token(), "new_password": "the owner's password"}
    assert client.post("/api/v1/auth/reset-password", json=body).status_code == 200

    assert attempt(client, victim, theirs).status_code == 401
    for token in (confirm, resent):
        old = {"token": token, "password": theirs}
        assert client.post("/api/v1/auth/verify-email", json=old).status_code == 400
    with db.connect() as conn:
        left = conn.execute(text("SELECT purpose FROM user_tokens")).scalars().all()
    assert left == ["device"]  # the owner's
    assert attempt(client, victim, "the owner's password").status_code == 200


def test_recovering_an_account_cancels_what_an_intruder_started(world: World) -> None:
    asha = world.person("asha")
    intruder = world.sign_in(asha.id, asha.email)  # knows the password
    intruder.post("/me/email", {"current_password": PASSWORD, "new_email": "intruder@example.com"}, 202)
    move = world.mail.token()
    enroll = intruder.post("/me/mfa/start", {"current_password": PASSWORD})
    state = intruder.post("/me/github/start")["authorize_url"].split("state=")[1].split("&")[0]
    world.client.post("/api/v1/auth/forgot-password", json={"email": asha.email})
    body = {"token": world.mail.token(), "new_password": "another long password"}
    device = world.client.post("/api/v1/auth/reset-password", json=body).json()["device_token"]

    intruder.get("/me", expect=401)
    login = attempt(world.client, asha.email, "another long password", device_token=device).json()
    owner = Person(world, asha.id, asha.email, login["access_token"])
    owner.post("/me/email/confirm", {"token": move}, 400)
    owner.post("/me/mfa/confirm", {"token": enroll["token"], "code": "000000"}, 400)
    owner.post("/me/github/finish", {"code": "good", "state": state}, 400)
    assert owner.get("/me")["email"] == asha.email


def test_two_reset_links_at_the_same_moment_set_one_password(world: World) -> None:
    asha = world.person("asha")
    links = []
    for _ in range(3):
        world.client.post("/api/v1/auth/forgot-password", json={"email": asha.email})
        links.append(world.mail.token())  # a later email does not break an earlier one

    def reset(n: int) -> int:
        body = {"token": links[n], "new_password": f"another long password {n}"}
        return world.client.post("/api/v1/auth/reset-password", json=body).status_code

    with ThreadPoolExecutor(3) as pool:
        codes = list(pool.map(reset, range(3)))
    assert sorted(codes) == [200, 400, 400]
    winner = f"another long password {codes.index(200)}"
    assert attempt(world.client, asha.email, winner).status_code == 200


# --- suspended accounts -----------------------------------------------------------------------------------------------


def test_a_suspended_account_can_leave_but_takes_nothing_with_it(world: World, db: Engine) -> None:
    admin, asha = world.person("admin", "administrator"), world.person("asha", developer=True)
    status = f"/admin/users/{asha.id}/status"
    admin.call("PUT", status, {"status": "suspended", "reason_code": "fraud"}, 204)
    asha = world.sign_in(asha.id, asha.email)
    asha.call("PUT", "/me/developer-profile", {"username": "asha", "display_name": "A"}, 403)
    world.client.post("/api/v1/auth/reactivate", json={"email": asha.email, "password": PASSWORD})
    assert world.user(asha).status == "suspended"
    world.client.post("/api/v1/auth/forgot-password", json={"email": asha.email})
    body = {"token": world.mail.token(), "new_password": PASSWORD}
    world.client.post("/api/v1/auth/reset-password", json=body)
    assert world.user(asha).status == "suspended"

    asha = world.sign_in(asha.id, asha.email)
    asha.post("/me/delete", {"current_password": PASSWORD}, 202)
    admin.call("PUT", status, {"status": "active", "reason_code": "cleared"}, 409)
    # The address is not free while the deletion is in progress, so nobody can sign up around a legal hold.
    world.client.post("/api/v1/auth/register", json={"email": asha.email, "password": PASSWORD})
    assert world.mail.messages[-1]["Subject"] == "You already have an account"
    world.work()
    assert world.user(asha).status == "erased"

    new = {"email": asha.email, "password": PASSWORD}
    world.client.post("/api/v1/auth/register", json=new)
    link = {"token": world.mail.token(), "password": PASSWORD}
    token = world.client.post("/api/v1/auth/verify-email", json=link).json()["access_token"]
    again = Person(world, asha.id, asha.email, token).get("/me")
    assert again["user_id"] != str(asha.id)
    assert (again["roles"], again["developer"], again["status"]) == (["customer"], None, "active")
    entries = admin.get(f"/admin/audit?target_id={asha.id}")  # why the old account was suspended is still known
    assert {"from": "active", "to": "suspended"} in [e["details"] for e in entries]
    assert asha.email not in str(entries)


# --- addresses behind a proxy -----------------------------------------------------------------------------------------


def test_a_caller_cannot_invent_their_address(world: World) -> None:
    direct = behind(world, "198.51.100.1")  # reaches the API without the proxy
    codes = [attempt(direct, f"u{n}@example.com", forwarded=f"192.0.2.{n}").status_code for n in range(31)]
    assert codes == [401] * 30 + [429]


def test_visitors_behind_the_proxy_are_counted_apart(world: World) -> None:
    proxy = behind(world, PROXY)
    codes = [attempt(proxy, f"u{n}@example.com", forwarded="203.0.113.1").status_code for n in range(31)]
    assert codes == [401] * 30 + [429]
    assert attempt(proxy, "someone@example.com", forwarded="203.0.113.2").status_code == 401
    # The proxy adds the real address at the end. What the caller wrote before it does not count.
    spoofed = attempt(proxy, "someone@example.com", forwarded="203.0.113.77, 203.0.113.1")
    assert spoofed.status_code == 429


@pytest.mark.parametrize("trusted", ["", "127.0.0.1"])
def test_without_the_setting_the_proxy_counts_as_one_visitor(world: World, trusted: str) -> None:
    proxy = behind(world, PROXY, trusted)
    codes = [attempt(proxy, f"u{n}@example.com", forwarded=f"203.0.113.{n}").status_code for n in range(31)]
    assert codes[-1] == 429
