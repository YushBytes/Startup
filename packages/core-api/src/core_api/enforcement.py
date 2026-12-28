"""Carries out decisions made in Person 4's module about people and projects, and undoes them after an appeal.

The change, its audit entry and the notice share the worker's transaction. Either all
of them happen or none, and then the worker tries again.
"""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import AppealDecided, ModerationAction, ModerationDecided, TargetType
from platform_ops.moderation import Appeal, Case, Decision
from platform_ops.outbox import EventDelivery, OutboxEvent
from platform_ops.worker import PermanentError
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from core_api import accounts, lifecycle, releases
from core_api.models import Project, Release, Restriction, Suspension, User

CONSUMER = "core"


# What is carried out here, and who may decide it
ACTIONS: dict[tuple[str, str], tuple[str, ...]] = {
    ("user", "suspend_user"): ("administrator",),
    ("project", "suspend_project"): ("moderator", "administrator"),
    ("project", "request_changes"): ("moderator", "administrator"),
    ("release", "revoke_access"): ("moderator", "administrator"),
    ("release", "request_changes"): ("moderator", "administrator"),
}


class Enforcement(BaseModel):
    decision_id: UUID
    target_type: TargetType
    target_id: UUID
    action: ModerationAction
    step: Literal["apply", "reverse"]
    # not_applied: there was nothing to do, for example because the account was already closed for good.
    state: Literal["pending", "failed", "completed", "not_applied"]
    attempts: int
    target_status: str


def _recorded(session: Session, decision_id: UUID) -> tuple[Decision, Case, str | None] | None:
    query = (
        select(Decision, Case, Appeal.outcome)
        .join(Case, Case.case_id == Decision.case_id)
        .outerjoin(Appeal, Appeal.decision_id == Decision.decision_id)
        .where(Decision.decision_id == decision_id)
    )
    row = session.execute(query).one_or_none()
    return (row[0], row[1], row[2]) if row and (row[1].target_type, row[0].action) in ACTIONS else None


def _matching(session: Session, d: ModerationDecided | AppealDecided) -> tuple[Decision, str | None]:
    """The decision this event is about. An event alone is no reason to act."""
    found = _recorded(session, d.decision_id)
    if found is None or (found[0].action, found[1].target_type, found[1].target_id) != (
        d.action,
        d.target_type,
        d.target_id,
    ):
        raise PermanentError("no matching decision is recorded")
    return found[0], found[2]


def _decider(session: Session, decision: Decision, d: ModerationDecided) -> User:
    decider = session.get(User, decision.decided_by)
    allowed = ACTIONS[d.target_type, d.action]
    if decider is None or decider.staff_role not in allowed or decider.status != "active":
        raise PermanentError(f"the person who decided is not an active {' or '.join(allowed)}")
    return decider


def apply(session: Session, d: ModerationDecided) -> bool:
    """Returns whether something changed, so that the person can be told."""
    if (d.target_type, d.action) not in ACTIONS:
        return False
    return _suspend_user(session, d) if d.target_type == "user" else _restrict_project(session, d)


def reverse(session: Session, d: AppealDecided) -> bool:
    if d.outcome != "overturned" or (d.target_type, d.action) not in ACTIONS:
        return False
    return _reinstate_user(session, d) if d.target_type == "user" else _free_project(session, d)


def _target(session: Session, d: ModerationDecided | AppealDecided) -> tuple[Project, Release | None]:
    release = session.get(Release, d.target_id) if d.target_type == "release" else None
    project_id = release.project_id if release else d.target_id
    project = session.get(Project, project_id, with_for_update=True)  # copies of an event wait for each other
    if project is None:
        raise PermanentError("no matching decision is recorded")
    if release:
        session.refresh(release)  # it may have changed while this waited for the lock
    return project, release


def _restrict_project(session: Session, d: ModerationDecided) -> bool:
    project, release = _target(session, d)
    decision, _ = _matching(session, d)
    if session.get(Restriction, d.decision_id):
        return False
    _decider(session, decision, d)
    if release:
        return releases.restrict(session, project, release, d.action, d.decision_id)
    if d.action == "suspend_project":
        lifecycle.suspend(session, project, decision.reason_code, d.decision_id)
        return True
    live = project.status == "published"
    session.add(
        Restriction(
            restriction_id=d.decision_id,
            project_id=project.project_id,
            action=d.action,
            previous_status=project.status if live else None,
            holds=live,
        )
    )
    if live:
        if submission := lifecycle.open_submission(session, project.project_id):
            submission.status = "withdrawn"
        lifecycle.set_status(session, project, "changes_requested", decision.reason_code)
    return live


