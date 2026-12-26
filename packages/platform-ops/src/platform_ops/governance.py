"""Retention, erasure, personal data export and legal holds for the data this module stores.

docs/data-inventory.md lists every table with its purpose and retention period.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from common_utils.db import Base
from common_utils.web import ProblemError
from event_contracts import EventEnvelope, parse_payload
from event_contracts.payloads import ErasureCompleted, UserRef
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import CheckConstraint, CursorResult, Index, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from platform_ops import audit, outbox
from platform_ops.analytics import AnalyticsEvent, Consent, Pseudonymizer, get_consent
from platform_ops.moderation import Appeal, Report
from platform_ops.notifications import EmailOptOut, Notification, get_preferences
from platform_ops.periodic import Task
from platform_ops.worker import Consumer

log = logging.getLogger(__name__)


class LegalHold(Base):
    __tablename__ = "legal_holds"

    hold_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID]
    actor: Mapped[str] = mapped_column(comment="The user's analytics pseudonym")
    reason: Mapped[str]
    placed_by: Mapped[UUID]
    placed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    released_at: Mapped[datetime | None]

    __table_args__ = (Index("ix_legal_holds_active", "user_id", postgresql_where=text("released_at IS NULL")),)


class ErasureRequest(Base):
    """Kept as proof that a request was carried out. Holds only the account's former ID."""

    __tablename__ = "erasure_requests"

    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    status: Mapped[str]
    requested_at: Mapped[datetime] = mapped_column(server_default=func.now())
    completed_at: Mapped[datetime | None]

    __table_args__ = (CheckConstraint("status IN ('held', 'done')", name="status"),)


# --- retention --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Retention:
    table: str
    days: int
    sql: str  # receives :before; must spare people under a legal hold


_NO_HOLDS = "NOT EXISTS (SELECT 1 FROM legal_holds WHERE released_at IS NULL)"

RETENTION = [
    Retention(
        "outbox_events",
        90,
        f"""DELETE FROM outbox_events o WHERE created_at < :before AND dispatched_at IS NOT NULL AND {_NO_HOLDS}
            AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id = o.event_id AND d.status <> 'done')""",
    ),
    Retention("search_queries", 90, "DELETE FROM search_queries WHERE created_at < :before"),
    Retention(
        "notifications",
        365,
        """DELETE FROM notifications WHERE created_at < :before
           AND user_id NOT IN (SELECT user_id FROM legal_holds WHERE released_at IS NULL)""",
    ),
    Retention(
        "analytics_events",
        400,
        """DELETE FROM analytics_events WHERE occurred_at < :before AND name NOT IN ('purchase', 'refund', 'dispute')
           AND (actor IS NULL OR actor NOT IN (SELECT actor FROM legal_holds WHERE released_at IS NULL))""",
    ),
    Retention(
        "moderation_reports",
        730,
        """UPDATE moderation_reports r SET details = '', evidence_urls = '{}', reporter_id = NULL
           WHERE created_at < :before AND takedown IS NULL AND (details <> '' OR reporter_id IS NOT NULL)
           AND EXISTS (SELECT 1 FROM moderation_cases c WHERE c.case_id = r.case_id AND c.status = 'decided')
           AND (reporter_id IS NULL OR reporter_id NOT IN (SELECT user_id FROM legal_holds WHERE released_at IS NULL))
        """,
    ),
    Retention("audit_log", 2555, f"DELETE FROM audit_log WHERE occurred_at < :before AND {_NO_HOLDS}"),
]


def apply_retention(session: Session) -> dict[str, int]:
    session.execute(text("SET LOCAL app.audit_maintenance = 'on'"))
    removed = {}
    for rule in RETENTION:
        before = session.scalar(select(func.now() - timedelta(days=rule.days)))
        result = session.execute(text(rule.sql), {"before": before})
        assert isinstance(result, CursorResult)  # noqa: S101
        removed[rule.table] = result.rowcount
    session.execute(text("SET LOCAL app.audit_maintenance = 'off'"))
    log.info("retention applied", extra={"removed": removed})
    return removed


def _retention(session: Session) -> None:
    apply_retention(session)


def tasks() -> list[Task]:
    return [Task("retention", timedelta(days=1), _retention)]


# --- legal holds ------------------------------------------------------------------------------------------------------


class HoldRequest(BaseModel):
    user_id: UUID
    reason: str = Field(min_length=5, max_length=500, description="A case reference, not the details")


class HoldView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    hold_id: UUID
    user_id: UUID
    reason: str
    placed_by: UUID
    placed_at: datetime
    released_at: datetime | None


def _lock_user(session: Session, user_id: UUID) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(4005, hashtext(:u))"), {"u": str(user_id)})


