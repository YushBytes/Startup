"""Carries out suspension decisions made in Person 4's module, and undoes them after a successful appeal.

The account change, its audit entry, the end of the sessions and the notice share the worker's transaction. Either all
of them happen or none, and then the worker tries again.
"""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import AppealDecided, ModerationDecided
from platform_ops.moderation import Appeal, Case, Decision
from platform_ops.outbox import EventDelivery, OutboxEvent
from platform_ops.worker import PermanentError
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from core_api import accounts
from core_api.models import Suspension, User

CONSUMER = "core"


class Enforcement(BaseModel):
    decision_id: UUID
    user_id: UUID
    step: Literal["suspend", "reinstate"]
    # not_applied: the account was already closed for good, so there was nothing to suspend.
    state: Literal["pending", "failed", "completed", "not_applied"]
    attempts: int
    account_status: str


def _recorded(session: Session, decision_id: UUID) -> tuple[Decision, Case, str | None] | None:
    query = (
        select(Decision, Case, Appeal.outcome)
        .join(Case, Case.case_id == Decision.case_id)
        .outerjoin(Appeal, Appeal.decision_id == Decision.decision_id)
        .where(Decision.decision_id == decision_id, Decision.action == "suspend_user", Case.target_type == "user")
    )
    row = session.execute(query).one_or_none()
    return (row[0], row[1], row[2]) if row else None


def suspend(session: Session, d: ModerationDecided) -> bool:
    """Returns whether the account is now suspended, so that the person can be told."""
    user = accounts.get_user(session, d.target_id, lock=True)  # makes copies of an event wait for each other
    done = session.get(Suspension, d.decision_id)
    if done:
        return False
    found = _recorded(session, d.decision_id)
    if found is None or found[1].target_id != d.target_id:
        raise PermanentError("no matching suspension decision is recorded")
    decider = session.get(User, found[0].decided_by)
    if decider is None or decider.staff_role != "administrator" or decider.status != "active":
        raise PermanentError("the person who decided is not an active administrator")
    if user.status == "erased" or user.deletion_requested_at:
        session.add(Suspension(decision_id=d.decision_id, user_id=user.user_id))
        return False
    # A second decision holds the account too. An account that an administrator suspended by hand stays theirs to open.
    earlier = _holding(session, user.user_id)
    previous = earlier.previous_status if earlier else user.status
    changed = accounts.set_status(session, decider.user_id, user.user_id, "suspended", found[0].reason_code)
    holds = changed or earlier is not None
    session.add(
        Suspension(decision_id=d.decision_id, user_id=user.user_id, previous_status=previous, holds=holds),
    )
    return True


def reinstate(session: Session, d: AppealDecided) -> bool:
    """Undo an overturned decision, unless another decision or an administrator keeps the account suspended."""
    user = accounts.get_user(session, d.target_id, lock=True)
    found = _recorded(session, d.decision_id)
    if found is None or found[1].target_id != d.target_id or found[2] != "overturned":
        raise PermanentError("no matching overturned decision is recorded")
    suspension = session.get(Suspension, d.decision_id)
    if suspension is None:  # the appeal came first: `suspend` finds this row and does nothing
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
        raise ProblemError(404, "not_found", "The suspension decision was not found.")
    _, case, outcome = found
    undo = outcome == "overturned"
    suspension = session.get(Suspension, decision_id)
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
    if suspension and (suspension.reversed_at if undo else True):
        progress = "completed" if undo or suspension.previous_status else "not_applied"
    else:
        progress = "failed" if delivery and delivery.status == "dead" else "pending"
    return Enforcement(
        decision_id=decision_id,
        user_id=case.target_id,
        step="reinstate" if undo else "suspend",
        state=progress,
        attempts=delivery.attempts if delivery else 0,
        account_status=accounts.get_user(session, case.target_id).status,
    )
