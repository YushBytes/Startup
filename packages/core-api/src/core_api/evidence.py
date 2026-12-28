"""What the other modules report about a project: Person 3's checks of its files, and Person 2's suggestions.

Neither changes what customers see. Checks are shown with their state, also when it is bad or unknown. A suggestion
reaches the project only when someone on its team accepts it.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import AnalysisRequested, Outcome
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core_api import lifecycle, projects
from core_api.accounts import Line, Request, Text
from core_api.models import AnalysisRun, ArtifactReport, Project, Proposal, Question, Release

# passed is the only good state. unsupported: no tool can check this kind of file, which is not the same as safe.
CheckState = Literal["pending", "passed", "failed", "error", "unsupported"]
Severity = Literal["critical", "high", "medium", "low"]


class Check(Request):
    state: CheckState
    tool: Line = Field(default="", max_length=200, description="Name and version, with the date of its rules")
    checked_at: AwareDatetime | None = None
    findings: dict[Severity, Annotated[int, Field(ge=0)]] = Field(default={}, description="How many of each severity")

    @model_validator(mode="after")
    def _finished_checks_say_how(self) -> Self:
        if self.state in ("passed", "failed") and not (self.tool and self.checked_at):
            raise ValueError("a finished check needs tool and checked_at")
        return self


class Compatibility(Request):
    system: Line = Field(min_length=1, max_length=200, description='For example "Ubuntu 24.04, Python 3.13, x86-64"')
    verdict: Literal["compatible", "likely_compatible", "incompatible", "unknown"]
    basis: Literal["tested", "inferred", "declared"]
    checked_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _only_tests_prove_it(self) -> Self:
        if self.verdict == "compatible" and (self.basis != "tested" or self.checked_at is None):
            raise ValueError("compatible needs a test and its time; otherwise say likely_compatible")
        return self


class Report(Request):
    """Everything Person 3 knows about one file now. A later report replaces it."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reported_at: AwareDatetime
    scan: Check
    build: Check = Check(state="pending")
    compatibility: list[Compatibility] = Field(default=[], max_length=100)


class ReportView(Report):
    model_config = ConfigDict(extra="ignore")

    artifact_id: UUID


def _view(row: ArtifactReport) -> ReportView:
    return ReportView(artifact_id=row.artifact_id, sha256=row.sha256, reported_at=row.reported_at, **row.details)


def record_report(session: Session, project_id: UUID, artifact_id: UUID, r: Report) -> ReportView:
    """The file behind an ID never changes. Reports may arrive twice or out of order; the newest one counts."""
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise projects.NOT_FOUND
    if r.reported_at > datetime.now(UTC).replace(microsecond=0) + projects.CLOCK_SKEW:
        raise ProblemError(422, "from_the_future", "reported_at is in the future, so no later report could replace it.")
    values = {
        "scan_state": r.scan.state,
        "build_state": r.build.state,
        "details": r.model_dump(mode="json", include={"scan", "build", "compatibility"}),
        "reported_at": r.reported_at,
    }
    new = insert(ArtifactReport).values(artifact_id=artifact_id, project_id=project_id, sha256=r.sha256, **values)
    session.execute(new.on_conflict_do_nothing())
    row = session.get_one(ArtifactReport, artifact_id, with_for_update=True)
    if (row.project_id, row.sha256) != (project_id, r.sha256):
        raise ProblemError(409, "artifact_fixed", "This ID belongs to another file. A new file needs a new ID.")
    if r.reported_at > row.reported_at:
        before = row.scan_state
        for name, value in values.items():
            setattr(row, name, value)
        session.flush()
        _tell(session, project, row, before)
    return _view(row)


def _tell(session: Session, project: Project, file: ArtifactReport, before: str) -> None:
    """New customers cannot get a published version while its file does not pass. That has to be traceable."""
    if (before == "passed") == (file.scan_state == "passed"):
        return
    release = session.scalar(select(Release).where(Release.artifact_id == file.artifact_id, Release.status != "draft"))
    if release is None:
        return
    audit.record(
        session,
        audit.Action.RELEASE_CHANGED,
        actor="artifact-service",
        target_type="release",
        target_id=release.release_id,
        reason="the security scan of its file changed",
        details={"from": before, "to": file.scan_state, "version": release.version_label},
    )
    lifecycle.changed(session, project)


