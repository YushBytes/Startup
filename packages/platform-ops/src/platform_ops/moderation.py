"""Reports, takedown notices, cases, decisions and appeals.

A person makes every decision. Report volume only raises a case's priority. This module records and announces
decisions; Person 1's services apply them when they receive `moderation.case_decided`.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self
from uuid import UUID, uuid4

from common_utils.db import Base
from common_utils.web import ProblemError
from event_contracts.payloads import AppealDecided, ModerationAction, ModerationDecided, TargetType
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from platform_ops import audit, outbox
from platform_ops.ports import CorePlatform, Principal

ReasonCode = Literal[
    "malware",
    "illegal_content",
    "copyright",
    "privacy",
    "abuse",
    "misleading",
    "review_manipulation",
    "spam",
    "broken",
    "other",
]
CaseStatus = Literal["open", "in_review", "decided"]

PRIORITY: dict[ReasonCode, int] = {"malware": 3, "illegal_content": 3, "copyright": 2, "privacy": 2, "abuse": 2}
MANY_REPORTERS = 5
REPORTS_PER_DAY = 20
APPEAL_WINDOW = timedelta(days=30)
ALLOWED_ACTIONS: dict[TargetType, set[ModerationAction]] = {
    "project": {"none", "request_changes", "suspend_project"},
    "release": {"none", "request_changes", "revoke_access"},
    "review": {"none", "remove_review"},
    "user": {"none", "suspend_user"},
}
ADMINISTRATOR_ACTIONS: set[ModerationAction] = {"suspend_user"}


class Case(Base):
    __tablename__ = "moderation_cases"

    case_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    target_type: Mapped[str]
    target_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(server_default="open")
    priority: Mapped[int]
    assigned_to: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('open', 'in_review', 'decided')", name="status"),
        Index(
            "uq_moderation_cases_active_target",
            "target_type",
            "target_id",
            unique=True,
            postgresql_where=text("status <> 'decided'"),
        ),
        Index("ix_moderation_cases_queue", "status", text("priority DESC"), "created_at"),
    )


class Report(Base):
    __tablename__ = "moderation_reports"

    report_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_id: Mapped[UUID] = mapped_column(ForeignKey(Case.case_id))
    reporter_id: Mapped[UUID | None] = mapped_column(comment="Null once the reporter's data is erased")
    reason_code: Mapped[str]
    details: Mapped[str]
    evidence_urls: Mapped[list[str]] = mapped_column(ARRAY(Text))
    takedown: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (UniqueConstraint("case_id", "reporter_id"), Index(None, "reporter_id", "created_at"))


class Decision(Base):
    __tablename__ = "moderation_decisions"

    decision_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_id: Mapped[UUID] = mapped_column(ForeignKey(Case.case_id), unique=True)
    decided_by: Mapped[UUID]
    action: Mapped[str]
    reason_code: Mapped[str]
    note: Mapped[str] = mapped_column(comment="Internal; never shown to the owner or reporter")
    decided_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Appeal(Base):
    __tablename__ = "moderation_appeals"

    decision_id: Mapped[UUID] = mapped_column(ForeignKey(Decision.decision_id), primary_key=True)
    appellant_id: Mapped[UUID | None]
    statement: Mapped[str]
    outcome: Mapped[str | None]
    decided_by: Mapped[UUID | None]
    note: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    decided_at: Mapped[datetime | None]

    __table_args__ = (CheckConstraint("outcome IN ('upheld', 'overturned')", name="outcome"),)


# --- request and response models --------------------------------------------------------------------------------------


class Takedown(BaseModel):
    """What a rights holder states. Recording it is not a legal conclusion."""

    claimant_name: str = Field(min_length=1, max_length=200)
    claimant_contact: str = Field(min_length=3, max_length=320)
    work: str = Field(min_length=10, max_length=2000, description="The original work and where it can be seen")
    good_faith_statement: Literal[True]


class ReportRequest(BaseModel):
    target_type: TargetType
    target_id: UUID
    reason_code: ReasonCode
    details: str = Field(default="", max_length=5000)
    evidence_urls: list[AnyHttpUrl] = Field(default=[], max_length=10)
    takedown: Takedown | None = None

    @model_validator(mode="after")
    def _takedown_is_copyright(self) -> Self:
        if self.takedown and self.reason_code != "copyright":
            raise ValueError("a takedown notice needs reason_code copyright")
        return self


class MyReport(BaseModel):
    report_id: UUID
    target_type: TargetType
    target_id: UUID
    reason_code: ReasonCode
    status: CaseStatus
    created_at: datetime


class CaseSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    case_id: UUID
    target_type: TargetType
    target_id: UUID
    status: CaseStatus
    priority: int
    assigned_to: UUID | None
    created_at: datetime


class ReportView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    report_id: UUID
    reporter_id: UUID | None
    reason_code: ReasonCode
    details: str
    evidence_urls: list[str]
    takedown: dict[str, Any] | None
    created_at: datetime


class DecisionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    decision_id: UUID
    decided_by: UUID
    action: ModerationAction
    reason_code: ReasonCode
    note: str
    decided_at: datetime


class AppealView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    decision_id: UUID
    appellant_id: UUID | None
    statement: str
    outcome: Literal["upheld", "overturned"] | None
    created_at: datetime
    decided_at: datetime | None


class CaseDetail(CaseSummary):
    reports: list[ReportView]
    decision: DecisionView | None
    appeal: AppealView | None


class DecisionRequest(BaseModel):
    action: ModerationAction
    reason_code: ReasonCode
    note: str = Field(min_length=1, max_length=5000, description="Internal reasoning, with the evidence relied on")


class AppealRequest(BaseModel):
    statement: str = Field(min_length=10, max_length=5000)


class AppealDecisionRequest(BaseModel):
    outcome: Literal["upheld", "overturned"]
    note: str = Field(min_length=1, max_length=5000)


# --- operations -------------------------------------------------------------------------------------------------------


def _not_found(what: str) -> ProblemError:
    return ProblemError(404, "not_found", f"{what} was not found.")


def report(session: Session, core: CorePlatform, user: Principal, r: ReportRequest) -> MyReport:
    owner = core.owner_of(session, r.target_type, r.target_id)
    if owner is None:
        raise _not_found("The reported item")
    if owner == user.user_id:
        raise ProblemError(422, "own_item", "You cannot report your own item.")
    # Serialises one person's reports, so parallel requests cannot pass the daily limit.
    session.execute(text("SELECT pg_advisory_xact_lock(4002, hashtext(:u))"), {"u": str(user.user_id)})
    today = session.scalar(
        select(func.count()).where(
            Report.reporter_id == user.user_id, Report.created_at > datetime.now(UTC) - timedelta(days=1)
        )
    )
    if (today or 0) >= REPORTS_PER_DAY:
        raise ProblemError(429, "too_many_reports", "You reached today's report limit.", {"Retry-After": "86400"})

    session.execute(text("SELECT pg_advisory_xact_lock(4003, hashtext(:t))"), {"t": str(r.target_id)})
    case = session.scalar(
        select(Case).where(Case.target_type == r.target_type, Case.target_id == r.target_id, Case.status != "decided")
    )
    priority = PRIORITY.get(r.reason_code, 1)
    if case is None:
        case = Case(target_type=r.target_type, target_id=r.target_id, priority=priority)
        session.add(case)
        session.flush()
    if session.scalar(select(Report).where(Report.case_id == case.case_id, Report.reporter_id == user.user_id)):
        raise ProblemError(409, "already_reported", "You already reported this. We are looking at it.")
    row = Report(
        case_id=case.case_id,
        reporter_id=user.user_id,
        reason_code=r.reason_code,
        details=r.details,
        evidence_urls=[str(u) for u in r.evidence_urls],
        takedown=r.takedown and r.takedown.model_dump(),
    )
    session.add(row)
    session.flush()
    reporters = session.scalar(select(func.count()).where(Report.case_id == case.case_id)) or 0
    case.priority = max(case.priority, priority + (reporters >= MANY_REPORTERS))
    session.flush()
    session.refresh(row)
    return _my_report(row, case)


def _my_report(row: Report, case: Case) -> MyReport:
    return MyReport.model_validate(
        {
            "report_id": row.report_id,
            "target_type": case.target_type,
            "target_id": case.target_id,
            "reason_code": row.reason_code,
            "status": case.status,
            "created_at": row.created_at,
        }
    )


def my_reports(session: Session, user: Principal) -> list[MyReport]:
    rows = session.execute(
        select(Report, Case)
        .join(Case, Case.case_id == Report.case_id)
        .where(Report.reporter_id == user.user_id)
        .order_by(Report.created_at.desc())
        .limit(100)
    )
    return [_my_report(row, case) for row, case in rows]


def queue(session: Session, status: CaseStatus, page: int, page_size: int) -> list[CaseSummary]:
    cases = session.scalars(
        select(Case)
        .where(Case.status == status)
        .order_by(Case.priority.desc(), Case.created_at, Case.case_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return [CaseSummary.model_validate(c) for c in cases]


def open_appeals(session: Session) -> list[AppealView]:
    rows = session.scalars(select(Appeal).where(Appeal.outcome.is_(None)).order_by(Appeal.created_at).limit(100))
    return [AppealView.model_validate(a) for a in rows]


def _load(session: Session, case_id: UUID) -> Case:
    case = session.scalar(select(Case).where(Case.case_id == case_id).with_for_update())
    if case is None:
        raise _not_found("The case")
    return case


def detail(session: Session, case_id: UUID) -> CaseDetail:
    case = session.get(Case, case_id)
    if case is None:
        raise _not_found("The case")
    reports = session.scalars(select(Report).where(Report.case_id == case_id).order_by(Report.created_at))
    decision = session.scalar(select(Decision).where(Decision.case_id == case_id))
    appeal = session.get(Appeal, decision.decision_id) if decision else None
    return CaseDetail(
        **CaseSummary.model_validate(case).model_dump(),
        reports=[ReportView.model_validate(r) for r in reports],
        decision=DecisionView.model_validate(decision) if decision else None,
        appeal=AppealView.model_validate(appeal) if appeal else None,
    )


def _refuse_conflict_of_interest(session: Session, core: CorePlatform, user: Principal, case: Case) -> None:
    owner = core.owner_of(session, case.target_type, case.target_id)  # type: ignore[arg-type]
    reported = session.scalar(select(Report).where(Report.case_id == case.case_id, Report.reporter_id == user.user_id))
    if owner == user.user_id or reported:
        raise ProblemError(403, "conflict_of_interest", "Someone who is not involved must handle this case.")


def assign(session: Session, core: CorePlatform, user: Principal, case_id: UUID) -> CaseSummary:
    """Take a case. An administrator may take one over from another moderator."""
    case = _load(session, case_id)
    if case.status == "decided":
        raise ProblemError(409, "already_decided", "This case is already decided.")
    if case.assigned_to not in (None, user.user_id) and not user.is_administrator:
        raise ProblemError(409, "already_assigned", "Another moderator has this case.")
    _refuse_conflict_of_interest(session, core, user, case)
    previous, case.assigned_to, case.status = case.assigned_to, user.user_id, "in_review"
    audit.record(
        session,
        audit.Action.CASE_ASSIGNED,
        actor=user.user_id,
        target_type="moderation_case",
        target_id=case_id,
        details={"previous": previous},
    )
    return CaseSummary.model_validate(case)


def decide(session: Session, core: CorePlatform, user: Principal, case_id: UUID, r: DecisionRequest) -> CaseDetail:
    case = _load(session, case_id)
    if case.status == "decided":
        raise ProblemError(409, "already_decided", "This case is already decided.")
    if case.assigned_to != user.user_id:
        raise ProblemError(409, "not_assigned", "Take the case before you decide it.")
    if r.action not in ALLOWED_ACTIONS[case.target_type]:  # type: ignore[index]
        raise ProblemError(422, "action_not_applicable", f"{r.action} does not apply to a {case.target_type}.")
    if r.action in ADMINISTRATOR_ACTIONS and not user.is_administrator:
        raise ProblemError(403, "forbidden", "This action needs the administrator role.")
    _refuse_conflict_of_interest(session, core, user, case)
    case.status = "decided"
    decision = Decision(case_id=case_id, decided_by=user.user_id, **r.model_dump())
    session.add(decision)
    session.flush()
    audit.record(
        session,
        audit.Action.CASE_DECIDED,
        actor=user.user_id,
        target_type=case.target_type,
        target_id=case.target_id,
        reason=r.reason_code,
        details={"case_id": case_id, "decision_id": decision.decision_id, "action": r.action},
    )
    outbox.publish(
        session,
        "moderation.case_decided",
        ModerationDecided(
            case_id=case_id,
            decision_id=decision.decision_id,
            target_type=case.target_type,  # type: ignore[arg-type]
            target_id=case.target_id,
            action=r.action,
            reason_code=r.reason_code,
        ),
    )
    return detail(session, case_id)


def appeal(session: Session, core: CorePlatform, user: Principal, decision_id: UUID, r: AppealRequest) -> AppealView:
    decision = session.get(Decision, decision_id)
    case = session.get(Case, decision.case_id) if decision else None
    # The same answer whether the decision is missing or not theirs, so IDs cannot be probed.
    if decision is None or case is None or decision.action == "none":
        raise _not_found("The decision")
    if core.owner_of(session, case.target_type, case.target_id) != user.user_id:  # type: ignore[arg-type]
        raise _not_found("The decision")
    if decision.decided_at < datetime.now(UTC) - APPEAL_WINDOW:
        raise ProblemError(409, "appeal_window_closed", f"Appeals close after {APPEAL_WINDOW.days} days.")
    session.execute(text("SELECT pg_advisory_xact_lock(4003, hashtext(:t))"), {"t": str(decision_id)})
    if session.get(Appeal, decision_id):
        raise ProblemError(409, "already_appealed", "This decision was already appealed.")
    row = Appeal(decision_id=decision_id, appellant_id=user.user_id, statement=r.statement)
    session.add(row)
    session.flush()
    session.refresh(row)
    return AppealView.model_validate(row)


def decide_appeal(
    session: Session, core: CorePlatform, user: Principal, decision_id: UUID, r: AppealDecisionRequest
) -> AppealView:
    row = session.scalar(select(Appeal).where(Appeal.decision_id == decision_id).with_for_update())
    decision = session.get(Decision, decision_id)
    case = session.get(Case, decision.case_id) if decision else None
    if row is None or decision is None or case is None:
        raise _not_found("The appeal")
    if row.outcome:
        raise ProblemError(409, "already_decided", "This appeal is already decided.")
    if decision.decided_by == user.user_id:
        raise ProblemError(403, "conflict_of_interest", "Someone else must review your decision.")
    _refuse_conflict_of_interest(session, core, user, case)
    row.outcome, row.note, row.decided_by, row.decided_at = r.outcome, r.note, user.user_id, datetime.now(UTC)
    audit.record(
        session,
        audit.Action.APPEAL_DECIDED,
        actor=user.user_id,
        target_type=case.target_type,
        target_id=case.target_id,
        reason=r.outcome,
        details={"case_id": case.case_id, "decision_id": decision_id, "action": decision.action},
    )
    outbox.publish(
        session,
        "moderation.appeal_decided",
        AppealDecided(
            case_id=case.case_id,
            decision_id=decision_id,
            target_type=case.target_type,  # type: ignore[arg-type]
            target_id=case.target_id,
            action=decision.action,  # type: ignore[arg-type]
            outcome=r.outcome,
        ),
    )
    session.flush()
    return AppealView.model_validate(row)
