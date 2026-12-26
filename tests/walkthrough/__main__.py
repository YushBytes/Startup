"""Runs the real container image and lets five people use it over HTTP, from signing up to a refund.

    uv run python -m tests.walkthrough IMAGE [--previous OLDER_IMAGE]

It starts its own database, API, worker and mail server in containers, and removes them at the end. Nothing is mocked
inside the image. Three things outside are stand-ins: a mail server without encryption, the payment test double, and
this script in place of Person 3's service. So it proves nothing about a real mail
provider, payment provider or scanner.
"""

import argparse
import base64
import re
import subprocess
import sys
import time
from collections.abc import Callable
from email import message_from_string
from typing import Any
from uuid import uuid4

import httpx2
from cryptography.fernet import Fernet
from pyotp import TOTP

NAME, PORT = "p1walk", 58903
POSTGRES = "pgvector/pgvector:pg17"
OWNER = "postgresql+psycopg://startup:walkthrough@p1walk-postgres:5432/startup"
DATABASE = "postgresql+psycopg://startup_app:walkthrough@p1walk-postgres:5432/startup"
# The role from docs/deployment.md. It can use the tables and not change them.
ROLE = """
CREATE ROLE startup_app LOGIN PASSWORD 'walkthrough';
ALTER DEFAULT PRIVILEGES GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO startup_app;
ALTER DEFAULT PRIVILEGES GRANT USAGE, SELECT ON SEQUENCES TO startup_app;
"""
PASSWORD = "a long walkthrough passphrase"
KEYS = {"ai": uuid4().hex + uuid4().hex, "artifacts": uuid4().hex + uuid4().hex}
ENV = {
    "DATABASE_URL": DATABASE,
    "CORE_ADAPTER": "core_api.platform_adapter:create",
    "AI_SERVICE_KEY": KEYS["ai"],
    "ARTIFACTS_SERVICE_KEY": KEYS["artifacts"],
    "BREACHED_PASSWORD_CHECK": "false",
}
LOCAL = ENV | {
    "APP_ENV": "local",
    "SMTP_HOST": "p1walk-mail",
    "SMTP_PORT": "2525",
    "SMTP_STARTTLS": "false",
    "PAYMENT_PROVIDER": "local",
    "COMMISSION_BPS": "1000",
}
SHARED = ENV | {
    "APP_ENV": "staging",
    "PUBLIC_BASE_URL": "https://staging.example",
    "ANALYTICS_PSEUDONYM_KEY": uuid4().hex + uuid4().hex,
    "MFA_ENCRYPTION_KEYS": f'["{Fernet.generate_key().decode()}"]',
    "SMTP_HOST": "smtp.example",
    "EMAIL_FROM": "Startup <no-reply@staging.example>",
}
# Prints every message it gets. The image has Python, so it can run this, too.
MAIL = """
import socketserver
class Mail(socketserver.StreamRequestHandler):
    def say(self, line): self.wfile.write(line + b"\\r\\n")
    def handle(self):
        self.say(b"220 mail")
        while line := self.rfile.readline():
            word = line[:4].upper()
            if word == b"DATA":
                self.say(b"354 go"); lines = []
                while (line := self.rfile.readline()) != b".\\r\\n": lines.append(line)
                print("<<<" + b"".join(lines).decode() + ">>>", flush=True)
            if word == b"QUIT": return self.say(b"221 bye")
            self.say(b"250 ok")
socketserver.ThreadingTCPServer(("", 2525), Mail).serve_forever()
"""


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", check=False)
    if check and done.returncode:
        sys.exit(f"docker {args[0]} failed: {done.stdout[-2000:]}{done.stderr[-2000:]}")
    return done.stdout + done.stderr


def run(role: str, image: str, *command: str, env: dict[str, str] | None = None, port: int | None = None) -> str:
    """The way docs/deployment.md describes: no privileges, and nothing to write to but /tmp."""
    options = ["--detach", "--name", f"{NAME}-{role}", "--network", NAME, "--read-only", "--tmpfs", "/tmp"]  # noqa: S108
    options += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges:true"]
    options += [part for key, value in (env or {}).items() for part in ("--env", f"{key}={value}")]
    options += ["--publish", f"127.0.0.1:{port}:8000"] if port else []
    return docker("run", *options, image, *command)


def remove() -> None:
    names = docker("ps", "--all", "--quiet", "--filter", f"name=^{NAME}-").split()
    if names:
        docker("rm", "--force", "--volumes", *names)
    docker("network", "rm", NAME, check=False)


def wait(what: str, ready: Callable[[], Any], seconds: int = 90) -> Any:
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        try:
            if found := ready():
                return found
        except httpx2.HTTPError:
            pass
        time.sleep(0.5)
    print(docker("logs", "--tail", "40", f"{NAME}-api", check=False))
    print(docker("logs", "--tail", "40", f"{NAME}-worker", check=False))
    sys.exit(f"FAIL: waited {seconds} s for {what}")


