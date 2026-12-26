"""How a project goes from draft to published.

A submission holds a copy of the text and names the file it is about. The reviewer decides on that copy, and only that
copy goes live. A live project stays published while an update to it is reviewed.
"""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import Code, ProjectStatus
from platform_ops import audit
from platform_ops.ports import Principal
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from core_api import accounts, evidence, lifecycle, projects
from core_api.accounts import Request, Text
from core_api.models import ArtifactReport, Collaborator, DeveloperProfile, Project, Restriction, Submission
from core_api.settings import CoreSettings

ReviewStatus = Literal[
    "submitted", "under_review", "approved", "changes_requested", "rejected", "published", "withdrawn"
]


class SubmitRequest(Request):
    revision: int = Field(description="The `revision` you looked at, so that nobody confirms text they have not seen")
    artifact_id: UUID | None = Field(default=None, description="The file this is about, if the project has one")
    rights_confirmed: Literal[True] = Field(description="I own this work or may distribute it under its licence")
    claims_confirmed: Literal[True] = Field(description="I checked every statement on this page, also those AI wrote")


class DecisionRequest(Request):
    decision: Literal["approved", "changes_requested", "rejected"]
    reason_code: Code
    note: Text = Field(default="", max_length=5000, description="Shown to the developer")
    evidence: Text = Field(min_length=1, max_length=5000, description="What you checked. Only staff see it")


class ProjectStatusRequest(Request):
    status: Literal["suspended", "reinstated"]
    reason_code: Code


class SubmissionView(BaseModel):
    """What the project's team sees."""

    model_config = ConfigDict(from_attributes=True)

    submission_id: UUID
    project_id: UUID
    number: int
    artifact_id: UUID | None
    status: ReviewStatus
    submitted_by: UUID
    reason_code: str | None
    note: str
    created_at: datetime
    decided_at: datetime | None
    published_at: datetime | None


class StaffSubmission(SubmissionView):
    reviewer_id: UUID | None
    evidence: str


class SubmissionDetail(StaffSubmission):
    """Everything a reviewer needs, without access to the project itself."""

    content: dict[str, Any]
    live_content: dict[str, Any] | None = Field(description="What customers see now, to compare an update with")
    project_status: ProjectStatus
    developer_username: str
    developer_verified: bool
    file: evidence.ReportView | None
    from_ai: list[evidence.ProposalView]
    answers: list[evidence.QuestionView]
    earlier: list[StaffSubmission]


def _move(session: Session, project: Project, submission: Submission, to: ReviewStatus, reason: str | None) -> None:
    submission.status = to
    if project.status != "published":
        lifecycle.set_status(session, project, "draft" if to == "withdrawn" else to, reason)


def _file_problems(settings: CoreSettings, project_type: str | None, file: ArtifactReport | None) -> list[str]:
    """The policy for files. `unscanned_project_types` and `built_project_types` are settings."""
    if file is None:
        return [] if project_type in settings.unscanned_project_types else ["there is no file to check"]
    problems = []
    if file.scan_state != "passed":
        problems.append(f"the security scan of the file is {file.scan_state}")
    if project_type in settings.built_project_types and file.build_state != "passed":
        problems.append(f"the test build of the file is {file.build_state}")
    return problems


def _file(session: Session, project_id: UUID, artifact_id: UUID | None) -> ArtifactReport | None:
    if artifact_id is None:
        return None
    # Shared, so that a new scan result and a publication wait for each other.
    file = session.get(ArtifactReport, artifact_id, with_for_update={"read": True})
    if file is None or file.project_id != project_id:
        raise ProblemError(404, "not_found", "This project has no such file.")
    return file


def submit(
    session: Session, settings: CoreSettings, user: Principal, project_id: UUID, r: SubmitRequest
) -> SubmissionView:
    accounts.require_verified_email(session, user.user_id)
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    if lifecycle.open_submission(session, project_id):
        raise ProblemError(409, "in_review", "This project is already submitted.")
    if project.status not in ("draft", "changes_requested", "published"):
        raise ProblemError(409, "invalid_transition", f"A project that is {project.status} cannot be submitted.")
    if r.revision != project.revision:
        raise ProblemError(409, "changed_meanwhile", "The project has changed since you looked. Check it again.")
    file, content = _file(session, project_id, r.artifact_id), projects.content(project)
    last = _last_published(session, project_id)
    same_file = last is not None and last.artifact_id == r.artifact_id
    if project.status == "published" and not project.pending_changes and same_file:
        raise ProblemError(422, "nothing_to_review", "There is no new file and no changed text.")
    required = ("title", "summary", "description", "category", "project_type")
    problems = [f"{name} is empty" for name in required if not content[name]]
    problems += _file_problems(settings, content["project_type"], file) + evidence.open_points(session, project_id)
    if problems:
        raise ProblemError(422, "not_ready", f"Not ready to submit: {'; '.join(problems)}.")
    number = session.scalar(select(func.max(Submission.number)).where(Submission.project_id == project_id)) or 0
    submission = Submission(
        project_id=project_id,
        number=number + 1,
        content=content,
        artifact_id=r.artifact_id,
        submitted_by=user.user_id,
    )
    session.add(submission)
    _move(session, project, submission, "submitted", None)
    session.flush()
    session.refresh(submission)
    return SubmissionView.model_validate(submission)


