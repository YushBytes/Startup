"""This module's tables. Business records stay with Person 1; everything here can be deleted and made again."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from common_utils.db import Base
from pgvector.sqlalchemy import VECTOR
from sqlalchemy import CheckConstraint, Index, Numeric, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

EMBEDDING_DIMENSIONS = 768  # a change needs a migration and `ai-intelligence rag-rebuild`


class AiCall(Base):
    """One request to a provider: what it cost and how it went, never what it said."""

    __tablename__ = "ai_calls"

    call_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str]
    model: Mapped[str]
    task: Mapped[str]
    prompt_version: Mapped[str]
    outcome: Mapped[str]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cost_usd: Mapped[Any] = mapped_column(Numeric(12, 6))
    duration_ms: Mapped[int]
    correlation_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("outcome IN ('ok', 'error', 'invalid')", name="outcome"),
        Index(None, "created_at"),
    )


class RagChunk(Base):
    """A piece of published documentation and its embedding."""

    __tablename__ = "rag_chunks"

    chunk_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID]
    release_id: Mapped[UUID | None]
    kind: Mapped[str]
    ref: Mapped[str]
    position: Mapped[int]
    text: Mapped[str]
    os: Mapped[str | None]
    runtime: Mapped[str | None]
    embedding_model: Mapped[str]
    embedding: Mapped[Any] = mapped_column(VECTOR(EMBEDDING_DIMENSIONS))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("project_id", "release_id", "kind", "ref", "position", postgresql_nulls_not_distinct=True),
        CheckConstraint("kind IN ('page', 'documentation', 'installation', 'known_issue')", name="kind"),
        Index(
            "ix_rag_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


class AiEvaluation(Base):
    """The scores of one evaluation run, so that prompts and models can be compared."""

    __tablename__ = "ai_evaluations"

    evaluation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    suite: Mapped[str]
    dataset_sha256: Mapped[str]
    model: Mapped[str]
    prompt_version: Mapped[str]
    cases: Mapped[int]
    scores: Mapped[dict[str, float]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (Index(None, "suite", "created_at"),)
