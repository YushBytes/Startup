"""analytics

Owner: Person 4
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analytics_consents",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("analytics", sa.Boolean(), nullable=False),
        sa.Column("ml_training", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_analytics_consents")),
        sa.UniqueConstraint("actor", name=op.f("uq_analytics_consents_actor")),
    )
    op.create_table(
        "analytics_events",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("actor", sa.String(), nullable=True),
        sa.Column("project_id", sa.Uuid(), nullable=True),
        sa.Column("search_id", sa.Uuid(), nullable=True),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.CheckConstraint("source IN ('client', 'event')", name=op.f("ck_analytics_events_source")),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_analytics_events")),
    )
    op.create_index(op.f("ix_analytics_events_actor"), "analytics_events", ["actor"], unique=False)
    op.create_index(
        op.f("ix_analytics_events_name_occurred_at"), "analytics_events", ["name", "occurred_at"], unique=False
    )
    op.create_index(op.f("ix_analytics_events_order_id"), "analytics_events", ["order_id"], unique=False)
    op.create_index(
        op.f("ix_analytics_events_project_id_occurred_at"),
        "analytics_events",
        ["project_id", "occurred_at"],
        unique=False,
    )
    op.create_index(op.f("ix_analytics_events_search_id"), "analytics_events", ["search_id"], unique=False)
    op.create_table(
        "daily_metrics",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("metric", sa.String(), nullable=False),
        sa.Column("dimension", sa.String(), nullable=False, comment="Currency for money, otherwise empty"),
        sa.Column("value", sa.Numeric(), nullable=False),
        sa.PrimaryKeyConstraint("day", "metric", "dimension", name=op.f("pk_daily_metrics")),
    )
    op.create_table(
        "data_quality_results",
        sa.Column("check", sa.String(), nullable=False),
        sa.Column("violations", sa.BigInteger(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("check", name=op.f("pk_data_quality_results")),
    )
    op.create_table(
        "periodic_runs",
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("succeeded_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("task", name=op.f("pk_periodic_runs")),
    )


def downgrade() -> None:
    op.drop_table("periodic_runs")
    op.drop_table("data_quality_results")
    op.drop_table("daily_metrics")
    op.drop_index(op.f("ix_analytics_events_search_id"), table_name="analytics_events")
    op.drop_index(op.f("ix_analytics_events_project_id_occurred_at"), table_name="analytics_events")
    op.drop_index(op.f("ix_analytics_events_order_id"), table_name="analytics_events")
    op.drop_index(op.f("ix_analytics_events_name_occurred_at"), table_name="analytics_events")
    op.drop_index(op.f("ix_analytics_events_actor"), table_name="analytics_events")
    op.drop_table("analytics_events")
    op.drop_table("analytics_consents")
