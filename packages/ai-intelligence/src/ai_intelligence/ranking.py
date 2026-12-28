"""Which projects resemble each other. A baseline: the cosine between average embeddings of their public pages.

There is no training here, because custom models have to wait until there is enough good data and a baseline to beat.
"""

from uuid import UUID

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ai_intelligence.models import EMBEDDING_DIMENSIONS, RagChunk


def similar_projects(session: Session, project_id: UUID, limit: int) -> list[UUID]:
    """The most similar first. Empty when the project is not indexed. The index holds only projects that are listed.

    shortcut: reads every page embedding, store one average per project when there are tens of thousands
    """
    average = func.avg(RagChunk.embedding, type_=VECTOR(EMBEDDING_DIMENSIONS))
    page = RagChunk.kind == "page"
    own = select(average).where(page, RagChunk.project_id == project_id).scalar_subquery()
    distance = average.cosine_distance(own)
    query = (
        select(RagChunk.project_id)
        .where(page, RagChunk.project_id != project_id)
        .group_by(RagChunk.project_id)
        .having(distance.is_not(None))
        .order_by(distance, RagChunk.project_id)
        .limit(limit)
    )
    return list(session.scalars(query))
