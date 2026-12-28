"""Projects: what they say, who owns them and who works on them. `publishing` decides what goes live."""

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast
from uuid import UUID, uuid4

from common_utils.web import ProblemError
from event_contracts.payloads import (
    CollaboratorRole,
    ProjectInvitation,
    ProjectMembershipChanged,
    ProjectRef,
    ProjectStatus,
)
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, StringConstraints
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core_api import lifecycle
from core_api.accounts import Line, Request, Text, Username, get_user, require_verified_email
from core_api.models import Collaborator, DeveloperProfile, Invitation, Project, Proposal, User
from core_api.settings import ProjectType

INVITATION_LIFETIME = timedelta(days=14)
CLOCK_SKEW = timedelta(minutes=5)  # between our servers and those of the other modules

Role = Literal["owner", "editor", "viewer"]
Need = Literal["view", "edit", "own"]
NOT_FOUND = ProblemError(404, "not_found", "The project was not found.")
NO_INVITATION = ProblemError(404, "not_found", "The invitation was not found, was used or has expired.")

Category = Literal[
    "ai", "business", "communication", "data", "design", "developer_tools", "education", "finance", "games",
    "health", "media", "productivity", "security", "other",
]  # fmt: skip
Platform = Literal["windows", "macos", "linux", "android", "ios", "web", "docker"]
Visibility = Literal["public", "unlisted"]


def _lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


def _unique[T](values: list[T]) -> list[T]:
    return list(dict.fromkeys(values))


def _free_slug(value: str) -> str:
    if value in ("taxonomy", "new") or value.startswith("deleted-"):
        raise ValueError("is reserved")
    return value


Tag = Annotated[str, BeforeValidator(_lower), StringConstraints(pattern=r"^[a-z0-9][a-z0-9+#.-]{0,39}$")]
Slug = Annotated[
    str,
    BeforeValidator(_lower),
    StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", min_length=3, max_length=80),
    AfterValidator(_free_slug),
]
# The statements a reviewer decides on. `slug`, `visibility` and `ai_allowed` are settings of the owner.
CONTENT = ("title", "summary", "description", "category", "project_type", "tags", "platforms")


class ProjectRequest(Request):
    title: Annotated[Line, Field(min_length=3, max_length=100)]


class ProjectPatch(Request):
    """Only the fields that are sent change. AI proposals are checked against this same model."""

    title: Annotated[Line, Field(min_length=3, max_length=100)] = ""
    summary: Line = Field(default="", max_length=300)
    description: Text = Field(default="", max_length=50_000)
    category: Category = "other"
    project_type: ProjectType = "library"
    tags: Annotated[list[Tag], Field(max_length=15), AfterValidator(_unique)] = Field(default=[])
    platforms: Annotated[list[Platform], Field(max_length=7), AfterValidator(_unique)] = Field(default=[])
    slug: Slug = Field(default="", description="Part of the public address, so it is fixed once published. Owner only")
    visibility: Visibility = Field(default="public", description="unlisted: opens only by its link. Owner only")
    ai_allowed: bool = Field(default=False, description="Let the AI service read this project's text. Owner only")


class ProjectView(BaseModel):
    project_id: UUID
    owner_id: UUID
    slug: str
    title: str
    summary: str
    description: str
    category: Category | None
    project_type: ProjectType | None
    tags: list[str]
    platforms: list[str]
    visibility: Visibility
    status: ProjectStatus
    pending_changes: dict[str, Any] = Field(description="Changes to a published project that wait for a review")
    revision: int
    ai_allowed: bool
    published_at: datetime | None
    your_role: Role
    read_only: bool = Field(description="The owner's account is not active, so nobody can change the project")
    closed_at: datetime | None = Field(description="The owner's account was deleted: read-only for good")
    created_at: datetime
    updated_at: datetime


class CollaboratorRequest(Request):
    role: CollaboratorRole