def reports(session: Session, user: Principal, project_id: UUID) -> list[ReportView]:
    projects.load(session, user.user_id, project_id, "view")
    query = select(ArtifactReport).where(ArtifactReport.project_id == project_id)
    return [_view(row) for row in session.scalars(query.order_by(ArtifactReport.created_at.desc()).limit(100))]


def report(session: Session, artifact_id: UUID | None) -> ReportView | None:
    row = session.get(ArtifactReport, artifact_id) if artifact_id else None
    return _view(row) if row else None


# --- suggestions by AI ------------------------------------------------------------------------------------------------

ProposalField = Literal["title", "summary", "description", "category", "project_type", "tags", "platforms"]


class ProposedValue(Request):
    field: ProposalField
    value: str | list[str]
    confidence: float = Field(ge=0, le=1)
    evidence: list[Annotated[Line, Field(min_length=1, max_length=300)]] = Field(
        min_length=1, max_length=20, description='Where it comes from, for example "pyproject.toml:requires-python"'
    )


class AskedQuestion(Request):
    text: Line = Field(min_length=3, max_length=500)
    required: bool = False


class Analysis(Request):
    run_id: UUID
    revision: int = Field(description="The `revision` of the project that was read")
    source: Line = Field(min_length=1, max_length=200, description="Model, prompt and schema versions")
    outcome: Outcome = "passed"
    proposals: list[ProposedValue] = Field(default=[], max_length=7)
    questions: list[AskedQuestion] = Field(default=[], max_length=20)

    @model_validator(mode="after")
    def _once_each(self) -> Self:
        if len({p.field for p in self.proposals}) != len(self.proposals):
            raise ValueError("propose each field once")
        if len({q.text for q in self.questions}) != len(self.questions):
            raise ValueError("ask each question once")
        if self.outcome != "passed" and (self.proposals or self.questions):
            raise ValueError("a run that did not pass has no results")
        return self


class ProposalView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    proposal_id: UUID
    run_id: UUID
    field: ProposalField
    value: str | list[str]
    confidence: float
    evidence: list[str]
    status: Literal["pending", "accepted", "rejected", "superseded"]
    accepted_value: str | list[str] | None


class ProposalDecision(Request):
    accept: bool
    value: str | list[str] | None = Field(default=None, description="Your corrected value, instead of the proposed one")


class QuestionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    question_id: UUID
    run_id: UUID
    text: str
    required: bool
    answer: str | None


class AnswerRequest(Request):
    answer: Text = Field(min_length=1, max_length=5000)


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: UUID
    revision: int
    source: str
    outcome: Outcome
    created_at: datetime


class Suggestions(BaseModel):
    last_run: RunView | None
    proposals: list[ProposalView] = Field(description="Those that wait for a decision")
    questions: list[QuestionView]


class AnalysisContext(BaseModel):
    """What Person 2 may read: the text the team sees, what Person 3 found, and the developer's own answers."""

    project_id: UUID
    revision: int
    content: dict[str, Any]
    files: list[ReportView]
    questions: list[QuestionView]


def _checked(field: str, value: str | list[str]) -> Any:
    try:
        return projects.ProjectPatch.model_validate({field: value}).model_dump(mode="json")[field]
    except ValidationError as exc:
        raise ProblemError(422, "invalid_value", f"{field}: {exc.errors()[0]['msg']}") from None


def _for_ai(session: Session, project_id: UUID, *, lock: bool) -> Project:
    project = session.get(Project, project_id, with_for_update=lock)
    if project is None:
        raise projects.NOT_FOUND
    if not project.ai_allowed or project.closed_at:
        raise ProblemError(403, "ai_not_allowed", "The developer has not turned on AI help for this project.")
    return project


def analysis_context(session: Session, project_id: UUID) -> AnalysisContext:
    project = _for_ai(session, project_id, lock=False)
    files = select(ArtifactReport).where(ArtifactReport.project_id == project_id)
    return AnalysisContext(
        project_id=project_id,
        revision=project.revision,
        content=projects.content(project),
        files=[_view(row) for row in session.scalars(files.order_by(ArtifactReport.created_at.desc()).limit(20))],
        questions=_suggestions(session, project_id).questions,
    )


def request_analysis(session: Session, user: Principal, project_id: UUID) -> None:
    projects.editable(session, user, project_id)
    _for_ai(session, project_id, lock=False)
    outbox.publish(session, "analysis.requested", AnalysisRequested(project_id=project_id))


