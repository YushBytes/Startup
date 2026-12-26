"""What everyone may see: published projects of active developers. Nothing here reads unreviewed text."""

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Literal, get_args
from uuid import UUID

from event_contracts.payloads import OfferKind
from platform_ops.ports import PublishedProject
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.orm import Session

from core_api import evidence, offers, projects, publishing, releases
from core_api.accounts import Request, Username
from core_api.models import DeveloperProfile, Offer, Project, User
from core_api.offers import PublicOffer
from core_api.projects import Category, Platform, Tag
from core_api.releases import PublicRelease
from core_api.settings import ProjectType


class ProjectCard(BaseModel):
    project_id: UUID
    slug: str
    title: str
    summary: str
    category: Category
    project_type: ProjectType
    tags: list[str]
    platforms: list[str]
    developer_username: str
    developer_name: str
    developer_verified: bool = Field(description="An administrator checked one link, not who the developer is")
    published_at: datetime
    updated_at: datetime


class ProjectPage(ProjectCard):
    description: str = Field(description="Text or Markdown from the developer. Clean it before showing it as HTML")
    file: evidence.ReportView | None = Field(description="What was checked, and with what result")
    releases: list[PublicRelease] = Field(description="The newest 20")
    offers: list[PublicOffer] = Field(description="Those that can be taken now")


class Catalogue(BaseModel):
    total: int
    items: list[ProjectCard]


class CatalogueQuery(Request):
    category: Category | None = None
    project_type: ProjectType | None = None
    tag: Tag | None = None
    platform: Platform | None = None
    developer: Username | None = None
    distribution: OfferKind | None = Field(default=None, description="Has an offer of this kind")
    free: bool | None = Field(default=None, description="Has, or does not have, an offer for nothing")
    sort: Literal["newest", "updated", "title"] = "newest"
    page: int = Field(default=1, ge=1, le=1000)
    page_size: int = Field(default=20, ge=1, le=100)


class Taxonomy(BaseModel):
    categories: tuple[str, ...] = get_args(Category)
    project_types: tuple[str, ...] = get_args(ProjectType)
    platforms: tuple[str, ...] = get_args(Platform)


def visible() -> Select[Project, DeveloperProfile]:
    return (
        select(Project, DeveloperProfile)
        .join(DeveloperProfile, DeveloperProfile.user_id == Project.owner_id)
        .join(User, User.user_id == Project.owner_id)
        .where(Project.status == "published", User.status == "active")
    )


def _card(project: Project, developer: DeveloperProfile) -> dict[str, Any]:
    same = ("project_id", "slug", "title", "summary", "category", "project_type", "tags", "platforms", "published_at")
    return {
        **{name: getattr(project, name) for name in same},
        "updated_at": project.last_published_at,  # not updated_at, which would show that something is being prepared
        "developer_username": developer.username,
        "developer_name": developer.display_name,
        "developer_verified": developer.verification == "verified",
    }


def catalogue(session: Session, q: CatalogueQuery) -> Catalogue:
    query = visible().where(Project.visibility == "public")
    if q.category:
        query = query.where(Project.category == q.category)
    if q.project_type:
        query = query.where(Project.project_type == q.project_type)
    if q.tag:
        query = query.where(Project.tags.contains([q.tag]))
    if q.platform:
        query = query.where(Project.platforms.contains([q.platform]))
    if q.developer:
        query = query.where(DeveloperProfile.username == q.developer)
    offered = select(Offer.offer_id).where(Offer.project_id == Project.project_id, offers.available())
    if q.distribution:
        query = query.where(offered.where(Offer.kind == q.distribution).exists())
    if q.free is not None:
        query = query.where(offered.where(Offer.amount_minor == 0).exists() == q.free)
    orders: dict[str, ColumnElement[Any]] = {
        "newest": Project.published_at.desc(),
        "updated": Project.last_published_at.desc(),
        "title": func.lower(Project.title),
    }
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = session.execute(
        query.order_by(orders[q.sort], Project.project_id).limit(q.page_size).offset((q.page - 1) * q.page_size)
    )
    return Catalogue(total=total, items=[ProjectCard.model_validate(_card(p, d)) for p, d in rows])


def page(session: Session, slug: str) -> ProjectPage:
    row = session.execute(visible().where(Project.slug == slug)).one_or_none()
    if row is None:
        raise projects.NOT_FOUND
    project, developer = row
    return ProjectPage(
        **_card(project, developer),
        description=project.description,
        file=publishing.published_file(session, project.project_id),
        releases=releases.public(session, project.project_id),
        offers=offers.public(session, project.project_id),
    )


# --- for the search index ---------------------------------------------------------------------------------------------


def _published(
    project: Project, developer: DeveloperProfile, offered: Sequence[offers.PublicOffer]
) -> PublishedProject:
    names = ("project_id", "title", "summary", "description", "category", "project_type", "published_at")
    return PublishedProject(
        **{name: getattr(project, name) for name in names},
        tags=tuple(project.tags),
        platforms=tuple(project.platforms),
        distributions=tuple(sorted({o.kind for o in offered})),
        is_free=any(o.amount_minor == 0 for o in offered),
        developer_name=developer.display_name,
        updated_at=project.last_published_at,  # type: ignore[arg-type]  # set on every published project
    )


def published_project(session: Session, project_id: UUID) -> PublishedProject | None:
    query = visible().where(Project.visibility == "public", Project.project_id == project_id)
    row = session.execute(query).one_or_none()
    return _published(*row, offers.public(session, project_id)) if row else None


def published_projects(session: Session) -> Iterable[PublishedProject]:
    query = visible().where(Project.visibility == "public").execution_options(yield_per=500)
    for batch in session.execute(query).partitions():
        offered = offers.public_by_project(session, [project.project_id for project, _ in batch])
        for project, developer in batch:
            yield _published(project, developer, offered.get(project.project_id, []))
