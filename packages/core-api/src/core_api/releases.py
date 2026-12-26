"""Versions of a project. A label and its file never change once they are published, and are never used again."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import ReleasePublished
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from sqlalchemy import Select, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core_api import evidence, lifecycle, projects
from core_api.accounts import Line, Request, Text
from core_api.models import ArtifactReport, Project, Release, Restriction

ReleaseStatus = Literal["draft", "published", "withdrawn", "suspended"]


def _plain(value: str) -> str:
    """ "v1.0" and "1.0" would look like two versions."""
    return value[1:] if value[:1] in "vV" and value[1:2].isdigit() else value


Label = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,49}$"), AfterValidator(_plain)]
LicenceCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,59}$")]
System = Annotated[Line, Field(min_length=1, max_length=200)]


class ReleasePatch(Request):
    """Only the fields that are sent change."""

    version_label: Label = Field(default="", description='For example "1.2.0". A leading v is removed')
    notes: Text = Field(default="", max_length=20_000)
    artifact_id: UUID | None = Field(default=None, description="A file Person 3 has reported on")
    declared_systems: list[System] = Field(
        default=[], max_length=30, description="Where you say it works. Shown as not tested, unless a test exists"
    )
    has_components: bool | None = Field(default=None, description="Does it contain work by others?")
    component_licences: list[LicenceCode] = Field(
        default=[], max_length=100, description='SPDX identifiers, or "unknown"'
    )


class ReleaseRequest(ReleasePatch):
    version_label: Label


class PublicRelease(BaseModel):
    release_id: UUID
    version_label: str
    notes: str
    status: ReleaseStatus
    is_latest: bool = Field(description="false: a newer version replaces it")
    published_at: datetime | None
    component_licences: list[str]
    file: evidence.ReportView | None
    compatibility: list[evidence.Compatibility] = Field(description="Tests, and what the developer declares")


class ReleaseView(PublicRelease):
    project_id: UUID
    artifact_id: UUID | None
    declared_systems: list[str]
    has_components: bool | None
    created_at: datetime


def deliverable() -> Select[Release]:
    """What a new customer can get now. A file whose scan fails later stops here, without anyone acting."""
    return (
        select(Release)
        .join(ArtifactReport, ArtifactReport.artifact_id == Release.artifact_id)
        .where(Release.status == "published", ArtifactReport.scan_state == "passed")
    )


def _latest(session: Session, project_id: UUID) -> UUID | None:
    query = select(Release.release_id).where(Release.project_id == project_id, Release.status == "published")
    return session.scalars(query.order_by(Release.published_at.desc()).limit(1)).first()


def _compatibility(release: Release, file: evidence.ReportView | None) -> list[evidence.Compatibility]:
    known = list(file.compatibility) if file else []
    tested = {c.system for c in known}
    declared = [s for s in release.declared_systems if s not in tested]
    return known + [evidence.Compatibility(system=s, verdict="unknown", basis="declared") for s in declared]


def _values(session: Session, release: Release, latest: UUID | None) -> dict[str, Any]:
    file = evidence.report(session, release.artifact_id)
    computed = {
        "is_latest": release.release_id == latest,
        "file": file,
        "compatibility": _compatibility(release, file),
    }
    return {n: getattr(release, n) for n in ReleaseView.model_fields if n not in computed} | computed


def view(session: Session, release: Release) -> ReleaseView:
    return ReleaseView(**_values(session, release, _latest(session, release.project_id)))


def of_project(session: Session, user: Principal, project_id: UUID, page: int, page_size: int) -> list[ReleaseView]:
    projects.load(session, user.user_id, project_id, "view")
    rows = session.scalars(
        select(Release)
        .where(Release.project_id == project_id)
        .order_by(Release.created_at.desc(), Release.release_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    latest = _latest(session, project_id)
    return [ReleaseView(**_values(session, r, latest)) for r in rows]


def public(session: Session, project_id: UUID, limit: int = 20) -> list[PublicRelease]:
    rows = session.scalars(
        select(Release)
        .where(Release.project_id == project_id, Release.status == "published")
        .order_by(Release.published_at.desc())
        .limit(limit)
    ).all()
    latest = rows[0].release_id if rows else None
    wanted = PublicRelease.model_fields
    found = [_values(session, r, latest) for r in rows]
    return [PublicRelease(**{name: value for name, value in f.items() if name in wanted}) for f in found]


def get(session: Session, project_id: UUID, release_id: UUID) -> Release:
    """Every change to a release holds the lock on its project, so reading it here is enough."""
    release = session.get(Release, release_id, populate_existing=True)
    if release is None or release.project_id != project_id:
        raise ProblemError(404, "not_found", "The release was not found.")
    return release


def _write(session: Session, release: Release, values: dict[str, Any]) -> ReleaseView:
    if file := values.get("artifact_id"):
        report = session.get(ArtifactReport, file)
        if report is None or report.project_id != release.project_id:
            raise ProblemError(404, "not_found", "This project has no such file.")
    for name, value in values.items():
        setattr(release, name, value)
    if release.component_licences and not release.has_components:
        raise ProblemError(422, "invalid_components", "Set has_components when you list licences of components.")
    session.add(release)
    try:
        session.flush()
    except IntegrityError as exc:
        if "artifact" in str(exc.orig):
            raise ProblemError(409, "file_in_use", "Another version already has this file.") from None
        raise ProblemError(409, "version_exists", "This version already exists. Labels are never used again.") from None
    session.refresh(release)
    return view(session, release)


def create(session: Session, user: Principal, project_id: UUID, r: ReleaseRequest) -> ReleaseView:
    projects.load(session, user.user_id, project_id, "edit", lock=True)
    return _write(session, Release(project_id=project_id), r.model_dump(exclude_unset=True))


def patch(session: Session, user: Principal, project_id: UUID, release_id: UUID, r: ReleasePatch) -> ReleaseView:
    projects.load(session, user.user_id, project_id, "edit", lock=True)
    release = get(session, project_id, release_id)
    if release.status != "draft":
        raise ProblemError(409, "release_fixed", "A published version does not change. Make a new one.")
    submission = lifecycle.open_submission(session, project_id)
    if submission and submission.release_id == release_id:
        raise ProblemError(409, "in_review", "This is with a reviewer. Withdraw the submission to change it.")
    return _write(session, release, r.model_dump(exclude_unset=True))


def withdraw(session: Session, user: Principal, project_id: UUID, release_id: UUID) -> ReleaseView:
    """No new customer gets it. Those who already have a right to it keep it. There is no way back."""
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    release = get(session, project_id, release_id)
    if release.status != "published":
        raise ProblemError(409, "invalid_transition", f"This version is {release.status}.")
    release.status = "withdrawn"
    _record(session, release, user.user_id, "withdrawn by its owner")
    lifecycle.changed(session, project)
    session.flush()
    return view(session, release)


def _record(session: Session, release: Release, actor: UUID | str, reason: str) -> None:
    audit.record(
        session,
        audit.Action.RELEASE_CHANGED,
        actor=actor,
        target_type="release",
        target_id=release.release_id,
        reason=reason,
        details={"status": release.status, "version": release.version_label},
    )


def publish(session: Session, project: Project, release: Release) -> None:
    release.status, release.published_at = "published", datetime.now(UTC)
    outbox.publish(
        session,
        "release.published",
        ReleasePublished(
            **lifecycle.ref(project).model_dump(),
            release_id=release.release_id,
            version_label=release.version_label,
        ),
    )


# --- moderation -------------------------------------------------------------------------------------------------------


def _suspensions(release_id: UUID) -> Select[Restriction]:
    return select(Restriction).where(
        Restriction.release_id == release_id, Restriction.holds, Restriction.action == "revoke_access"
    )


def restrict(session: Session, project: Project, release: Release, action: str, decision_id: UUID) -> bool:
    """revoke_access: nobody can download it. request_changes: no new customers, until the appeal or a new version."""
    earlier = session.scalars(_suspensions(release.release_id).order_by(Restriction.created_at).limit(1)).first()
    revoke = action == "revoke_access"
    previous = earlier.previous_status if earlier and revoke else release.status
    holds = revoke or release.status == "published"
    session.add(
        Restriction(
            restriction_id=decision_id,
            project_id=project.project_id,
            release_id=release.release_id,
            action=action,
            previous_status=previous if holds else None,
            holds=holds,
        )
    )
    if holds:
        release.status = "suspended" if revoke else "withdrawn"
        lifecycle.changed(session, project)
    session.flush()
    return holds


def lift(session: Session, project: Project, release: Release, restriction: Restriction) -> None:
    held, restriction.holds, restriction.reversed_at = restriction.holds, False, datetime.now(UTC)
    session.flush()
    before = cast(ReleaseStatus | None, restriction.previous_status)
    if before is None or not held:
        return
    if restriction.action == "revoke_access":
        if release.status == "suspended" and session.scalars(_suspensions(release.release_id)).first() is None:
            release.status = before
    elif release.status == "suspended":
        later = update(Restriction).where(Restriction.release_id == release.release_id, Restriction.holds)
        session.execute(later.values(previous_status=before))
    elif release.status == "withdrawn":
        release.status = before
    lifecycle.changed(session, project)