def step(text: str) -> None:
    print(f"ok  {text}", flush=True)


class Person:
    def __init__(self, name: str) -> None:
        self.name, self.email = name, f"{name}@example.com"
        self.http = httpx2.Client(base_url=f"http://127.0.0.1:{PORT}/api/v1", timeout=30)

    def call(self, method: str, path: str, body: Any = None, expect: int = 200, **headers: str) -> Any:
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        reply = self.http.request(method, path, json=body, headers=sent)
        if reply.status_code != expect:
            sys.exit(f"FAIL: {self.name} {method} {path}: {reply.status_code}, not {expect}: {reply.text}")
        return reply.json() if reply.content else None

    def get(self, path: str, expect: int = 200) -> Any:
        return self.call("GET", path, expect=expect)

    def post(self, path: str, body: Any = None, expect: int = 200, **headers: str) -> Any:
        return self.call("POST", path, body, expect, **headers)

    def mails(self) -> list[tuple[str, str]]:
        found = []
        for raw in re.findall(r"<<<(.*?)>>>", docker("logs", f"{NAME}-mail"), re.DOTALL):
            message = message_from_string(raw)
            if message["To"] == self.email:
                text = message.get_payload(decode=True)
                found.append((str(message["Subject"]), text.decode() if isinstance(text, bytes) else ""))
        return found

    def use(self, session: Any) -> None:
        self.http.headers["Authorization"] = f"Bearer {session['access_token']}"

    def sign_up(self) -> "Person":
        self.post("/auth/register", {"email": self.email, "password": PASSWORD}, 202)
        mail = wait(f"the email to {self.name}", self.mails)[0][1]
        token = re.search(r"#token=(\S+)", mail)
        assert token, mail
        self.use(self.post("/auth/verify-email", {"token": token[1], "password": PASSWORD}))
        self.id = self.get("/me")["user_id"]
        return self

    def protect(self) -> None:
        """Turn on two-factor sign-in, and keep the recovery codes."""
        started = self.post("/me/mfa/start", {"current_password": PASSWORD})
        code = TOTP(started["secret"]).now()
        self.codes = self.post("/me/mfa/confirm", {"token": started["token"], "code": code})["recovery_codes"]

    def sign_in_again(self) -> None:
        found = self.post("/auth/login", {"email": self.email, "password": PASSWORD})
        if "challenge" in found:
            found = self.post("/auth/mfa", {"challenge": found["challenge"], "code": self.codes.pop()})
        self.use(found)

    def inbox(self) -> list[str]:
        return [n["subject"] for n in self.get("/notifications")["items"]]


def scanned(project: str) -> str:
    """What Person 3's service would report."""
    file, now = str(uuid4()), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    scan = {"state": "passed", "tool": "stand-in 1", "checked_at": now}
    body = {"sha256": "ab" * 32, "reported_at": now, "scan": scan}
    path = f"/internal/projects/{project}/files/{file}"
    Person("person 3").call("PUT", path, body, X_Service_Key=KEYS["artifacts"])
    return file


def may_download(person: Person, release: str) -> str:
    found = person.post("/internal/downloads", {"release_id": release}, X_Service_Key=KEYS["artifacts"])
    return str(found["reason"])


def provider_says(order: str, type_: str) -> None:
    docker("exec", f"{NAME}-api", "core-api", "local-payment", order, "--type", type_)


def people() -> tuple[Person, Person, Person, Person]:
    ada, max_, dev, buyer = (Person(name).sign_up() for name in ("ada", "max", "dev", "buyer"))
    step("four people signed up and confirmed their address with the link in a real email")
    ada.protect()
    max_.protect()
    docker(
        "exec",
        f"{NAME}-api",
        "core-api",
        "set-role",
        ada.email,
        "administrator",
        "--operator",
        "walk",
        "--reason",
        "x y z",
    )
    ada.sign_in_again()
    ada.call("PUT", f"/admin/users/{max_.id}/role", {"role": "moderator", "reason": "reviews projects"}, 204)
    max_.sign_in_again()
    dev.get("/admin/refunds", expect=403)
    step("the operator appointed an administrator, who appointed a moderator; both used a second factor")
    return ada, max_, dev, buyer


