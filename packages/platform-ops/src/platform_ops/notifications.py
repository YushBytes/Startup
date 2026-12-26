"""In-app and email notifications, driven by events.

Creating a notification and requesting its email happen in the event's transaction. Sending is a separate delivery
with its own retries, so a mail outage delays email and nothing else.
"""

import smtplib
import ssl
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Literal, Protocol
from uuid import UUID, uuid4

from common_utils.db import Base
from common_utils.web import ProblemError
from event_contracts import EventEnvelope, parse_payload
from event_contracts import payloads as p
from pydantic import BaseModel, ConfigDict
from sqlalchemy import CheckConstraint, Index, UniqueConstraint, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from platform_ops import outbox
from platform_ops.moderation import APPEAL_WINDOW
from platform_ops.ports import CorePlatform
from platform_ops.worker import Consumer

Category = Literal["orders", "moderation", "projects", "releases"]
OptionalCategory = Literal["projects", "releases"]  # people must always hear about their money and moderation


class Notification(Base):
    __tablename__ = "notifications"

    notification_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID]
    event_id: Mapped[UUID]
    channel: Mapped[str]
    category: Mapped[str]
    subject: Mapped[str]
    body: Mapped[str]
    link: Mapped[str]
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    sent_at: Mapped[datetime | None]
    read_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("event_id", "user_id", "channel"),
        CheckConstraint("channel IN ('in_app', 'email')", name="channel"),
        CheckConstraint("status IN ('pending', 'sent', 'suppressed', 'failed')", name="status"),
        Index(
            "ix_notifications_inbox", "user_id", text("created_at DESC"), postgresql_where=text("channel = 'in_app'")
        ),
    )


class EmailOptOut(Base):
    __tablename__ = "email_opt_outs"

    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(primary_key=True)


@dataclass(frozen=True)
class Message:
    category: Category
    subject: str
    body: str
    link: str


_PROJECT_STATUS = {
    "changes_requested": ("Your project needs changes", "A reviewer asked for changes before it can be published."),
    "approved": ("Your project was approved", "You can publish it when you are ready."),
    "published": ("Your project is live", "Customers can now find it."),
    "rejected": ("Your project was not approved", "Open the project to see the reason."),
    "suspended": ("Your project was suspended", "Customers cannot find it now. Open the project to see the reason."),
}
_ACTIONS = {
    "request_changes": "asked for changes to",
    "suspend_project": "suspended",
    "remove_review": "removed",
    "revoke_access": "withdrew access to",
    "suspend_user": "suspended",
}
_TARGETS = {"project": "your project", "release": "your release", "review": "your review", "user": "your account"}