class CollaboratorView(BaseModel):
    user_id: UUID
    username: str
    role: CollaboratorRole
    joined_at: datetime


class InvitationRequest(CollaboratorRequest):
    username: Username


class InvitationView(BaseModel):
    """What the owner sees."""

    invitation_id: UUID
    username: str
    role: CollaboratorRole
    expires_at: datetime


class MyInvitation(BaseModel):
    """What the invited person sees. The project itself stays closed until they accept."""

    invitation_id: UUID
    project_id: UUID
    title: str
    owner_username: str
    owner_name: str
    role: CollaboratorRole
    expires_at: datetime


class ProjectAccess(BaseModel):
    """What a person may do, for the other modules."""

    project_id: UUID
    owner_id: UUID
    role: Role
    can_edit: bool


# --- permission -------------------------------------------------------------------------------------------------------


def active(session: Session, user_id: UUID, *, lock: bool = False) -> bool:
    """With `lock`, the account cannot be closed or suspended until this change is finished."""
    query = select(User.status).where(User.user_id == user_id)
    return session.scalar(query.with_for_update(read=True) if lock else query) == "active"


def _role(session: Session, user_id: UUID, project: Project, lock: bool) -> Role | None:
    if not active(session, user_id, lock=lock):
        return None
    if project.owner_id == user_id:
        return "owner"
    query = select(Collaborator.role).where(
        Collaborator.project_id == project.project_id, Collaborator.user_id == user_id
    )
    return cast(Role | None, session.scalar(query))


def load(session: Session, user_id: UUID, project_id: UUID, need: Need, *, lock: bool = False) -> tuple[Project, Role]:
    """The one permission check for projects. Outsiders get 404, so nobody can test which IDs exist.

    Every change locks the project, then the accounts of the person and the owner (shared, so these locks cannot block
    each other). Someone who was removed or closed their account cannot finish a change that started earlier.
    """
    project = session.get(Project, project_id, with_for_update=lock)
    role = _role(session, user_id, project, lock) if project else None
    if project is None or role is None:
        raise NOT_FOUND
    if (need == "own" and role != "owner") or (need == "edit" and role == "viewer"):
        raise ProblemError(403, "forbidden", "Your role on this project does not allow this.")
    if need != "view" and project.closed_at:
        raise ProblemError(409, "project_closed", "The owner's account was deleted. The project is read-only for good.")
    if need != "view" and not active(session, project.owner_id, lock=lock):
        raise ProblemError(409, "owner_unavailable", "The owner's account is not active, so the project is read-only.")
    return project, role


def access(session: Session, user_id: UUID, project_id: UUID) -> ProjectAccess:
    project, role = load(session, user_id, project_id, "view")
    locked = project.status in ("suspended", "rejected") or not active(session, project.owner_id)
    can_edit = role != "viewer" and not locked
    return ProjectAccess(project_id=project_id, owner_id=project.owner_id, role=role, can_edit=can_edit)


# --- projects ---------------------------------------------------------------------------------------------------------


def view(session: Session, project: Project, role: Role) -> ProjectView:
    session.flush()
    session.refresh(project)
    return _view(project, role, active(session, project.owner_id))


def _view(project: Project, role: Role, owner_active: bool) -> ProjectView:
    same = {name: getattr(project, name) for name in ProjectView.model_fields if name not in ("your_role", "read_only")}
    return ProjectView(**same, your_role=role, read_only=not owner_active)


def on_team(session: Session, user_id: UUID, project: Project) -> bool:
    return project.owner_id == user_id or session.get(Collaborator, (project.project_id, user_id)) is not None


def content(project: Project) -> dict[str, Any]:
    """The text as its team sees it: what is live, with the changes that wait."""
    return {name: project.pending_changes.get(name, getattr(project, name)) for name in CONTENT}


