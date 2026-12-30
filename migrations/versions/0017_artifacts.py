"""Artifacts: uploaded files and what each check found

Owner: Person 3
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017_artifacts"
down_revision = "0016_ai"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "artifacts",
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("archive_format", sa.String(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("status", sa.String(), server_default="queued", nullable=False),
        sa.Column("scan_state", sa.String(), server_default="pending", nullable=False),
        sa.Column("run", sa.Integer(), server_default="0", nullable=False),
        sa.Column("result_run", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), server_default=now, nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem", sa.String(), nullable=True),
        sa.Column("reported", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')", name=op.f("ck_artifacts_status")
        ),
        sa.CheckConstraint(
            "scan_state IN ('pending', 'passed', 'failed', 'error', 'unsupported')",
            name=op.f("ck_artifacts_scan_state"),
        ),
        sa.CheckConstraint(
            "scan_state <> 'passed' OR result_run IS NOT NULL", name=op.f("ck_artifacts_passed_has_result")
        ),
        sa.PrimaryKeyConstraint("artifact_id", name=op.f("pk_artifacts")),
        sa.UniqueConstraint("project_id", "sha256", name=op.f("uq_artifacts_project_id_sha256")),
    )
    op.create_index(
        "ix_artifacts_due", "artifacts", ["next_run_at"], postgresql_where=sa.text("next_run_at IS NOT NULL")
    )
    op.create_index("ix_artifacts_unreported", "artifacts", ["changed_at"], postgresql_where=sa.text("NOT reported"))
    op.create_table(
        "artifact_checks",
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("run", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pass', 'fail', 'warning', 'error', 'skipped')", name=op.f("ck_artifact_checks_status")
        ),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["artifacts.artifact_id"], name=op.f("fk_artifact_checks_artifact_id_artifacts")
        ),
        sa.PrimaryKeyConstraint("artifact_id", "run", "name", name=op.f("pk_artifact_checks")),
    )


def downgrade() -> None:
    op.drop_table("artifact_checks")
    op.drop_table("artifacts")