def history(session: Session, user: Principal, project_id: UUID) -> list[SubmissionView]:
    projects.load(session, user.user_id, project_id, "view")
    rows = session.scalars(select(Submission).where(Submission.project_id == project_id).order_by(Submission.number))
    return [SubmissionView.model_validate(s) for s in reversed(rows.all())]


def withdraw(session: Session, user: Principal, project_id: UUID) -> SubmissionView:
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    submission = lifecycle.open_submission(session, project_id)
    if submission is None:
        raise ProblemError(409, "invalid_transition", "Nothing is submitted.")
    _move(session, project, submission, "withdrawn", None)
    session.flush()
    return SubmissionView.model_validate(submission)


def _last_published(session: Session, project_id: UUID) -> Submission | None:
    query = select(Submission).where(Submission.project_id == project_id, Submission.status == "published")
    return session.scalars(query.order_by(Submission.number.desc()).limit(1)).first()


def published_file(session: Session, project_id: UUID) -> evidence.ReportView | None:
    last = _last_published(session, project_id)
    return evidence.report(session, last.artifact_id) if last else None


def publish(session: Session, settings: CoreSettings, user: Principal, project_id: UUID) -> SubmissionView:
    """Make the approved submission live."""
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    submission = lifecycle.open_submission(session, project_id)
    if submission is None or submission.status != "approved":
        raise ProblemError(409, "not_approved", "Only an approved submission can be published.")
    file = _file(session, project_id, submission.artifact_id)
    if problems := _file_problems(settings, submission.content["project_type"], file):
        raise ProblemError(409, "check_failed", f"This changed since the review: {'; '.join(problems)}.")
    now = datetime.now(UTC)
    for name, value in submission.content.items():
        setattr(project, name, value)
    project.pending_changes = {}
    project.published_at, project.last_published_at = project.published_at or now, now
    submission.status, submission.published_at = "published", now
    if project.status == "published":
        lifecycle.changed(session, project)
    else:
        lifecycle.set_status(session, project, "published")
    session.flush()
    return SubmissionView.model_validate(submission)


def archive(session: Session, user: Principal, project_id: UUID) -> projects.ProjectView:
    """Stop offering a project."""
    project, role = projects.load(session, user.user_id, project_id, "own", lock=True)
    if lifecycle.open_submission(session, project_id):
        raise ProblemError(409, "in_review", "Withdraw the submission first.")
    if project.status == "suspended":
        raise ProblemError(409, "project_locked", "A suspended project cannot be changed.")
    lifecycle.set_status(session, project, "archived")
    # The owner took it down, so a later appeal does not put it back.
    session.execute(update(Restriction).where(Restriction.project_id == project_id).values(holds=False))
    return projects.view(session, project, role)


def restore(session: Session, user: Principal, project_id: UUID) -> projects.ProjectView:
    """Bring an archived project back as a draft. It needs a new review to go live."""
    project, role = projects.load(session, user.user_id, project_id, "own", lock=True)
    if project.status != "archived":
        raise ProblemError(409, "invalid_transition", "The project is not archived.")
    reviewed = select(Submission.status).where(Submission.project_id == project_id, Submission.status != "withdrawn")
    last = session.scalar(reviewed.order_by(Submission.number.desc()).limit(1))
    # Archiving is no way around a rejection.
    rejected = last == "rejected" and project.published_at is None
    lifecycle.set_status(session, project, "rejected" if rejected else "draft")
    return projects.view(session, project, role)


# --- review by staff --------------------------------------------------------------------------------------------------


def _load(session: Session, submission_id: UUID) -> tuple[Submission, Project]:
    project_id = session.scalar(select(Submission.project_id).where(Submission.submission_id == submission_id))
    # The project is locked first, as on every other path. Then the submission is read under that lock.
    project = session.get(Project, project_id, with_for_update=True) if project_id else None
    if project is None:
        raise ProblemError(404, "not_found", "The submission was not found.")
    return session.get_one(Submission, submission_id), project


