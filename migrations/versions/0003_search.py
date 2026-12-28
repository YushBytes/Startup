"""search

Owner: Person 4
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_table(
        "search_documents",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("project_type", sa.String(), nullable=False),
        sa.Column("tags", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("platforms", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("distributions", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("is_free", sa.Boolean(), nullable=False),
        sa.Column("developer_name", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("words", postgresql.TSVECTOR(), nullable=False),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_search_documents")),
    )
    op.create_index(op.f("ix_search_documents_category"), "search_documents", ["category"], unique=False)
    op.create_index(op.f("ix_search_documents_published_at"), "search_documents", ["published_at"], unique=False)
    op.create_index(
        op.f("ix_search_documents_tags"), "search_documents", ["tags"], unique=False, postgresql_using="gin"
    )
    op.create_index(
        "ix_search_documents_title_trgm",
        "search_documents",
        ["title"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"title": "gin_trgm_ops"},
    )
    op.create_index(
        op.f("ix_search_documents_words"), "search_documents", ["words"], unique=False, postgresql_using="gin"
    )
    op.create_table(
        "search_queries",
        sa.Column("search_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("query", sa.String(), nullable=False),
        sa.Column("filters", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("ranking", sa.String(), nullable=False),
        sa.Column("result_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("search_id", name=op.f("pk_search_queries")),
    )
    op.create_index(op.f("ix_search_queries_created_at"), "search_queries", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_search_queries_created_at"), table_name="search_queries")
    op.drop_table("search_queries")
    op.drop_index(op.f("ix_search_documents_words"), table_name="search_documents", postgresql_using="gin")
    op.drop_index(
        "ix_search_documents_title_trgm",
        table_name="search_documents",
        postgresql_using="gin",
        postgresql_ops={"title": "gin_trgm_ops"},
    )
    op.drop_index(op.f("ix_search_documents_tags"), table_name="search_documents", postgresql_using="gin")
    op.drop_index(op.f("ix_search_documents_published_at"), table_name="search_documents")
    op.drop_index(op.f("ix_search_documents_category"), table_name="search_documents")
    op.drop_table("search_documents")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
