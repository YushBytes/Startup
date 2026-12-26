"""Append-only record of sensitive actions. The database refuses updates and deletes (see migration 0004)."""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from common_utils.correlation import current_correlation_id
from common_utils.db import Base
from common_utils.logs import redact
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Identity, Index, func, insert, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column


class Action(StrEnum):
    # Recorded by Person 1's services
    ACCOUNT_STATUS_CHANGED = "account.status_changed"
    ACCOUNT_ROLES_CHANGED = "account.roles_changed"
    ACCOUNT_PASSWORD_CHANGED = "account.password_changed"  # noqa: S105
    ACCOUNT_EMAIL_CHANGED = "account.email_changed"
    ACCOUNT_MFA_CHANGED = "account.mfa_changed"
    ACCOUNT_GITHUB_CHANGED = "account.github_changed"
    DEVELOPER_VERIFICATION_CHANGED = "developer.verification_changed"
    PROJECT_TEAM_CHANGED = "project.team_changed"
    PROJECT_DECIDED = "project.decided"
    RELEASE_CHANGED = "release.changed"
    PAYOUT_CHANGED = "payout.changed"
    ACCESS_REVOKED = "access.revoked"
    ADMIN_OVERRIDE = "admin.override"
    FILE_OPENED = "file.opened"
    # Recorded by this module
    CASE_ASSIGNED = "moderation.case_assigned"
    CASE_DECIDED = "moderation.case_decided"
    APPEAL_DECIDED = "moderation.appeal_decided"
    DATASET_EXPORTED = "dataset.exported"
    HOLD_PLACED = "legal_hold.placed"
    HOLD_RELEASED = "legal_hold.released"
    DATA_ERASED = "user.data_erased"
    EVENTS_REPLAYED = "events.replayed"
    EVENTS_REQUEUED = "events.requeued"


class AuditEntry(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now())
    actor: Mapped[str]
    action: Mapped[str]
    target_type: Mapped[str]
    target_id: Mapped[str]
    reason: Mapped[str | None]
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    correlation_id: Mapped[UUID | None]

    __table_args__ = (
        Index(None, "target_id", "id"),
        Index(None, "actor", "id"),
        Index(None, "occurred_at"),
    )


def record(
    session: Session,
    action: Action,
    *,
    actor: UUID | str,
    target_type: str,
    target_id: UUID | str,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Write an entry in the caller's transaction, so an action cannot commit without its audit record.

    `actor` is a user ID, or a name such as "cli:asha" for a person working outside the application.
    """
    session.execute(
        insert(AuditEntry).values(
            action=action,
            actor=str(actor),
            target_type=target_type,
            target_id=str(target_id),
            reason=reason,
            details={k: redact(k, v) for k, v in (details or {}).items()},
            correlation_id=current_correlation_id(),
        )
    )


class AuditView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    occurred_at: datetime
    actor: str
    action: str
    target_type: str
    target_id: str
    reason: str | None
    details: dict[str, Any]
    correlation_id: UUID | None


def find(
    session: Session,
    *,
    action: Action | None = None,
    actor: str | None = None,
    target_id: str | None = None,
    before: int | None = None,
    limit: int = 50,
) -> list[AuditView]:
    query = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(limit)
    if action:
        query = query.where(AuditEntry.action == action)
    if actor:
        query = query.where(AuditEntry.actor == actor)
    if target_id:
        query = query.where(AuditEntry.target_id == target_id)
    if before:
        query = query.where(AuditEntry.id < before)
    return [AuditView.model_validate(e) for e in session.scalars(query)]
