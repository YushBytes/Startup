"""Runs in the sandbox: what was tried, where, and what came out

Owner: Person 3
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0018_sandbox_runs"
down_revision = "0017_artifacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "sandbox_runs",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("recipe", sa.String(), nullable=False),
        sa.Column("recipe_version", sa.String(), nullable=False),
        sa.Column("image", postgresql.JSONB(), nullable=False),
        sa.Column("limits", postgresql.JSONB(), nullable=False),
        sa.Column("state", sa.String(), server_default="queued", nullable=False),
        sa.Column("reason", sa.String(), server_default="", nullable=False),
        sa.Column("evidence", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("step", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_step_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleaned_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(state IN ('queued', 'starting', 'running')) = (finished_at IS NULL)",
            name=op.f("ck_sandbox_runs_final_has_time"),
        ),
        sa.CheckConstraint(
            "state IN ('queued', 'starting', 'running', 'succeeded', 'failed', 'timed_out', 'out_of_resources', "
            "'cancelled', 'unavailable', 'error')",
            name=op.f("ck_sandbox_runs_state"),
        ),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["artifacts.artifact_id"], name=op.f("fk_sandbox_runs_artifact_id_artifacts")
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_sandbox_runs")),
    )
    op.create_index("ix_sandbox_runs_artifact", "sandbox_runs", ["artifact_id", "created_at"])
    op.create_index(
        "ix_sandbox_runs_due", "sandbox_runs", ["next_step_at"], postgresql_where=sa.text("cleaned_at IS NULL")
    )
    op.create_index(
        "uq_sandbox_runs_active",
        "sandbox_runs",
        ["artifact_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("sandbox_runs")