def publish(dev: Person, mod: Person) -> tuple[str, str, str]:
    dev.call("PUT", "/me/developer-profile", {"username": "dev", "display_name": "Dev"})
    project = dev.post("/projects", {"title": "Invoice Kit"}, 201)["project_id"]
    text = {"summary": "Makes invoices", "description": "Creates PDF invoices with GST.", "category": "finance"}
    revision = dev.call("PATCH", f"/projects/{project}", text | {"project_type": "library", "tags": ["gst"]})[
        "revision"
    ]
    version = {"version_label": "1.0.0", "artifact_id": scanned(project), "has_components": False}
    release = dev.post(f"/projects/{project}/releases", version, 201)["release_id"]
    terms = {"kind": "source_code", "name": "Full source", "amount_minor": 190_000, "currency": "INR"}
    offer = dev.post(f"/projects/{project}/offers", terms | {"licence_code": "MIT"}, 201)["offer_id"]
    body = {"revision": revision, "release_id": release, "offer_ids": [offer]}
    sent = dev.post(
        f"/projects/{project}/submissions", body | {"rights_confirmed": True, "claims_confirmed": True}, 201
    )["submission_id"]
    dev.post(f"/projects/{project}/publish", expect=409)
    mod.post(f"/submissions/{sent}/start-review")
    flags = mod.get(f"/submissions/{sent}")["flags"]
    decision = {"decision": "approved", "reason_code": "checked", "note": "Thanks", "evidence": "Read everything"}
    mod.post(f"/submissions/{sent}/decision", decision | {"flags_accepted": flags})
    dev.post(f"/projects/{project}/publish")
    step("a developer published a version with an offer, after a scan report and a moderator's review")
    return project, release, offer


def buy(buyer: Person, offer: str, release: str) -> str:
    assert may_download(buyer, release) == "not_entitled"
    body = {"offer_ids": [offer], "terms_accepted": True}
    placed = buyer.post("/orders", body, 201, Idempotency_Key=uuid4().hex)
    order: str = placed["order"]["order_id"]
    provider_says(order, "payment.failed")
    assert buyer.get(f"/orders/{order}")["status"] == "pending"
    assert may_download(buyer, release) == "not_entitled"
    return order


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("image")
    parser.add_argument("--previous", help="an image that must still work after the migration, for a rollback")
    args = parser.parse_args()
    remove()
    docker("network", "create", NAME)
    try:
        walk(args.image, args.previous)
    finally:
        remove()
    print("walkthrough passed")