def record_analysis(session: Session, project_id: UUID, r: Analysis) -> Suggestions:
    """Store suggestions. A run that is sent again changes nothing; one about older text is refused."""
    project = _for_ai(session, project_id, lock=True)
    if run := session.get(AnalysisRun, r.run_id):
        if run.project_id != project_id:
            raise ProblemError(409, "run_exists", "This run belongs to another project.")
        return _suggestions(session, project_id)
    if r.revision != project.revision:
        raise ProblemError(409, "stale_analysis", "The project has changed since it was read. Analyse it again.")
    session.add(AnalysisRun(project_id=project_id, **r.model_dump(include={"run_id", "revision", "source", "outcome"})))
    session.flush()
    if r.outcome == "passed":
        older = update(Proposal).where(Proposal.project_id == project_id, Proposal.status == "pending")
        session.execute(older.values(status="superseded"))
        session.execute(delete(Question).where(Question.project_id == project_id, Question.answer.is_(None)))
        for p in r.proposals:
            values = p.model_dump() | {"value": _checked(p.field, p.value)}
            session.add(Proposal(project_id=project_id, run_id=r.run_id, **values))
        for q in r.questions:
            session.add(Question(project_id=project_id, run_id=r.run_id, **q.model_dump()))
        session.flush()
    return _suggestions(session, project_id)


def _suggestions(session: Session, project_id: UUID) -> Suggestions:
    run = select(AnalysisRun).where(AnalysisRun.project_id == project_id).order_by(AnalysisRun.created_at.desc())
    waiting = select(Proposal).where(Proposal.project_id == project_id, Proposal.status == "pending")
    asked = select(Question).where(Question.project_id == project_id).order_by(Question.required.desc(), Question.text)
    last = session.scalars(run.limit(1)).first()
    return Suggestions(
        last_run=RunView.model_validate(last) if last else None,
        proposals=[ProposalView.model_validate(p) for p in session.scalars(waiting.order_by(Proposal.field))],
        questions=[QuestionView.model_validate(q) for q in session.scalars(asked)],
    )


def suggestions(session: Session, user: Principal, project_id: UUID) -> Suggestions:
    projects.load(session, user.user_id, project_id, "view")
    return _suggestions(session, project_id)


def accepted(session: Session, project_id: UUID) -> list[ProposalView]:
    """For the reviewer: which text came from AI, and on what evidence."""
    query = select(Proposal).where(Proposal.project_id == project_id, Proposal.status == "accepted")
    return [ProposalView.model_validate(p) for p in session.scalars(query.order_by(Proposal.decided_at))]


def answers(session: Session, project_id: UUID) -> list[QuestionView]:
    return _suggestions(session, project_id).questions


def open_points(session: Session, project_id: UUID) -> list[str]:
    found = _suggestions(session, project_id)
    problems = ["some AI proposals are neither accepted nor rejected"] if found.proposals else []
    if any(q.required and q.answer is None for q in found.questions):
        problems.append("some required questions are not answered")
    return problems


def decide_proposal(
    session: Session, user: Principal, project_id: UUID, proposal_id: UUID, r: ProposalDecision
) -> ProposalView:
    project, _ = projects.editable(session, user, project_id)
    proposal = session.get(Proposal, proposal_id, with_for_update=True)
    if proposal is None or proposal.project_id != project_id:
        raise ProblemError(404, "not_found", "The proposal was not found.")
    if proposal.status != "pending":
        raise ProblemError(409, "already_decided", f"This proposal is already {proposal.status}.")
    if r.accept:
        value = proposal.value if r.value is None else _checked(proposal.field, r.value)
        proposal.accepted_value, proposal.status = value, "accepted"
        session.flush()
        projects.apply(session, project, {proposal.field: value})
    else:
        proposal.status = "rejected"
    proposal.decided_by, proposal.decided_at = user.user_id, datetime.now(UTC)
    session.flush()
    return ProposalView.model_validate(proposal)


def answer(session: Session, user: Principal, project_id: UUID, question_id: UUID, r: AnswerRequest) -> QuestionView:
    projects.editable(session, user, project_id)
    question = session.get(Question, question_id, with_for_update=True)
    if question is None or question.project_id != project_id:
        raise ProblemError(404, "not_found", "The question was not found.")
    question.answer, question.answered_by, question.answered_at = r.answer, user.user_id, datetime.now(UTC)
    session.flush()
    return QuestionView.model_validate(question)
