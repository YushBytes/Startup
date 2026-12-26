"""Project search on PostgreSQL full text. The index is derived: `rebuild` recreates it from the catalogue."""

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from common_utils.db import Base
from common_utils.logs import scrub
from event_contracts import EventEnvelope
from event_contracts.payloads import OfferKind
from pydantic import BaseModel, Field
from sqlalchemy import (
    ColumnElement,
    Float,
    Index,
    Select,
    Text,
    cast,
    delete,
    func,
    insert,
    literal,
    literal_column,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, REGCONFIG, TSQUERY, TSVECTOR
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from platform_ops.ports import CorePlatform, PublishedProject
from platform_ops.worker import Consumer

_LOCK = 4_001  # advisory lock class for this index
_ENGLISH = cast(literal("english"), REGCONFIG)


class SearchDocument(Base):
    __tablename__ = "search_documents"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    title: Mapped[str]
    summary: Mapped[str]
    category: Mapped[str]
    project_type: Mapped[str]
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text))
    platforms: Mapped[list[str]] = mapped_column(ARRAY(Text))
    distributions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    is_free: Mapped[bool]
    developer_name: Mapped[str]
    published_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    words: Mapped[Any] = mapped_column(TSVECTOR)

    __table_args__ = (
        Index(None, "words", postgresql_using="gin"),
        Index(
            "ix_search_documents_title_trgm", "title", postgresql_using="gin", postgresql_ops={"title": "gin_trgm_ops"}
        ),
        Index(None, "tags", postgresql_using="gin"),
        Index(None, "category"),
        Index(None, "published_at"),
    )


class SearchQuery(Base):
    """What people searched for, without who they are."""

    __tablename__ = "search_queries"

    search_id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    query: Mapped[str]
    filters: Mapped[list[str]] = mapped_column(ARRAY(Text))
    ranking: Mapped[str]
    result_count: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (Index(None, "created_at"),)


# --- indexing ---------------------------------------------------------------------------------------------------------


def _words(p: PublishedProject) -> ColumnElement[Any]:
    # Hyphens and underscores separate words, so "fastapi-auth" is found by "auth".
    def part(value: str, weight: str) -> ColumnElement[Any]:
        return func.setweight(
            func.to_tsvector(_ENGLISH, re.sub(r"[-_/.]+", " ", value) + " " + value), literal_column(f"'{weight}'")
        )

    return (
        part(p.title, "A")
        .op("||")(part(" ".join([*p.tags, p.category, p.developer_name]), "B"))
        .op("||")(part(p.summary, "C"))
        .op("||")(part(p.description[:100_000], "D"))
    )


def _upsert(session: Session, project: PublishedProject) -> None:
    values: dict[str, Any] = project.model_dump(exclude={"description"})
    for name in ("tags", "platforms", "distributions"):
        values[name] = [v.lower() for v in values[name]]
    values["words"] = _words(project)
    statement = pg_insert(SearchDocument).values(**values)
    session.execute(statement.on_conflict_do_update(index_elements=["project_id"], set_=values))


def refresh(session: Session, core: CorePlatform, project_id: UUID) -> None:
    """Make one project's entry match the catalogue as it is now, whatever order events arrive in."""
    session.execute(text("SELECT pg_advisory_xact_lock_shared(:c)"), {"c": _LOCK})
    session.execute(text("SELECT pg_advisory_xact_lock(:c, hashtext(:id))"), {"c": _LOCK, "id": str(project_id)})
    project = core.published_project(session, project_id)
    if project is None:
        session.execute(delete(SearchDocument).where(SearchDocument.project_id == project_id))
    else:
        _upsert(session, project)


def rebuild(session: Session, core: CorePlatform) -> int:
    """Recreate the index. Searches keep seeing the old one until this transaction commits."""
    session.execute(text("SELECT pg_advisory_xact_lock(:c)"), {"c": _LOCK})
    session.execute(delete(SearchDocument))
    count = 0
    for project in core.published_projects(session):
        _upsert(session, project)
        count += 1
    return count


def consumer(core: CorePlatform) -> Consumer:
    def handle(session: Session, event: EventEnvelope) -> None:
        refresh(session, core, UUID(event.payload["project_id"]))

    types = frozenset({"project.updated", "project.status_changed", "release.published"})
    return Consumer("search-index", types, handle)


# --- querying ---------------------------------------------------------------------------------------------------------

Score = Callable[[ColumnElement[Any]], ColumnElement[Any]]
_WEIGHTS = cast(literal("{0.1, 0.2, 0.4, 1.0}"), ARRAY(Float(24)))


def _text_score(query: ColumnElement[Any]) -> ColumnElement[Any]:
    return func.ts_rank_cd(_WEIGHTS, SearchDocument.words, query, 1)