def create(session: Session, user: Principal, r: ProjectRequest) -> ProjectView:
    owner = get_user(session, user.user_id, lock=True)  # an account being closed cannot gain a project
    if owner.status != "active" or session.get(DeveloperProfile, user.user_id) is None:
        raise ProblemError(403, "developer_profile_required", "Create your developer profile first.")
    require_verified_email(session, user.user_id)
    base = re.sub(r"[^a-z0-9]+", "-", r.title.lower()).strip("-")[:60].rstrip("-") or "project"
    project = Project(project_id=uuid4(), owner_id=user.user_id, title=r.title, slug=base)
    # One at a time for each name. A name that is taken or reserved gets part of the ID.
    session.execute(select(func.pg_advisory_xact_lock(1001, func.hashtext(base))))
    taken = session.scalar(select(Project.project_id).where(Project.slug == base))
    if taken or len(base) < 3 or base in ("taxonomy", "new") or base.startswith("deleted-"):
        project.slug = f"p-{base}-{project.project_id.hex[:12]}"
    session.add(project)
    session.flush()
    outbox.publish(session, "project.created", ProjectRef(project_id=project.project_id, owner_id=project.owner_id))
    return view(session, project, "owner")


def mine(session: Session, user: Principal, page: int, page_size: int) -> list[ProjectView]:
    rows = session.execute(
        select(Project, Collaborator.role, User.status == "active")
        .join(User, User.user_id == Project.owner_id)
        .outerjoin(
            Collaborator, (Collaborator.project_id == Project.project_id) & (Collaborator.user_id == user.user_id)
        )
        .where((Project.owner_id == user.user_id) | Collaborator.user_id.is_not(None))
        .order_by(Project.updated_at.desc(), Project.project_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return [_view(project, cast(Role, role or "owner"), owner_active) for project, role, owner_active in rows]


def get(session: Session, user: Principal, project_id: UUID) -> ProjectView:
    project, role = load(session, user.user_id, project_id, "view")
    return view(session, project, role)


def editable(session: Session, user: Principal, project_id: UUID) -> tuple[Project, Role]:
    project, role = load(session, user.user_id, project_id, "edit", lock=True)
    if project.status in ("suspended", "rejected"):
        raise ProblemError(409, "project_locked", f"A {project.status} project cannot be changed.")
    if lifecycle.open_submission(session, project_id):
        raise ProblemError(409, "in_review", "This is with a reviewer. Withdraw the submission to change it.")
    return project, role


def apply(session: Session, project: Project, changes: dict[str, Any]) -> None:
    """Change the text. Once a project has been live, unreviewed text always stays apart: a suspension or an archive can
    be reversed, and then the project goes live again without a review."""
    if not changes:
        return
    project.revision += 1
    if project.published_at is None:
        for name, value in changes.items():
            setattr(project, name, value)
    else:
        merged = {**project.pending_changes, **changes}
        project.pending_changes = {name: value for name, value in merged.items() if value != getattr(project, name)}
    # A person changed this text, so what AI suggested for the old text is no longer offered.
    session.execute(
        update(Proposal)
        .where(
            Proposal.project_id == project.project_id, Proposal.status == "pending", Proposal.field.in_(changes.keys())
        )
        .values(status="superseded")
    )


def patch(session: Session, user: Principal, project_id: UUID, r: ProjectPatch) -> ProjectView:
    project, role = editable(session, user, project_id)
    sent = r.model_dump(mode="json", exclude_unset=True)
    text = {name: sent.pop(name) for name in CONTENT if name in sent}
    if sent and role != "owner":
        raise ProblemError(403, "forbidden", "Only the owner changes the address, visibility and AI help.")
    if sent.get("slug", project.slug) != project.slug and project.published_at:
        raise ProblemError(409, "slug_fixed", "The address of a project that was published does not change.")
    for name, value in sent.items():
        setattr(project, name, value)
    apply(session, project, text)
    try:
        session.flush()
    except IntegrityError:
        raise ProblemError(409, "slug_taken", "Another project has this address.") from None
    if "visibility" in sent:
        lifecycle.changed(session, project)
    return view(session, project, role)


def discard_changes(session: Session, user: Principal, project_id: UUID) -> ProjectView:
    project, role = editable(session, user, project_id)
    apply(session, project, {name: getattr(project, name) for name in project.pending_changes})
    return view(session, project, role)


# --- the team ---------------------------------------------------------------------------------------------------------


def _record(session: Session, actor: UUID, project_id: UUID, change: str, user_id: UUID, role: str | None) -> None:
    audit.record(
        session,
        audit.Action.PROJECT_TEAM_CHANGED,
        actor=actor,
        target_type="project",
        target_id=project_id,
        details={"change": change, "user_id": str(user_id), "role": role},
    )


def _membership_changed(session: Session, project: Project, user_id: UUID, role: CollaboratorRole | None) -> None:
    changed = ProjectMembershipChanged(
        project_id=project.project_id, owner_id=project.owner_id, user_id=user_id, role=role
    )
    outbox.publish(session, "project.membership_changed", changed)


def collaborators(session: Session, user: Principal, project_id: UUID) -> list[CollaboratorView]:
    load(session, user.user_id, project_id, "view")
    rows = session.execute(
        select(Collaborator.user_id, DeveloperProfile.username, Collaborator.role, Collaborator.joined_at)
        .join(DeveloperProfile, DeveloperProfile.user_id == Collaborator.user_id)
        .where(Collaborator.project_id == project_id)
        .order_by(DeveloperProfile.username)
    )
    return [CollaboratorView.model_validate(row._asdict()) for row in rows]


def _member(session: Session, project_id: UUID, user_id: UUID) -> Collaborator:
    member = session.get(Collaborator, (project_id, user_id))
    if member is None:
        raise ProblemError(404, "not_found", "This person is not a collaborator.")
    return member


def set_role(session: Session, user: Principal, project_id: UUID, user_id: UUID, r: CollaboratorRequest) -> None:
    project, _ = load(session, user.user_id, project_id, "own", lock=True)
    member = _member(session, project_id, user_id)
    if member.role == r.role:
        return
    member.role = r.role
    _record(session, user.user_id, project_id, "role", user_id, r.role)
    _membership_changed(session, project, user_id, r.role)


def remove(session: Session, user: Principal, project_id: UUID, user_id: UUID) -> None:
    """The owner removes someone, or a collaborator leaves."""
    leaving = user.user_id == user_id
    project, _ = load(session, user.user_id, project_id, "view" if leaving else "own", lock=True)
    session.delete(_member(session, project_id, user_id))
    session.flush()
    lifecycle.empty_if_unshared(session, project)
    _record(session, user.user_id, project_id, "left" if leaving else "removed", user_id, None)
    _membership_changed(session, project, user_id, None)


# --- invitations ------------------------------------------------------------------------------------------------------


def invite(session: Session, user: Principal, project_id: UUID, r: InvitationRequest) -> InvitationView:
    project, _ = load(session, user.user_id, project_id, "own", lock=True)
    person = session.scalar(
        select(DeveloperProfile)
        .join(User, User.user_id == DeveloperProfile.user_id)
        .where(DeveloperProfile.username == r.username, User.status == "active")
        .with_for_update(read=True, of=User)
    )
    if person is None:  # the same answer for closed accounts
        raise ProblemError(404, "not_found", "No developer who can be invited has this username.")
    if person.user_id == project.owner_id:
        raise ProblemError(409, "already_owner", "The owner already has full access.")
    if session.get(Collaborator, (project_id, person.user_id)):
        raise ProblemError(409, "already_collaborator", "This person already works on the project.")
    now = datetime.now(UTC)
    session.execute(delete(Invitation).where(Invitation.project_id == project_id, Invitation.expires_at <= now))
    open_already = select(Invitation.invitation_id).where(
        Invitation.project_id == project_id, Invitation.user_id == person.user_id
    )
    if session.scalar(open_already):
        raise ProblemError(409, "already_invited", "This person has an open invitation. Withdraw it to change it.")
    invitation = Invitation(
        project_id=project_id, user_id=person.user_id, role=r.role, expires_at=now + INVITATION_LIFETIME
    )
    session.add(invitation)
    session.flush()
    _record(session, user.user_id, project_id, "invited", person.user_id, r.role)
    event = ProjectInvitation(
        project_id=project_id,
        owner_id=project.owner_id,
        invitation_id=invitation.invitation_id,
        user_id=person.user_id,
    )
    outbox.publish(session, "project.invitation_created", event)
    return InvitationView(
        invitation_id=invitation.invitation_id,
        username=person.username,
        role=r.role,
        expires_at=invitation.expires_at,
    )


def invitations(session: Session, user: Principal, project_id: UUID) -> list[InvitationView]:
    load(session, user.user_id, project_id, "own")
    rows = session.execute(
        select(Invitation.invitation_id, DeveloperProfile.username, Invitation.role, Invitation.expires_at)
        .join(DeveloperProfile, DeveloperProfile.user_id == Invitation.user_id)
        .where(Invitation.project_id == project_id, Invitation.expires_at > datetime.now(UTC))
        .order_by(DeveloperProfile.username)
    )
    return [InvitationView.model_validate(row._asdict()) for row in rows]


def withdraw(session: Session, user: Principal, project_id: UUID, invitation_id: UUID) -> None:
    load(session, user.user_id, project_id, "own", lock=True)
    invitation = session.get(Invitation, invitation_id)
    if invitation is None or invitation.project_id != project_id:
        raise NO_INVITATION
    session.delete(invitation)
    _record(session, user.user_id, project_id, "withdrawn", invitation.user_id, None)


def my_invitations(session: Session, user: Principal) -> list[MyInvitation]:
    rows = session.execute(
        select(
            Invitation.invitation_id,
            Invitation.project_id,
            Project.title,
            DeveloperProfile.username.label("owner_username"),
            DeveloperProfile.display_name.label("owner_name"),
            Invitation.role,
            Invitation.expires_at,
        )
        .join(Project, Project.project_id == Invitation.project_id)
        .join(DeveloperProfile, DeveloperProfile.user_id == Project.owner_id)
        .join(User, User.user_id == Project.owner_id)
        .where(Invitation.user_id == user.user_id, Invitation.expires_at > datetime.now(UTC), User.status == "active")
        .order_by(Invitation.expires_at)
    )
    return [MyInvitation.model_validate(row._asdict()) for row in rows]


def answer(session: Session, user: Principal, invitation_id: UUID, *, accept: bool) -> None:
    """Accept or decline. The invitation is deleted, so it works once."""
    query = select(Invitation.project_id).where(
        Invitation.invitation_id == invitation_id, Invitation.user_id == user.user_id
    )
    project_id = session.scalar(query)
    # Locked before the invitation is read for good: withdrawing it, or a second answer, waits here.
    project = session.get(Project, project_id, with_for_update=True) if project_id else None
    invitation = session.get(Invitation, invitation_id) if project else None
    if project is None or invitation is None or invitation.expires_at <= datetime.now(UTC):
        raise NO_INVITATION
    if accept:
        if not active(session, project.owner_id, lock=True):
            raise NO_INVITATION
        if not active(session, user.user_id, lock=True):
            raise ProblemError(403, "forbidden", "Your account is not active.")
        role = cast(CollaboratorRole, invitation.role)
        session.add(Collaborator(project_id=project.project_id, user_id=user.user_id, role=role))
        _membership_changed(session, project, user.user_id, role)
    session.delete(invitation)
    change = "accepted" if accept else "declined"
    _record(session, user.user_id, project.project_id, change, user.user_id, invitation.role if accept else None)