def compose(session: Session, core: CorePlatform, event: EventEnvelope) -> tuple[Iterable[UUID], Message] | None:
    """Decide who hears about an event, and in what words. None when nobody needs to."""
    match event.event_type:
        case "project.status_changed":
            status = parse_payload(event, p.ProjectStatusChanged)
            if status.to_status not in _PROJECT_STATUS:
                return None
            subject, body = _PROJECT_STATUS[status.to_status]
            return [status.owner_id], Message("projects", subject, body, f"/projects/{status.project_id}")
        case "project.invitation_created":
            invited = parse_payload(event, p.ProjectInvitation)
            message = Message(
                "projects",
                "You were invited to a project",
                "A developer asked you to work on their project. See who it is before you accept or decline.",
                "/invitations",
            )
            return [invited.user_id], message
        case "release.published":
            release = parse_payload(event, p.ReleasePublished)
            message = Message(
                "releases",
                f"Version {release.version_label} is available",
                "Software you use has a new version.",
                f"/projects/{release.project_id}/releases/{release.release_id}",
            )
            return core.release_audience(session, release.project_id), message
        case "order.paid":
            paid = parse_payload(event, p.OrderPaid)
            message = Message(
                "orders", "Your order is confirmed", "Your access is on the order page.", f"/orders/{paid.order_id}"
            )
            return [paid.buyer_id], message
        case "order.refunded":
            refund = parse_payload(event, p.OrderRefunded)
            message = Message(
                "orders", "Your refund was issued", "Your bank decides when it arrives.", f"/orders/{refund.order_id}"
            )
            return [refund.buyer_id], message
        case "moderation.case_decided":
            decided = parse_payload(event, p.ModerationDecided)
            owner = core.owner_of(session, decided.target_type, decided.target_id)
            if decided.action == "none" or owner is None:
                return None
            target = _TARGETS[decided.target_type]
            message = Message(
                "moderation",
                f"A decision about {target}",
                f"A moderator {_ACTIONS[decided.action]} {target}. Reason: {decided.reason_code.replace('_', ' ')}. "
                f"If you disagree, you can appeal within {APPEAL_WINDOW.days} days.",
                f"/moderation/decisions/{decided.decision_id}",
            )
            return [owner], message
        case "moderation.appeal_decided":
            appeal = parse_payload(event, p.AppealDecided)
            owner = core.owner_of(session, appeal.target_type, appeal.target_id)
            if owner is None:
                return None
            target = _TARGETS[appeal.target_type]
            result = (
                f"The decision about {target} was reversed."
                if appeal.outcome == "overturned"
                else f"A second moderator reviewed the decision about {target} and kept it."
            )
            message = Message(
                "moderation", "Your appeal was reviewed", result, f"/moderation/decisions/{appeal.decision_id}"
            )
            return [owner], message
    return None


def notify(session: Session, core: CorePlatform, event: EventEnvelope) -> None:
    composed = compose(session, core, event)
    if composed is None:
        return
    audience, message = composed
    for user_id in dict.fromkeys(audience):
        opted_out = session.get(EmailOptOut, (user_id, message.category)) is not None
        for channel in ("in_app", "email"):
            if channel == "email" and opted_out:
                continue
            created = session.scalar(
                pg_insert(Notification)
                .values(
                    notification_id=uuid4(),
                    user_id=user_id,
                    event_id=event.event_id,
                    channel=channel,
                    status="sent" if channel == "in_app" else "pending",
                    category=message.category,
                    subject=message.subject,
                    body=message.body,
                    link=message.link,
                )
                .on_conflict_do_nothing()
                .returning(Notification.notification_id)
            )
            if created and channel == "email":
                outbox.publish(session, "notification.email_requested", p.NotificationRef(notification_id=created))


def notifier(core: CorePlatform) -> Consumer:
    types = frozenset(
        {
            "project.invitation_created",
            "project.status_changed",
            "release.published",
            "order.paid",
            "order.refunded",
            "moderation.case_decided",
            "moderation.appeal_decided",
        }
    )

    def handle(session: Session, event: EventEnvelope) -> None:
        if not _announced_when_applied(event):
            notify(session, core, event)

    return Consumer("notifications", types, handle)


def _announced_when_applied(event: EventEnvelope) -> bool:
    """Person 1's consumer calls `notify` for these in the transaction that carries the decision out. Before that,
    saying that something is suspended would be wrong."""
    match event.event_type:
        case "moderation.case_decided":
            return parse_payload(event, p.ModerationDecided).target_type in ("user", "project")
        case "moderation.appeal_decided":
            appeal = parse_payload(event, p.AppealDecided)
            return appeal.target_type in ("user", "project") and appeal.outcome == "overturned"
    return False


# --- email ------------------------------------------------------------------------------------------------------------


class AddressRefusedError(Exception):
    """The mail server says this recipient cannot receive mail. Retrying will not help."""


class EmailSender(Protocol):
    def send(self, message: EmailMessage) -> None: ...


