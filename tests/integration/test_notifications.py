import contextlib
import socketserver
import ssl
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from event_contracts.payloads import (
    ModerationDecided,
    OrderItem,
    OrderPaid,
    Payload,
    ProjectStatusChanged,
    ReleasePublished,
)
from fastapi.testclient import TestClient
from platform_ops import notifications, outbox
from platform_ops.worker import Consumer, drain, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.fakes import FakeCore

USER, OTHER = UUID(int=1), UUID(int=2)


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.error: Exception | None = None

    def send(self, message: EmailMessage) -> None:
        if self.error:
            raise self.error
        self.sent.append(message)


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def consumers(db: Engine, core: FakeCore, sender: FakeSender) -> list[Consumer]:
    core.emails[USER] = "user@example.com"
    built = [
        notifications.notifier(core),
        notifications.email_sender(core, sender, sent_from="Startup <no-reply@example.com>", base_url="https://s.test"),
    ]
    register(db, built)
    return built


def publish(db: Engine, event_type: str, payload: Payload) -> None:
    with Session(db) as session, session.begin():
        outbox.publish(session, event_type, payload)


def order(buyer: UUID = USER) -> OrderPaid:
    item = OrderItem(project_id=uuid4(), offer_kind="hosted", amount_minor=100)
    return OrderPaid(order_id=uuid4(), buyer_id=buyer, currency="INR", items=(item,))


def status(to: Any, owner: UUID = USER) -> ProjectStatusChanged:
    return ProjectStatusChanged(project_id=uuid4(), owner_id=owner, from_status="under_review", to_status=to)


def get(client: TestClient, path: str, user: UUID = USER) -> Any:
    response = client.get(f"/api/v1/notifications{path}", headers={"X-Test-User": f"{user}:customer"})
    assert response.status_code == 200, response.text
    return response.json()


def email_rows(db: Engine) -> list[str]:
    with db.connect() as conn:
        return list(conn.scalars(text("SELECT status FROM notifications WHERE channel = 'email' ORDER BY created_at")))


def test_order_reaches_inbox_and_email_once(
    client: TestClient, db: Engine, consumers: list[Consumer], sender: FakeSender
) -> None:
    publish(db, "order.paid", order())
    drain(db, consumers)
    with db.begin() as conn:  # deliver everything a second time
        conn.execute(text("UPDATE event_deliveries SET status = 'pending', attempts = 0, next_attempt_at = now()"))
    drain(db, consumers)
    assert [m["To"] for m in sender.sent] == ["user@example.com"]
    assert "https://s.test/orders/" in sender.sent[0].get_content()
    box = get(client, "")
    assert (box["unread"], len(box["items"])) == (1, 1)

    note = box["items"][0]["notification_id"]
    path = f"/api/v1/notifications/{note}/read"
    assert client.post(path, headers={"X-Test-User": f"{OTHER}:customer"}).status_code == 404
    assert client.post(path, headers={"X-Test-User": f"{USER}:customer"}).status_code == 204
    assert get(client, "")["unread"] == 0
    assert get(client, "?unread=true")["items"] == []
    assert get(client, "", OTHER)["items"] == []


def test_opt_out_stops_optional_email_only(
    client: TestClient, db: Engine, consumers: list[Consumer], sender: FakeSender
) -> None:
    headers = {"X-Test-User": f"{USER}:customer"}
    url = "/api/v1/notifications/preferences"
    assert client.put(url, json={"projects": False}, headers=headers).status_code == 200
    assert client.put(url, json={"orders": False}, headers=headers).status_code == 422
    assert get(client, "/preferences") == {"projects": False, "releases": True}
    publish(db, "project.status_changed", status("published"))
    publish(db, "order.paid", order())
    drain(db, consumers)
    assert [m["Subject"] for m in sender.sent] == ["Your order is confirmed"]
    assert get(client, "")["unread"] == 2


def test_internal_steps_are_not_announced(db: Engine, consumers: list[Consumer], sender: FakeSender) -> None:
    publish(db, "project.status_changed", status("archived"))
    drain(db, consumers)
    assert email_rows(db) == []


