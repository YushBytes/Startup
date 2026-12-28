"""AI: cost of calls, searchable documentation, evaluation scores

Owner: Person 2
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects import postgresql

revision = "0016_ai"
down_revision = "0015_entitlement_list"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "ai_calls",
        sa.Column("call_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("correlation_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint("outcome IN ('ok', 'error', 'invalid')", name=op.f("ck_ai_calls_outcome")),
        sa.PrimaryKeyConstraint("call_id", name=op.f("pk_ai_calls")),
    )
    op.create_index(op.f("ix_ai_calls_created_at"), "ai_calls", ["created_at"])
    op.create_table(
        "rag_chunks",
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("release_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("ref", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("os", sa.String(), nullable=True),
        sa.Column("runtime", sa.String(), nullable=True),
        sa.Column("embedding_model", sa.String(), nullable=False),
        sa.Column("embedding", VECTOR(768), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint(
            "kind IN ('page', 'documentation', 'installation', 'known_issue')", name=op.f("ck_rag_chunks_kind")
        ),
        sa.PrimaryKeyConstraint("chunk_id", name=op.f("pk_rag_chunks")),
        sa.UniqueConstraint(
            "project_id",
            "release_id",
            "kind",
            "ref",
            "position",
            name=op.f("uq_rag_chunks_project_id_release_id_kind_ref_position"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(
        "ix_rag_chunks_embedding",
        "rag_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_table(
        "ai_evaluations",
        sa.Column("evaluation_id", sa.Uuid(), nullable=False),
        sa.Column("suite", sa.String(), nullable=False),
        sa.Column("dataset_sha256", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("cases", sa.Integer(), nullable=False),
        sa.Column("scores", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.PrimaryKeyConstraint("evaluation_id", name=op.f("pk_ai_evaluations")),
    )
    op.create_index(op.f("ix_ai_evaluations_suite_created_at"), "ai_evaluations", ["suite", "created_at"])


def downgrade() -> None:
    op.drop_table("ai_evaluations")
    op.drop_table("rag_chunks")
    op.drop_table("ai_calls")