def walk(image: str, previous: str | None) -> None:
    visitor = Person("visitor")
    settings = ("POSTGRES_USER=startup", "POSTGRES_PASSWORD=walkthrough")
    given = [part for setting in settings for part in ("--env", setting)]
    docker("run", "--detach", "--name", f"{NAME}-postgres", "--network", NAME, *given, POSTGRES)
    ready = ("exec", f"{NAME}-postgres", "pg_isready", "-h", "127.0.0.1", "-U", "startup")
    wait("the database", lambda: "accepting" in docker(*ready, check=False))
    psql = ("exec", f"{NAME}-postgres", "psql", "-U", "startup", "-v", "ON_ERROR_STOP=1", "-tAc")
    docker(*psql, ROLE)
    base = ["run", "--rm", "--network", NAME]
    docker(*base, "--env", f"DATABASE_URL={OWNER}", image, "alembic", "upgrade", "head")
    step("the image migrated an empty database")
    run("mail", image, "python", "-c", MAIL)
    run("api", image, env=LOCAL, port=PORT)
    run("worker", image, "platform-ops", "worker", env=LOCAL)
    ready_url = f"http://127.0.0.1:{PORT}/readyz"
    wait("the API", lambda: httpx2.get(ready_url).status_code == 200)
    step("API and worker run without privileges on a read-only disk")

    admin, mod, dev, buyer = people()
    project, release, offer = publish(dev, mod)
    wait("search", lambda: visitor.get("/search?q=invoice")["items"])
    step("the worker put it into the search")

    order = buy(buyer, offer, release)
    docker("kill", f"{NAME}-worker")
    provider_says(order, "payment.succeeded")
    assert buyer.get(f"/orders/{order}")["status"] == "paid"
    assert [may_download(p, release) for p in (buyer, admin, dev)] == ["entitled", "staff", "team"]
    assert dev.get("/me/earnings")[0]["owed_minor"] == 171_000
    step("a payment gave the buyer access and the seller 90%, while the worker was dead")
    docker("start", f"{NAME}-worker")
    wait("the notice", lambda: "Your order is confirmed" in buyer.inbox())
    wait("its email", lambda: any("Your order is confirmed" in subject for subject, _ in buyer.mails()))
    step("the worker came back and sent the confirmation, in the app and by email")

    docker("restart", f"{NAME}-postgres")
    wait("the API after a database restart", lambda: httpx2.get(ready_url).status_code == 200)
    assert may_download(buyer, release) == "entitled"
    step("API and worker survived a database restart")

    report = {"target_type": "project", "target_id": project, "reason_code": "malware", "details": "Looks odd"}
    Person("eve").sign_up().post("/reports", report, 201)
    case = mod.get("/moderation/cases")[0]["case_id"]
    mod.post(f"/moderation/cases/{case}/assign")
    decided = {"action": "suspend_project", "reason_code": "malware", "note": "Checking"}
    decision = mod.post(f"/moderation/cases/{case}/decision", decided, 201)["decision"]["decision_id"]
    wait("the suspension", lambda: may_download(buyer, release) == "suspended")
    visitor.get("/catalogue/invoice-kit", expect=404)
    dev.post(f"/moderation/decisions/{decision}/appeal", {"statement": "It is a false alarm, see the scan."}, 201)
    admin.post(f"/moderation/appeals/{decision}/decision", {"outcome": "overturned", "note": "A false alarm"}, 201)
    wait("the appeal", lambda: may_download(buyer, release) == "entitled")
    visitor.get("/catalogue/invoice-kit")
    step("a suspension stopped sales and downloads, and a won appeal brought both back")

    refund = buyer.post(f"/orders/{order}/refunds", {"reason": "Does not start"}, 201)["refund_id"]
    admin.post(f"/admin/refunds/{refund}/decision", {"approve": True, "answer": "We are sorry"})
    assert may_download(buyer, release) == "entitled"
    provider_says(order, "refund.succeeded")
    assert (may_download(buyer, release), buyer.get(f"/orders/{order}")["status"]) == ("not_entitled", "refunded")
    assert dev.get("/me/earnings")[0]["owed_minor"] == 0
    wait("the refund email", lambda: any("refund" in subject for subject, _ in buyer.mails()))
    assert admin.get("/admin/payment-problems") == []
    step("a refund ended the access and cleared what the seller was owed")

    buyer.post("/me/delete", {"current_password": PASSWORD}, 202)
    gone = "SELECT count(*) FROM users WHERE status = 'erased' AND email IS NULL"
    wait("the erasure", lambda: docker(*psql, gone).strip() == "1")
    assert docker(*psql, "SELECT count(*) FROM orders").strip() == "1"
    step("the buyer's account was erased, and the order stayed")
    dead = docker(*psql, "SELECT count(*) FROM event_deliveries WHERE status = 'dead'").strip()
    assert dead == "0", dead
    for role in ("api", "worker"):
        log = docker("logs", f"{NAME}-{role}")
        secrets = [PASSWORD, *KEYS.values(), base64.b64encode(PASSWORD.encode()).decode(), "buyer@example.com"]
        assert not any(secret in log for secret in secrets), f"a secret is in the log of the {role}"
    step("no event failed for good, and no password, key or address is in the logs")

    for forbidden in ("ALTER TABLE seller_ledger DISABLE TRIGGER ALL", "DROP TABLE orders", "TRUNCATE audit_log"):
        refused = docker(*psql, f"SET ROLE startup_app; {forbidden}", check=False)
        assert "must be owner" in refused or "permission denied" in refused, refused
    step("all of this ran as a database role that cannot change tables or switch off their protection")

    docker("rm", "--force", f"{NAME}-api")
    refused = docker(*base, *envs(SHARED | {"PAYMENT_PROVIDER": "local"}), image, check=False)
    assert "test double" in refused, refused[-2000:]
    refused = docker(*base, *envs(SHARED | {"AI_SERVICE_KEY": "local-only-ai-service-key"}), image, check=False)
    assert "local-only secrets are not allowed" in refused, refused[-2000:]
    run("api", image, env=SHARED, port=PORT)
    wait("the API in staging mode", lambda: httpx2.get(ready_url).status_code == 200)
    dev.sign_in_again()
    eve = Person("eve")
    eve.sign_in_again()
    order_body = {"offer_ids": [offer], "terms_accepted": True}
    found = eve.post("/orders", order_body, 503, Idempotency_Key=uuid4().hex)
    assert found["code"] == "payments_unavailable"
    step("with staging settings it refuses unsafe ones, starts with safe ones, and sells nothing without a provider")

    if previous:
        docker("rm", "--force", f"{NAME}-api")
        run("api", previous, env=LOCAL, port=PORT)
        wait("the previous version", lambda: httpx2.get(ready_url).status_code == 200)
        visitor.get("/catalogue/invoice-kit")
        dev.sign_in_again()
        assert dev.get("/me/earnings")[0]["owed_minor"] == 0
        order = buy(eve, offer, release)
        provider_says(order, "payment.succeeded")
        assert may_download(eve, release) == "entitled"
        step("the previous image works with the new database, so a rollback is possible")


def envs(values: dict[str, str]) -> list[str]:
    return [part for key, value in values.items() for part in ("--env", f"{key}={value}")]


if __name__ == "__main__":
    main()
