"""What people may download, and why.

An entitlement comes from one paid order item and ends with a full refund or a lost dispute. It covers the version that
was bought and newer ones published within its update period. It is checked again for every single download.
"""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import EntitlementChanged
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from core_api import projects
from core_api.accounts import Request
from core_api.models import (
    ArtifactReport,
    Dispute,
    Download,
    Entitlement,
    Order,
    OrderLine,
    Project,
    Release,
    Submission,
)

VALID_FOR = timedelta(minutes=5)

Reason = Literal["entitled", "team", "staff", "not_entitled", "disputed", "suspended", "not_scanned"]


class DownloadRequest(Request):
    release_id: UUID


class DownloadDecision(BaseModel):
    """Only `allowed: true` allows anything, and only for this person, this file and until `expires_at`."""

    allowed: bool
    reason: Reason
    download_id: UUID | None = Field(default=None, description="Name it in logs, so that both sides can be compared")
    project_id: UUID | None = None
    artifact_id: UUID | None = None
    sha256: str | None = Field(default=None, description="Check the file against this before sending it")
    expires_at: datetime | None = None


class OwnedVersion(BaseModel):
    release_id: UUID
    version_label: str
    published_at: datetime


class EntitlementView(BaseModel):
    entitlement_id: UUID
    order_id: UUID
    project_id: UUID
    project_title: str
    offer_name: str
    licence_code: str
    status: Literal["active", "revoked"]
    disputed: bool = Field(description="Downloads wait until the bank has decided")
    updates_until: datetime | None = Field(description="null: all later versions are included")
    created_at: datetime
    versions: list[OwnedVersion] = Field(description="Newest first. Whether a file can be sent is checked each time")


def grant(session: Session, order: Order, lines: Sequence[OrderLine]) -> None:
    """Called in the transaction that marks the order as paid, so there is never one without the other."""
    for line in lines:
        until: datetime | None = None
        if line.update_months is not None:
            until = session.scalar(select(order.created_at + func.make_interval(0, line.update_months)))
        made = Entitlement(
            user_id=order.buyer_id,
            project_id=line.project_id,
            offer_id=line.offer_id,
            order_item_id=line.order_item_id,
            release_id=line.release_id,
            updates_until=until,
        )
        session.add(made)
        session.flush()
        _announce(session, "entitlement.granted", made)


def revoke(session: Session, order_item_id: UUID, actor: UUID | str, reason: str) -> None:
    """The copies people already have stay with them. This only ends further downloads."""
    query = select(Entitlement).where(Entitlement.order_item_id == order_item_id, Entitlement.status == "active")
    found = session.scalar(query.with_for_update())
    if found is None:
        return
    found.status, found.revoked_at, found.revoked_reason = "revoked", datetime.now(UTC), reason
    audit.record(
        session,
        audit.Action.ACCESS_REVOKED,
        actor=actor,
        target_type="entitlement",
        target_id=found.entitlement_id,
        reason=reason,
    )
    _announce(session, "entitlement.revoked", found)


def _announce(session: Session, event: Literal["entitlement.granted", "entitlement.revoked"], e: Entitlement) -> None:
    payload = EntitlementChanged(
        entitlement_id=e.entitlement_id, user_id=e.user_id, project_id=e.project_id, offer_kind="source_code"
    )
    outbox.publish(session, event, payload)


def owns(session: Session, user_id: UUID, offer_ids: Iterable[UUID]) -> UUID | None:
    """The order with which this person already bought one of these offers."""
    query = (
        select(OrderLine.order_id)
        .join(Entitlement, Entitlement.order_item_id == OrderLine.order_item_id)
        .where(Entitlement.user_id == user_id, Entitlement.status == "active", Entitlement.offer_id.in_(offer_ids))
    )
    return session.scalar(query.limit(1))


def audience(session: Session, project_id: UUID) -> list[UUID]:
    """Who gets the versions published now."""
    query = select(Entitlement.user_id).where(
        Entitlement.project_id == project_id,
        Entitlement.status == "active",
        or_(Entitlement.updates_until.is_(None), Entitlement.updates_until > func.now()),
    )
    return list(session.scalars(query.distinct()))


_bought = aliased(Release)


def _covers() -> ColumnElement[bool]:
    """Joined with the bought version as `_bought` and any version of the project as Release."""
    newer = and_(
        Release.status != "draft",
        Release.published_at >= _bought.published_at,
        or_(Entitlement.updates_until.is_(None), Release.published_at <= Entitlement.updates_until),
    )
    return or_(Release.release_id == Entitlement.release_id, newer)


def _disputed() -> ColumnElement[bool]:
    """Correlated with the OrderLine of the entitlement."""
    return exists().where(Dispute.order_id == OrderLine.order_id, Dispute.status == "open")


