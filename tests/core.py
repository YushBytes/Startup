"""The real core API with an in-memory mailbox."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from uuid import UUID, uuid4

import httpx2
from core_api import orders
from core_api.api import Core
from core_api.app import build
from core_api.mfa import _cipher
from core_api.models import MfaFactor, Order, User
from core_api.payments import SIGNATURE_HEADER, LocalProvider, PaymentNotice, load
from core_api.platform_adapter import CoreAdapter
from core_api.security import hash_password
from core_api.settings import CoreSettings
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_ops.app import build_consumers
from platform_ops.worker import drain, register
from pyotp import TOTP, random_base32
from sqlalchemy import Engine, select, text, update
from sqlalchemy.orm import Session

PASSWORD = "correct horse battery"
_HASH = hash_password(PASSWORD)  # hashing is slow on purpose, so tests reuse one
ARTIFACTS = {"X-Service-Key": "local-only-artifacts-service-key"}
AI = {"X-Service-Key": "local-only-ai-service-key"}
COMPLETE = {
    "summary": "Makes invoices",
    "description": "Creates PDF invoices with GST.",
    "category": "finance",
    "project_type": "library",
    "tags": ["PDF", "gst"],
    "platforms": ["linux", "windows"],
}
SECRET = random_base32()  # every test authenticator


@dataclass
class Mailbox:
    messages: list[EmailMessage] = field(default_factory=list)

    def send(self, message: EmailMessage) -> None:
        self.messages.append(message)

    def token(self) -> str:
        found = re.search(r"#token=(\S+)", self.messages[-1].get_content())
        assert found
        return found[1]


class Person:
    def __init__(self, world: "World", user_id: UUID, email: str, token: str) -> None:
        self.world, self.id, self.email = world, user_id, email
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, method: str, path: str, body: Any = None, expect: int = 200, **headers: str) -> Any:
        sent = self.headers | {k.replace("_", "-"): v for k, v in headers.items()}
        reply = self.world.client.request(method, f"/api/v1{path}", json=body, headers=sent)
        assert reply.status_code == expect, (method, path, reply.status_code, reply.text)
        return reply.json() if reply.content else None

    def get(self, path: str, expect: int = 200) -> Any:
        return self.call("GET", path, expect=expect)

    def post(self, path: str, body: Any = None, expect: int = 200, **headers: str) -> Any:
        return self.call("POST", path, body, expect, **headers)


class World:
    def __init__(self, engine: Engine, http: httpx2.MockTransport | None = None, **settings: Any) -> None:
        self.engine, self.mail = engine, Mailbox()
        values = {
            "github_client_id": "client",
            "github_client_secret": "secret",
            "token_encryption_key": Fernet.generate_key().decode(),
            "breached_password_check": False,  # tests do not call the internet
            "payment_provider": "local",
            "commission_bps": 1000,
        }
        self.settings = CoreSettings.model_validate(values | settings | {"database_url": "unused"})
        provider = LocalProvider()
        self.payments = provider  # the test double, see core_api.payments
        core = Core(self.settings, self.mail, httpx2.Client(transport=http), load(self.settings) and provider)
        self.app: FastAPI = build(self.settings, engine, core)
        self.client = TestClient(self.app)
        self.adapter = CoreAdapter(engine, self.settings.erasure_modules, provider)
        self._consumers = list(build_consumers(self.settings, self.adapter).values())
        register(engine, self._consumers)

    def work(self) -> None:
        """Run the background worker until every event is handled, and insist that none failed."""
        drain(self.engine, self._consumers)
        with self.engine.connect() as conn:
            failed = conn.exec_driver_sql("SELECT consumer, failure_reason FROM event_deliveries WHERE status<>'done'")
            assert failed.all() == []

    def person(self, name: str, role: str | None = None, *, developer: bool = False) -> Person:
        """An account with a confirmed email. Its password is PASSWORD. Staff also have an authenticator."""
        email = f"{name}@example.com"
        with Session(self.engine) as session, session.begin():
            user = User(email=email, password_hash=_HASH, staff_role=role, email_verified_at=datetime.now(UTC))
            session.add(user)
            session.flush()
            user_id = user.user_id
            if role:
                encrypted = _cipher(self.settings).encrypt(SECRET.encode()).decode()
                session.add(MfaFactor(user_id=user_id, encrypted_secret=encrypted, last_timecode=0))
        person = self.sign_in(user_id, email)
        if developer:
            person.call("PUT", "/me/developer-profile", {"username": name, "display_name": name.title()})
        return person

    def sign_in(self, user_id: UUID, email: str) -> Person:
        reply = self.client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        assert reply.status_code == 200, reply.text
        found = reply.json()
        if "challenge" in found:
            body = {"challenge": found["challenge"], "code": self.code(user_id)}
            reply = self.client.post("/api/v1/auth/mfa", json=body)
            assert reply.status_code == 200, reply.text
            found = reply.json()
        return Person(self, user_id, email, found["access_token"])

    def code(self, user_id: UUID, secret: str = SECRET) -> str:
        """A code that works. A second one would have to wait 30 seconds, so this forgets the last one."""
        with Session(self.engine) as session, session.begin():
            session.execute(update(MfaFactor).where(MfaFactor.user_id == user_id).values(last_timecode=0))
        return TOTP(secret).now()

    # --- publishing ---

    def service(self, method: str, path: str, key: dict[str, str], body: Any = None, expect: int = 200) -> Any:
        reply = self.client.request(method, f"/api/v1/internal{path}", json=body, headers=key)
        assert reply.status_code == expect, (method, path, reply.status_code, reply.text)
        return reply.json() if reply.content else None

    def draft(self, owner: Person, title: str = "Invoice Kit", **changes: Any) -> str:
        project_id: str = owner.post("/projects", {"title": title}, 201)["project_id"]
        owner.call("PATCH", f"/projects/{project_id}", COMPLETE | changes)
        return project_id

    def file(self, project_id: str, scan: str = "passed", file: str | None = None, **changes: Any) -> str:
        """Person 3 reports on a file, or again on the same one."""
        file = file or str(uuid4())
        now = datetime.now(UTC).isoformat()
        body = {
            "sha256": "ab" * 32,
            "reported_at": now,
            "scan": {"state": scan, "tool": "scanner 1", "checked_at": now},
        }
        self.service("PUT", f"/projects/{project_id}/files/{file}", ARTIFACTS, body | changes)
        return file

    def release(self, owner: Person, project_id: str, file: str, **changes: Any) -> str:
        """The version with this file. It is made when there is none yet."""
        path = f"/projects/{project_id}/releases"
        known = owner.get(path)
        for release in known:
            if release["artifact_id"] == file:
                return str(release["release_id"])
        body = {"version_label": f"1.{len(known)}.0", "artifact_id": file, "has_components": False}
        return str(owner.post(path, body | changes, 201)["release_id"])

    def offer(self, owner: Person, project_id: str, expect: int = 201, **changes: Any) -> Any:
        body = {"kind": "source_code", "name": "Full source", "amount_minor": 1900, "currency": "USD"}
        return owner.post(f"/projects/{project_id}/offers", body | {"licence_code": "MIT"} | changes, expect)

    def submit(self, owner: Person, project_id: str, file: str | None, expect: int = 201, **changes: Any) -> Any:
        """Send a project for review, with a version that has this file."""
        body = {
            "revision": owner.get(f"/projects/{project_id}")["revision"],
            "release_id": self.release(owner, project_id, file) if file else None,
            "rights_confirmed": True,
            "claims_confirmed": True,
        }
        return owner.post(f"/projects/{project_id}/submissions", body | changes, expect)

    def review(self, moderator: Person, submission_id: str, decision: str = "approved") -> None:
        moderator.post(f"/submissions/{submission_id}/start-review")
        flags = moderator.get(f"/submissions/{submission_id}")["flags"]
        body = {"decision": decision, "reason_code": "checked", "note": "Thanks", "evidence": "Read everything"}
        moderator.post(f"/submissions/{submission_id}/decision", body | {"flags_accepted": flags})

    def live(
        self, owner: Person, moderator: Person, title: str = "Invoice Kit", offers: Any = (), **changes: Any
    ) -> str:
        project_id = self.draft(owner, title, **changes)
        ids = [self.offer(owner, project_id, **offer)["offer_id"] for offer in offers]
        submission = self.submit(owner, project_id, self.file(project_id), offer_ids=ids)
        self.review(moderator, submission["submission_id"])
        owner.post(f"/projects/{project_id}/publish")
        return project_id

    # --- orders ---

    def order(self, buyer: Person, *offers: str, key: str | None = None, expect: int = 201) -> Any:
        body = {"offer_ids": offers, "terms_accepted": True}
        return buyer.post("/orders", body, expect, Idempotency_Key=key or uuid4().hex)

    def notice(self, order: Any, type_: str = "payment.succeeded", **changes: Any) -> PaymentNotice:
        made = self.payments.notice(
            type_, UUID(order["order_id"]), order["total_minor"], order["currency"], datetime.now(UTC), reference="x"
        )
        return PaymentNotice.model_validate(made.model_dump() | changes)

    def webhook(self, notice: PaymentNotice, expect: int = 204, body: bytes | None = None, sign: str = "") -> None:
        sent = notice.model_dump_json().encode()
        headers = {SIGNATURE_HEADER: sign or self.payments.sign(sent)}
        reply = self.client.post("/api/v1/payments/local/webhook", content=body or sent, headers=headers)
        assert reply.status_code == expect, reply.text

    def later(self, order: Any, type_: str, amount: int, **changes: Any) -> PaymentNotice:
        """A message about a refund or dispute of a paid order."""
        with Session(self.engine) as session:
            paid = session.get_one(Order, UUID(order["order_id"])).payment_ref
        reference = changes.pop("reference", None) or uuid4().hex
        return self.notice(order, type_, amount_minor=amount, payment_ref=paid, reference=reference, **changes)

    def download(self, person: Person, release_id: str) -> Any:
        return person.post("/internal/downloads", {"release_id": release_id}, X_Service_Key=ARTIFACTS["X-Service-Key"])

    def buy(self, buyer: Person, *offers: str) -> Any:
        order = self.order(buyer, *offers)["order"]
        if order["total_minor"]:
            self.webhook(self.notice(order))
        return buyer.get(f"/orders/{order['order_id']}")

    def events(self, *types: str) -> list[str]:
        with self.engine.connect() as conn:
            rows = conn.exec_driver_sql("SELECT event_type FROM outbox_events ORDER BY seq").scalars()
            return [t for t in rows if t in types]

    def change_user(self, person: Person, **values: Any) -> None:
        with Session(self.engine) as session, session.begin():
            session.execute(update(User).where(User.user_id == person.id).values(**values))

    def user(self, person: Person) -> User:
        with Session(self.engine) as session:
            return session.scalars(select(User).where(User.user_id == person.id)).one()


class Shop:
    """One live project with one offer for 19 dollars, and someone who wants it."""

    def __init__(self, world: World, **offer: Any) -> None:
        self.world = world
        self.dev, self.mod = world.person("dev", developer=True), world.person("mod", "moderator")
        self.admin, self.buyer = world.person("admin", "administrator"), world.person("buyer")
        self.project = world.live(self.dev, self.mod, offers=[offer])
        self.page = world.client.get("/api/v1/catalogue/invoice-kit").json()
        self.offer = self.page["offers"][0]["offer_id"]

    def status(self, order: Any) -> str:
        found: str = self.buyer.get(f"/orders/{order['order_id']}")["status"]
        return found

    def problems(self) -> list[str]:
        return [p["outcome"] for p in self.admin.get("/admin/payment-problems")]

    def reconcile(self) -> int:
        return orders.reconcile(self.world.engine, self.world.payments, older_than=timedelta(0))

    def expire(self) -> None:
        with self.world.engine.begin() as conn:
            conn.execute(text("UPDATE orders SET expires_at = now() - interval '1 minute' WHERE status = 'pending'"))