@dataclass(frozen=True)
class SmtpSender:
    host: str
    port: int
    username: str | None = None
    password: str | None = None
    starttls: bool = True

    def send(self, message: EmailMessage) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=10) as smtp:
            if self.starttls:
                # Without a context, smtplib accepts any certificate, and account emails carry reset links.
                smtp.starttls(context=ssl.create_default_context())
            if self.username and self.password:
                smtp.login(self.username, self.password)
            try:
                smtp.send_message(message)
            except smtplib.SMTPRecipientsRefused as exc:
                codes = [code for code, _ in exc.recipients.values()]
                if all(500 <= code < 600 for code in codes):
                    raise AddressRefusedError from None
                raise RuntimeError(f"recipient deferred: {codes}") from None  # the original names the address


def email_sender(core: CorePlatform, sender: EmailSender, *, sent_from: str, base_url: str) -> Consumer:
    def handle(session: Session, event: EventEnvelope) -> None:
        notification_id = parse_payload(event, p.NotificationRef).notification_id
        row = session.scalar(
            select(Notification).where(Notification.notification_id == notification_id).with_for_update()
        )
        if row is None or row.status != "pending":
            return
        address = core.email_address(session, row.user_id)
        if address is None:
            row.status = "suppressed"
            return
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = sent_from, address, row.subject
        # A stable ID lets mail systems recognise the duplicate if we crash between sending and committing.
        message["Message-ID"] = f"<{row.notification_id}@notifications.startup>"
        message.set_content(f"{row.body}\n\n{base_url.rstrip('/')}{row.link}\n")
        try:
            sender.send(message)
        except AddressRefusedError:
            row.status = "failed"
            return
        row.status, row.sent_at = "sent", datetime.now(UTC)

    # 14 attempts span about two hours, long enough for most mail outages.
    return Consumer("email-sender", frozenset({"notification.email_requested"}), handle, max_attempts=14)


# --- inbox ------------------------------------------------------------------------------------------------------------


class NotificationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    notification_id: UUID
    category: Category
    subject: str
    body: str
    link: str
    created_at: datetime
    read_at: datetime | None


class Inbox(BaseModel):
    unread: int
    items: list[NotificationView]


class EmailPreferences(BaseModel):
    """Order and moderation emails cannot be turned off."""

    model_config = ConfigDict(extra="forbid")

    projects: bool = True
    releases: bool = True


def inbox(session: Session, user_id: UUID, *, unread_only: bool, page: int, page_size: int) -> Inbox:
    mine = (Notification.user_id == user_id) & (Notification.channel == "in_app")
    query = select(Notification).where(mine)
    if unread_only:
        query = query.where(Notification.read_at.is_(None))
    rows = session.scalars(
        query.order_by(Notification.created_at.desc(), Notification.notification_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    unread = session.scalar(select(func.count()).where(mine, Notification.read_at.is_(None))) or 0
    return Inbox(unread=unread, items=[NotificationView.model_validate(r) for r in rows])


def mark_read(session: Session, user_id: UUID, notification_id: UUID) -> None:
    found = session.scalar(
        update(Notification)
        .where(
            Notification.notification_id == notification_id,
            Notification.user_id == user_id,
            Notification.channel == "in_app",
        )
        .values(read_at=func.coalesce(Notification.read_at, func.now()))
        .returning(Notification.notification_id)
    )
    if found is None:
        raise ProblemError(404, "not_found", "The notification was not found.")


def get_preferences(session: Session, user_id: UUID) -> EmailPreferences:
    off = session.scalars(select(EmailOptOut.category).where(EmailOptOut.user_id == user_id)).all()
    return EmailPreferences(**dict.fromkeys(off, False))


def set_preferences(session: Session, user_id: UUID, preferences: EmailPreferences) -> EmailPreferences:
    for category, enabled in preferences.model_dump().items():
        if enabled:
            row = session.get(EmailOptOut, (user_id, category))
            if row:
                session.delete(row)
        else:
            session.execute(pg_insert(EmailOptOut).values(user_id=user_id, category=category).on_conflict_do_nothing())
    return preferences