def _is_held(session: Session, user_id: UUID) -> bool:
    active = select(LegalHold.hold_id).where(LegalHold.user_id == user_id, LegalHold.released_at.is_(None))
    return session.scalar(active.limit(1)) is not None


def place_hold(session: Session, pseudonym: Pseudonymizer, admin: UUID, r: HoldRequest) -> HoldView:
    _lock_user(session, r.user_id)
    hold = LegalHold(user_id=r.user_id, actor=pseudonym(r.user_id), reason=r.reason, placed_by=admin)
    session.add(hold)
    session.flush()
    session.refresh(hold)
    audit.record(
        session, audit.Action.HOLD_PLACED, actor=admin, target_type="user", target_id=r.user_id, reason=r.reason
    )
    return HoldView.model_validate(hold)


def release_hold(session: Session, pseudonym: Pseudonymizer, admin: UUID, hold_id: UUID) -> HoldView:
    """Release a hold, and carry out an erasure that was waiting for it."""
    hold = session.get(LegalHold, hold_id, with_for_update=True)
    if hold is None or hold.released_at is not None:
        raise ProblemError(404, "not_found", "No active hold with this ID.")
    _lock_user(session, hold.user_id)
    hold.released_at = session.scalar(select(func.now()))
    session.flush()
    audit.record(session, audit.Action.HOLD_RELEASED, actor=admin, target_type="user", target_id=hold.user_id)
    waiting = session.get(ErasureRequest, hold.user_id)
    if waiting and waiting.status == "held":
        erase(session, pseudonym, hold.user_id)
    return HoldView.model_validate(hold)


def active_holds(session: Session) -> list[HoldView]:
    rows = session.scalars(select(LegalHold).where(LegalHold.released_at.is_(None)).order_by(LegalHold.placed_at))
    return [HoldView.model_validate(r) for r in rows]


# --- erasure and export -----------------------------------------------------------------------------------------------


def erase(session: Session, pseudonym: Pseudonymizer, user_id: UUID) -> None:
    """Remove a person from this module's data. Takedown notices and the audit log stay, as legal records."""
    _lock_user(session, user_id)
    held = _is_held(session, user_id)
    values = {"status": "held" if held else "done", "completed_at": None if held else func.now()}
    session.execute(
        insert(ErasureRequest)
        .values(user_id=user_id, **values)
        .on_conflict_do_update(index_elements=["user_id"], set_=values)
    )
    if held:
        log.warning("erasure waits for a legal hold", extra={"user_id": user_id})
        return
    session.execute(delete(Notification).where(Notification.user_id == user_id))
    session.execute(delete(EmailOptOut).where(EmailOptOut.user_id == user_id))
    session.execute(delete(Consent).where(Consent.user_id == user_id))
    actor = pseudonym(user_id)
    session.execute(update(AnalyticsEvent).where(AnalyticsEvent.actor == actor).values(actor=None))
    session.execute(
        update(Report)
        .where(Report.reporter_id == user_id, Report.takedown.is_(None))
        .values(reporter_id=None, details="", evidence_urls=[])
    )
    session.execute(update(Report).where(Report.reporter_id == user_id).values(reporter_id=None))
    session.execute(update(Appeal).where(Appeal.appellant_id == user_id).values(appellant_id=None, statement=""))
    audit.record(
        session, audit.Action.DATA_ERASED, actor="system", target_type="user", target_id=user_id, reason="user request"
    )
    outbox.publish(session, "user.data_erased", ErasureCompleted(user_id=user_id, module="platform_ops"))


def consumer(pseudonym: Pseudonymizer) -> Consumer:
    def handle(session: Session, event: EventEnvelope) -> None:
        erase(session, pseudonym, parse_payload(event, UserRef).user_id)

    return Consumer("erasure", frozenset({"user.deletion_requested"}), handle)


def export_person(session: Session, pseudonym: Pseudonymizer, user_id: UUID) -> dict[str, Any]:
    """Everything this module stores about one person, for that person."""

    def rows(entity: type[Base], condition: Any, *hidden: str) -> list[dict[str, Any]]:
        names = [c.key for c in entity.__table__.columns if c.key not in hidden]
        return [{n: getattr(r, n) for n in names} for r in session.scalars(select(entity).where(condition))]

    return {
        "notifications": rows(Notification, Notification.user_id == user_id),
        "email_preferences": get_preferences(session, user_id).model_dump(),
        "consent": get_consent(session, user_id).model_dump(),
        "activity": rows(AnalyticsEvent, AnalyticsEvent.actor == pseudonym(user_id), "actor"),
        "reports": rows(Report, Report.reporter_id == user_id),
        "appeals": rows(Appeal, Appeal.appellant_id == user_id, "decided_by", "note"),
    }