def _free_project(session: Session, d: AppealDecided) -> bool:
    project, release = _target(session, d)
    if _matching(session, d)[1] != "overturned":
        raise PermanentError("no matching overturned decision is recorded")
    restriction = session.get(Restriction, d.decision_id)
    if restriction is None:  # the appeal came first: `_restrict_project` finds this row and does nothing
        restriction = Restriction(
            restriction_id=d.decision_id,
            project_id=project.project_id,
            release_id=release.release_id if release else None,
            action=d.action,
        )
        session.add(restriction)
    elif restriction.reversed_at:
        return False
    if release:
        releases.lift(session, project, release, restriction)
    else:
        lifecycle.lift(session, project, restriction, "appeal_overturned")
    return True


def _suspend_user(session: Session, d: ModerationDecided) -> bool:
    user = accounts.get_user(session, d.target_id, lock=True)  # makes copies of an event wait for each other
    decision, _ = _matching(session, d)
    if session.get(Suspension, d.decision_id):
        return False
    decider = _decider(session, decision, d)
    if user.status == "erased" or user.deletion_requested_at:
        session.add(Suspension(decision_id=d.decision_id, user_id=user.user_id))
        return False
    # A second decision holds the account too. An account that an administrator suspended by hand stays theirs to open.
    earlier = _holding(session, user.user_id)
    previous = earlier.previous_status if earlier else user.status
    changed = accounts.set_status(session, decider.user_id, user.user_id, "suspended", decision.reason_code)
    holds = changed or earlier is not None
    session.add(
        Suspension(decision_id=d.decision_id, user_id=user.user_id, previous_status=previous, holds=holds),
    )
    return True


def _reinstate_user(session: Session, d: AppealDecided) -> bool:
    """Undo an overturned decision, unless another decision or an administrator keeps the account suspended."""
    user = accounts.get_user(session, d.target_id, lock=True)
    if _matching(session, d)[1] != "overturned":
        raise PermanentError("no matching overturned decision is recorded")
    suspension = session.get(Suspension, d.decision_id)
    if suspension is None:  # the appeal came first: `_suspend_user` finds this row and does nothing
        suspension = Suspension(decision_id=d.decision_id, user_id=user.user_id)
        session.add(suspension)
    elif suspension.reversed_at:
        return False
    held, suspension.holds, suspension.reversed_at = suspension.holds, False, datetime.now(UTC)
    session.flush()
    if held and user.status == "suspended" and _holding(session, user.user_id) is None:
        accounts.set_status(
            session, "moderation", user.user_id, suspension.previous_status or "active", "appeal_overturned"
        )
    return True


def _holding(session: Session, user_id: UUID) -> Suspension | None:
    return session.scalars(select(Suspension).where(Suspension.user_id == user_id, Suspension.holds).limit(1)).first()


def state(session: Session, decision_id: UUID) -> Enforcement:
    """How far a decision got. The decision itself says only what was decided."""
    found = _recorded(session, decision_id)
    if found is None:
        raise ProblemError(404, "not_found", "No decision that is carried out here has this ID.")
    decision, case, outcome = found
    undo = outcome == "overturned"
    done: Suspension | Restriction | None
    if case.target_type == "user":
        done = session.get(Suspension, decision_id)
        status = accounts.get_user(session, case.target_id).status
    else:
        done = session.get(Restriction, decision_id)
        if case.target_type == "release":
            status = session.get_one(Release, case.target_id).status
        else:
            status = session.get_one(Project, case.target_id).status

    delivery = session.scalar(
        select(EventDelivery)
        .join(OutboxEvent, OutboxEvent.event_id == EventDelivery.event_id)
        .where(
            EventDelivery.consumer == CONSUMER,
            OutboxEvent.event_type == ("moderation.appeal_decided" if undo else "moderation.case_decided"),
            OutboxEvent.payload["decision_id"].astext == str(decision_id),
        )
        .order_by(EventDelivery.id.desc())
        .limit(1)
    )
    progress: Literal["pending", "failed", "completed", "not_applied"]
    if done and (done.reversed_at if undo else True):
        progress = "completed" if undo or done.previous_status else "not_applied"
    else:
        progress = "failed" if delivery and delivery.status == "dead" else "pending"
    return Enforcement(
        decision_id=decision_id,
        target_type=case.target_type,  # type: ignore[arg-type]  # one of ACTIONS
        target_id=case.target_id,
        action=decision.action,  # type: ignore[arg-type]
        step="reverse" if undo else "apply",
        state=progress,
        attempts=delivery.attempts if delivery else 0,
        target_status=status,
    )
