"""The states of a project and the only ways between them.

Everything that changes a project's status goes through `set_status`, whoever asks: its team, a reviewer, moderation or
the deletion of the owner's account. Callers hold the lock on the project.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from common_utils.web import ProblemError
from event_contracts.payloads import ProjectRef, ProjectStatus, ProjectStatusChanged
from platform_ops import audit, outbox
from sqlalchemy import delete, func, null, select, update
from sqlalchemy.orm import Session

from core_api.models import (
    OPEN_SUBMISSION,
    AnalysisRun,
    Collaborator,
    Invitation,
    Offer,
    Project,
    Proposal,
    Question,
    Release,
    Restriction,
    Submission,
)

REVIEWING = ("submitted", "under_review", "approved")
TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"submitted", "published", "suspended", "archived"}),
    "submitted": frozenset({"under_review", "draft", "published", "suspended"}),
    "under_review": frozenset({"approved", "changes_requested", "rejected", "draft", "published", "suspended"}),
    "approved": frozenset({"published", "draft", "suspended"}),
    "changes_requested": frozenset({"submitted", "published", "suspended", "archived"}),
    "published": frozenset({"changes_requested", "suspended", "archived"}),
    "rejected": frozenset({"suspended", "archived"}),
    "suspended": frozenset({"draft", "changes_requested", "published", "rejected", "archived"}),
    "archived": frozenset({"draft", "rejected", "suspended"}),
}
CLOSED_TITLE = "Deleted project"


def ref(project: Project) -> ProjectRef:
    return ProjectRef(project_id=project.project_id, owner_id=project.owner_id)


def set_status(session: Session, project: Project, to: ProjectStatus, reason_code: str | None = None) -> None:
    before = project.status
    if to not in TRANSITIONS[before]:
        raise ProblemError(409, "invalid_transition", f"A project that is {before} cannot become {to}.")
    project.status = to
    outbox.publish(
        session,
        "project.status_changed",
        ProjectStatusChanged(
            **ref(project).model_dump(),
            from_status=cast(ProjectStatus, before),
            to_status=to,
            reason_code=reason_code,
        ),
    )


def changed(session: Session, project: Project) -> None:
    """Tell the search index that something it shows is different."""
    if project.status == "published":
        outbox.publish(session, "project.updated", ref(project))


def owner_changed(session: Session, user_id: UUID) -> None:
    """The developer's name or account status decides what search shows about their projects."""
    for project in session.scalars(select(Project).where(Project.owner_id == user_id, Project.status == "published")):
        changed(session, project)


def open_submission(session: Session, project_id: UUID) -> Submission | None:
    query = select(Submission).where(Submission.project_id == project_id, Submission.status.in_(OPEN_SUBMISSION))
    return session.scalar(query)


# --- moderation -------------------------------------------------------------------------------------------------------


def _holding(session: Session, project_id: UUID) -> Restriction | None:
    """The oldest suspension in force. A request for changes is no suspension: what it left behind comes back after."""
    query = select(Restriction).where(
        Restriction.project_id == project_id, Restriction.holds, Restriction.action == "suspend_project"
    )
    return session.scalars(query.order_by(Restriction.created_at).limit(1)).first()


def suspend(session: Session, project: Project, reason_code: str, decision_id: UUID | None = None) -> None:
    """Take the project down. Several decisions can hold it, and it comes back when the last one is lifted."""
    earlier = _holding(session, project.project_id)
    if submission := open_submission(session, project.project_id):
        submission.status = "withdrawn"  # a review does not go on afterwards; the owner submits again
    resting = "draft" if project.status in REVIEWING else project.status
    session.add(
        Restriction(
            restriction_id=decision_id or uuid4(),
            project_id=project.project_id,
            action="suspend_project",
            by_hand=decision_id is None,
            previous_status=earlier.previous_status if earlier else resting,
            holds=True,
        )
    )
    if project.status != "suspended":
        set_status(session, project, "suspended", reason_code)
    session.flush()


def lift(session: Session, project: Project, restriction: Restriction, reason_code: str) -> None:
    """Undo one restriction. Text that was not reviewed stays apart, so nothing new goes live here."""
    held, restriction.holds, restriction.reversed_at = restriction.holds, False, datetime.now(UTC)
    session.flush()
    before = cast(ProjectStatus | None, restriction.previous_status)
    if before is None or not held:
        return
    if restriction.action == "suspend_project":
        if project.status == "suspended" and _holding(session, project.project_id) is None:
            set_status(session, project, "archived" if project.closed_at else before, reason_code)
    elif project.status == "suspended":  # the reversal counts from when the suspension ends
        later = update(Restriction).where(
            Restriction.project_id == project.project_id,
            Restriction.release_id.is_(None),
            Restriction.holds,
            Restriction.previous_status == "changes_requested",
        )
        session.execute(later.values(previous_status=before))
    elif project.closed_at is None and project.status in ("draft", "changes_requested", *REVIEWING):
        set_status(session, project, before, reason_code)


def lift_all(session: Session, project: Project, reason_code: str) -> None:
    rows = session.scalars(
        select(Restriction).where(
            Restriction.project_id == project.project_id, Restriction.holds, Restriction.action == "suspend_project"
        )
    ).all()
    for row in rows:
        lift(session, project, row, reason_code)


# --- the end of an account --------------------------------------------------------------------------------------------


def empty_if_unshared(session: Session, project: Project) -> None:
    """A closed project keeps its text only while someone still works with it."""
    if project.closed_at is None or session.scalar(
        select(Collaborator.user_id).where(Collaborator.project_id == project.project_id).limit(1)
    ):
        return
    project.title, project.slug = CLOSED_TITLE, f"deleted-{project.project_id}"
    project.summary = project.description = ""
    project.category = project.project_type = None
    project.tags, project.platforms, project.pending_changes = [], [], {}
    for table in (Proposal, Question, AnalysisRun):
        session.execute(delete(table).where(table.project_id == project.project_id))
    of_project = {"project_id": project.project_id}
    session.execute(
        update(Submission).filter_by(**of_project).values(content={}, note="", evidence="", offers=[], release=null())
    )
    session.execute(update(Release).filter_by(**of_project).values(notes="", declared_systems=[]))
    session.execute(update(Offer).filter_by(**of_project).values(name="", licence_text="", support="", hosted_url=None))


def leave(session: Session, user_id: UUID, projects: Sequence[Project]) -> None:
    """End the person's memberships and close what they own. No project is deleted."""
    owned = [project.project_id for project in projects if project.owner_id == user_id]
    session.execute(delete(Collaborator).where(Collaborator.user_id == user_id))
    session.execute(delete(Invitation).where((Invitation.user_id == user_id) | Invitation.project_id.in_(owned)))
    for project in projects:
        if project.owner_id == user_id:
            _close(session, project)
        empty_if_unshared(session, project)


def _close(session: Session, project: Project) -> None:
    if submission := open_submission(session, project.project_id):
        submission.status = "withdrawn"
        if project.status in REVIEWING:
            set_status(session, project, "draft", "owner_deleted")
    if project.status not in ("archived", "suspended"):
        set_status(session, project, "archived", "owner_deleted")
    # Sales end. Versions stay, because customers keep what they bought.
    selling = update(Offer).where(Offer.project_id == project.project_id, Offer.status != "retired")
    session.execute(selling.values(status="retired", retired_at=func.now()))
    project.closed_at = datetime.now(UTC)
    audit.record(
        session,
        audit.Action.PROJECT_TEAM_CHANGED,
        actor="system",
        target_type="project",
        target_id=project.project_id,
        reason="the owner's account was deleted",
        details={"change": "closed"},
    )