def test_release_reaches_every_customer(db: Engine, core: FakeCore, consumers: list[Consumer]) -> None:
    core.audience = [USER, OTHER, USER]
    release = ReleasePublished(project_id=uuid4(), owner_id=uuid4(), release_id=uuid4(), version_label="2.0")
    publish(db, "release.published", release)
    drain(db, consumers)
    assert sorted(email_rows(db)) == ["sent", "suppressed"]  # OTHER has no verified address


def test_moderation_decision_explains_reason_and_appeal(
    client: TestClient, db: Engine, core: FakeCore, consumers: list[Consumer]
) -> None:
    target = uuid4()
    core.owners[target] = USER
    base = {"case_id": uuid4(), "decision_id": uuid4(), "target_type": "project", "target_id": target}
    for action in ("suspend_project", "none"):
        decided = ModerationDecided.model_validate({**base, "action": action, "reason_code": "malware"})
        publish(db, "moderation.case_decided", decided)
    drain(db, consumers)
    items = get(client, "")["items"]
    assert len(items) == 1
    assert "malware" in items[0]["body"] and "appeal" in items[0]["body"]


def test_mail_outage_delays_email_but_not_the_inbox(
    client: TestClient, db: Engine, consumers: list[Consumer], sender: FakeSender
) -> None:
    sender.error = ConnectionRefusedError("mail server down")
    publish(db, "order.paid", order())
    drain(db, consumers)
    assert get(client, "")["unread"] == 1
    assert email_rows(db) == ["pending"]
    sender.error = None
    with db.begin() as conn:
        conn.execute(text("UPDATE event_deliveries SET next_attempt_at = now() WHERE status = 'pending'"))
    drain(db, consumers)
    assert email_rows(db) == ["sent"]


class SmtpStub(socketserver.StreamRequestHandler):
    """Just enough SMTP to test the real client. The recipient's name picks the reply."""

    received: list[str] = []  # noqa: RUF012

    def handle(self) -> None:
        self.wfile.write(b"220 stub\r\n")
        while line := self.rfile.readline().decode().strip():
            verb = line.split(":")[0].split()[0].upper()
            reply = b"250 ok\r\n"
            if verb == "RCPT":
                reply = b"550 no\r\n" if "gone" in line else b"451 later\r\n" if "busy" in line else reply
            elif verb == "DATA":
                self.wfile.write(b"354 go\r\n")
                body = []
                while (part := self.rfile.readline()) != b".\r\n":
                    body.append(part.decode())
                self.received.append("".join(body))
            elif verb == "QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            self.wfile.write(reply)


@pytest.fixture
def smtp() -> Iterator[notifications.SmtpSender]:
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), SmtpStub) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield notifications.SmtpSender("127.0.0.1", server.server_address[1], starttls=False)
        server.shutdown()


def message(to: str) -> EmailMessage:
    built = EmailMessage()
    built["From"], built["To"], built["Subject"] = "a@example.com", to, "Hi"
    built.set_content("Body text")
    return built


def test_smtp_sender_separates_permanent_from_temporary_refusals(smtp: notifications.SmtpSender) -> None:
    smtp.send(message("ok@example.com"))
    assert "Body text" in SmtpStub.received[-1]
    with pytest.raises(notifications.AddressRefusedError):
        smtp.send(message("gone@example.com"))
    with pytest.raises(RuntimeError) as caught:
        smtp.send(message("busy@example.com"))
    assert "busy@" not in str(caught.value)


def test_smtp_refuses_a_server_it_cannot_identify(tmp_path: Path) -> None:
    """Anyone between us and the mail server could otherwise read password reset links."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "self-signed.pem"
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    pem.write_bytes(private + cert.public_bytes(Encoding.PEM))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)

    class Impostor(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.wfile.write(b"220 ready\r\n")
            self.rfile.readline()
            self.wfile.write(b"250-localhost\r\n250 STARTTLS\r\n")
            self.rfile.readline()
            self.wfile.write(b"220 go\r\n")
            with contextlib.suppress(OSError):
                context.wrap_socket(self.connection, server_side=True).close()

    with socketserver.TCPServer(("127.0.0.1", 0), Impostor) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        sender = notifications.SmtpSender("localhost", server.server_address[1])
        with pytest.raises(ssl.SSLCertVerificationError):
            sender.send(EmailMessage())