def _recency_score(query: ColumnElement[Any]) -> ColumnElement[Any]:
    """A small lift for recently updated projects that halves about every four months."""
    days = func.extract("epoch", func.now() - SearchDocument.updated_at) / 86_400
    return _text_score(query) * (1 + 0.2 * func.exp(-days / 180))


# Add an experiment here, compare it with `platform-ops search-eval`, then switch SEARCH_RANKING.
RANKINGS: dict[str, Score] = {"text_v1": _text_score, "recency_v1": _recency_score}
DEFAULT_RANKING = "text_v1"


class SearchRequest(BaseModel):
    q: str = Field(default="", max_length=200)
    category: str | None = Field(default=None, max_length=100)
    project_type: str | None = Field(default=None, max_length=100)
    tag: list[str] = Field(default=[], max_length=10)
    platform: str | None = Field(default=None, max_length=100)
    distribution: OfferKind | None = None
    free: bool | None = None
    sort: Literal["relevance", "newest"] = "relevance"
    page: int = Field(default=1, ge=1, le=100)
    page_size: int = Field(default=20, ge=1, le=50)


class SearchHit(BaseModel):
    project_id: UUID
    title: str
    summary: str
    category: str
    project_type: str
    tags: list[str]
    platforms: list[str]
    distributions: list[str]
    is_free: bool
    developer_name: str
    published_at: datetime


class SearchResponse(BaseModel):
    search_id: UUID | None = Field(description="Send it back with click events. Only the first page has one.")
    total: int
    page: int
    page_size: int
    approximate: bool = Field(description="True when nothing matched every word and near matches are shown")
    items: list[SearchHit]


_HIT_COLUMNS = [getattr(SearchDocument, name) for name in SearchHit.model_fields]


def _filters(r: SearchRequest) -> dict[str, ColumnElement[bool]]:
    d = SearchDocument
    found: dict[str, ColumnElement[bool]] = {}
    if r.category is not None:
        found["category"] = d.category == r.category
    if r.project_type is not None:
        found["project_type"] = d.project_type == r.project_type
    if r.tag:
        found["tag"] = d.tags.contains([t.lower() for t in r.tag])
    if r.platform is not None:
        found["platform"] = d.platforms.contains([r.platform.lower()])
    if r.distribution is not None:
        found["distribution"] = d.distributions.contains([r.distribution])
    if r.free is not None:
        found["free"] = d.is_free == r.free
    return found


def _page(session: Session, r: SearchRequest, matches: Select[Any], order: list[Any]) -> tuple[int, list[SearchHit]]:
    total = session.scalar(select(func.count()).select_from(matches.subquery())) or 0
    if total == 0:
        return 0, []
    # project_id breaks ties, so pages never repeat or skip a result.
    rows = session.execute(
        matches.order_by(*order, SearchDocument.project_id).limit(r.page_size).offset((r.page - 1) * r.page_size)
    )
    return total, [SearchHit.model_validate(dict(row._mapping)) for row in rows]


def search(
    session: Session, r: SearchRequest, ranking: str = DEFAULT_RANKING, *, record: bool = True
) -> SearchResponse:
    filters = _filters(r)
    term = " ".join(r.q.replace("\x00", " ").split())
    matches = select(*_HIT_COLUMNS).where(*filters.values())
    newest = SearchDocument.published_at.desc()
    approximate = False
    if term:
        query = func.websearch_to_tsquery(_ENGLISH, term)
        order = [newest] if r.sort == "newest" else [RANKINGS[ranking](query).desc()]
        total, items = _page(session, r, matches.where(SearchDocument.words.op("@@")(query)), order)
        if total == 0 and '"' not in term and not re.search(r"(^|\s)-", term):
            # Some words match nothing. Accept any of them, unless the person used operators deliberately.
            any_word = cast(func.replace(cast(func.plainto_tsquery(_ENGLISH, term), Text), "&", "|"), TSQUERY)
            loose = matches.where(SearchDocument.words.op("@@")(any_word))
            total, items = _page(session, r, loose, [RANKINGS[ranking](any_word).desc()])
            approximate = total > 0
        if total == 0:
            # Probably a typo. Offer similar titles.
            similar = matches.where(literal(term).op("<%")(SearchDocument.title))
            total, items = _page(session, r, similar, [func.word_similarity(term, SearchDocument.title).desc()])
            approximate = total > 0
    else:
        total, items = _page(session, r, matches, [newest])

    search_id = None
    if record and r.page == 1:
        search_id = session.scalar(
            insert(SearchQuery)
            .values(
                query=scrub(term.lower()),
                filters=sorted(filters),
                ranking=ranking,
                result_count=0 if approximate else total,
            )
            .returning(SearchQuery.search_id)
        )
    return SearchResponse(
        search_id=search_id, total=total, page=r.page, page_size=r.page_size, approximate=approximate, items=items
    )