def _refuse_own(session: Session, reviewer: Principal, project: Project) -> None:
    if projects.on_team(session, reviewer.user_id, project):
        raise ProblemError(403, "conflict_of_interest", "Someone who is not on this project must review it.")


def queue(
    session: Session, reviewer: Principal, status: ReviewStatus, page: int, page_size: int
) -> list[StaffSubmission]:
    """Without the reviewer's own projects, so that they do not read what colleagues noted about them."""
    member = select(Collaborator.project_id).where(Collaborator.user_id == reviewer.user_id)
    rows = session.scalars(
        select(Submission)
        .join(Project, Project.project_id == Submission.project_id)
        .where(Submission.status == status, Project.owner_id != reviewer.user_id, Project.project_id.not_in(member))
        .order_by(Submission.created_at, Submission.submission_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return [StaffSubmission.model_validate(s) for s in rows]


def detail(session: Session, reviewer: Principal, submission_id: UUID) -> SubmissionDetail:
    submission = session.get(Submission, submission_id)
    if submission is None:
        raise ProblemError(404, "not_found", "The submission was not found.")
    project = session.get_one(Project, submission.project_id)
    _refuse_own(session, reviewer, project)
    developer = session.get_one(DeveloperProfile, project.owner_id)
    earlier = select(Submission).where(
        Submission.project_id == project.project_id, Submission.number < submission.number
    )
    live = {name: getattr(project, name) for name in projects.CONTENT} if project.published_at else None
    return SubmissionDetail(
        **StaffSubmission.model_validate(submission).model_dump(),
        content=submission.content,
        live_content=live,
        project_status=project.status,  # type: ignore[arg-type]  # the database allows only these values
        developer_username=developer.username,
        developer_verified=developer.verification == "verified",
        file=evidence.report(session, submission.artifact_id),
        from_ai=evidence.accepted(session, project.project_id),
        answers=evidence.answers(session, project.project_id),
        earlier=[
            StaffSubmission.model_validate(s) for s in session.scalars(earlier.order_by(Submission.number.desc()))
        ],
    )


def start_review(session: Session, reviewer: Principal, submission_id: UUID) -> StaffSubmission:
    submission, project = _load(session, submission_id)
    _refuse_own(session, reviewer, project)
    if submission.status != "submitted":
        raise ProblemError(409, "invalid_transition", f"This submission is {submission.status}.")
    submission.reviewer_id = reviewer.user_id
    _move(session, project, submission, "under_review", None)
    session.flush()
    return StaffSubmission.model_validate(submission)


def decide(
    session: Session, settings: CoreSettings, reviewer: Principal, submission_id: UUID, r: DecisionRequest
) -> StaffSubmission:
    submission, project = _load(session, submission_id)
    _refuse_own(session, reviewer, project)
    if submission.status != "under_review":
        raise ProblemError(409, "invalid_transition", f"This submission is {submission.status}.")
    if submission.reviewer_id != reviewer.user_id and not reviewer.is_administrator:
        raise ProblemError(409, "not_assigned", "Another moderator is reviewing this.")
    if r.decision == "approved":
        file = _file(session, project.project_id, submission.artifact_id)
        if problems := _file_problems(settings, submission.content["project_type"], file):
            raise ProblemError(409, "check_failed", f"This cannot be approved: {'; '.join(problems)}.")
    submission.reviewer_id, submission.decided_at = reviewer.user_id, datetime.now(UTC)
    submission.reason_code, submission.note, submission.evidence = r.reason_code, r.note, r.evidence
    _move(session, project, submission, r.decision, r.reason_code)
    audit.record(
        session,
        audit.Action.PROJECT_DECIDED,
        actor=reviewer.user_id,
        target_type="project",
        target_id=project.project_id,
        reason=r.reason_code,
        details={"submission_id": submission_id, "number": submission.number, "decision": r.decision},
    )
    session.flush()
    return StaffSubmission.model_validate(submission)


def set_project_status(session: Session, admin: Principal, project_id: UUID, r: ProjectStatusRequest) -> None:
    """An administrator's direct action. The usual way is a moderation case, which the developer can appeal."""
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise projects.NOT_FOUND
    _refuse_own(session, admin, project)
    if (r.status == "suspended") == (project.status == "suspended"):
        raise ProblemError(409, "invalid_transition", f"The project is {project.status}.")
    if r.status == "suspended":
        lifecycle.suspend(session, project, r.reason_code)
    else:
        lifecycle.lift_all(session, project, r.reason_code)
    audit.record(
        session,
        audit.Action.ADMIN_OVERRIDE,
        actor=admin.user_id,
        target_type="project",
        target_id=project_id,
        reason=r.reason_code,
        details={"status": r.status},
    )