def mine(session: Session, user: Principal, page: int, page_size: int) -> list[EntitlementView]:
    rows = session.execute(
        select(Entitlement, OrderLine, _disputed())
        .join(OrderLine, OrderLine.order_item_id == Entitlement.order_item_id)
        .where(Entitlement.user_id == user.user_id)
        .order_by(Entitlement.created_at.desc(), Entitlement.entitlement_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    versions: dict[UUID, list[OwnedVersion]] = {}
    query = (
        select(Entitlement.entitlement_id, Release)
        .join(_bought, _bought.release_id == Entitlement.release_id)
        .join(Release, Release.project_id == Entitlement.project_id)
        .where(Entitlement.entitlement_id.in_([e.entitlement_id for e, _, _ in rows]), _covers())
        .order_by(Release.published_at.desc())
    )
    for entitlement_id, release in session.execute(query):
        found = OwnedVersion(
            release_id=release.release_id,
            version_label=release.version_label,
            published_at=release.published_at,  # type: ignore[arg-type]
        )
        versions.setdefault(entitlement_id, []).append(found)
    return [
        EntitlementView(
            entitlement_id=e.entitlement_id,
            order_id=line.order_id,
            project_id=e.project_id,
            project_title=line.project_title,
            offer_name=line.offer_name,
            licence_code=line.licence_code,
            status=e.status,  # type: ignore[arg-type]
            disputed=disputed,
            updates_until=e.updates_until,
            created_at=e.created_at,
            versions=versions.get(e.entitlement_id, []),
        )
        for e, line, disputed in rows
    ]


def authorize(session: Session, user: Principal, r: DownloadRequest) -> DownloadDecision:
    """Decide about one download and record it.

    Buyers get what they bought, also after the project is archived or its owner has left, but not while a moderation
    decision holds the project or version. The team gets its own files. Staff get files that were sent for review, and
    each time is in the audit log. Nobody gets a file without a passed scan.
    """
    row = session.execute(
        select(Release, Project, ArtifactReport)
        .join(Project, Project.project_id == Release.project_id)
        .outerjoin(ArtifactReport, ArtifactReport.artifact_id == Release.artifact_id)
        .where(Release.release_id == r.release_id)
    ).one_or_none()
    if row is None:
        raise ProblemError(404, "not_found", "The version was not found.")
    release, project, file = row
    entitlement, refused = _entitlement(session, user.user_id, release, project)
    via: Reason
    if entitlement:
        via = "entitled"
    elif projects.on_team(session, user.user_id, project):
        via = "team"
    elif user.is_moderator and _was_submitted(session, release):
        via = "staff"
    else:
        return DownloadDecision(allowed=False, reason=refused)
    if file is None or file.scan_state != "passed":
        return DownloadDecision(allowed=False, reason="not_scanned")
    made = Download(
        user_id=user.user_id,
        release_id=release.release_id,
        artifact_id=file.artifact_id,
        entitlement_id=entitlement,
        via=via,
    )
    session.add(made)
    session.flush()
    if via == "staff":
        audit.record(
            session,
            audit.Action.FILE_OPENED,
            actor=user.user_id,
            target_type="release",
            target_id=release.release_id,
            details={"download_id": made.download_id},
        )
    return DownloadDecision(
        allowed=True,
        reason=via,
        download_id=made.download_id,
        project_id=project.project_id,
        artifact_id=file.artifact_id,
        sha256=file.sha256,
        expires_at=datetime.now(UTC) + VALID_FOR,
    )


def _entitlement(session: Session, user_id: UUID, release: Release, project: Project) -> tuple[UUID | None, Reason]:
    # Locked, so that a refund that is being completed is either seen here or ends after this decision.
    rows = session.execute(
        select(Entitlement.entitlement_id, _disputed())
        .join(OrderLine, OrderLine.order_item_id == Entitlement.order_item_id)
        .join(_bought, _bought.release_id == Entitlement.release_id)
        .join(Release, Release.project_id == Entitlement.project_id)
        .where(Entitlement.user_id == user_id, Entitlement.status == "active")
        .where(Release.release_id == release.release_id, _covers())
        .with_for_update(read=True, of=Entitlement)
    ).all()
    if not rows:
        return None, "not_entitled"
    if "suspended" in (project.status, release.status):
        return None, "suspended"
    return next(((found, "entitled") for found, disputed in rows if not disputed), (None, "disputed"))


def _was_submitted(session: Session, release: Release) -> bool:
    sent = exists().where(Submission.release_id == release.release_id)
    return release.status != "draft" or bool(session.scalar(select(sent)))
