"""catalogue, reviews and evidence of projects

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_publishing"
down_revision = "0010_keep_projects"
branch_labels = None
depends_on = None

CHECKS = {
    "status": "status IN ('draft', 'submitted', 'under_review', 'changes_requested', 'approved', 'published', "
    "'rejected', 'suspended', 'archived')",
    "visibility": "visibility IN ('public', 'unlisted')",
    "published_is_complete": "status <> 'published' OR (published_at IS NOT NULL AND last_published_at IS NOT NULL "
    "AND summary <> '' AND description <> '' AND category IS NOT NULL AND project_type IS NOT NULL)",
    "closed_is_offline": "closed_at IS NULL OR status IN ('archived', 'suspended')",
}


def upgrade() -> None:
    op.create_table(
        "analysis_runs",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("outcome IN ('passed', 'failed', 'error')", name=op.f("ck_analysis_runs_outcome")),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_analysis_runs_project_id_projects")
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_analysis_runs")),
    )
    op.create_index(op.f("ix_analysis_runs_project_id"), "analysis_runs", ["project_id"], unique=False)
    op.create_table(
        "artifact_reports",
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("scan_state", sa.String(), nullable=False),
        sa.Column("build_state", sa.String(), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "build_state IN ('pending', 'passed', 'failed', 'error', 'unsupported')",
            name=op.f("ck_artifact_reports_build_state"),
        ),
        sa.CheckConstraint(
            "scan_state IN ('pending', 'passed', 'failed', 'error', 'unsupported')",
            name=op.f("ck_artifact_reports_scan_state"),
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_artifact_reports_sha256")),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_artifact_reports_project_id_projects")
        ),
        sa.PrimaryKeyConstraint("artifact_id", name=op.f("pk_artifact_reports")),
    )
    op.create_index(op.f("ix_artifact_reports_project_id"), "artifact_reports", ["project_id"], unique=False)
    op.create_table(
        "project_restrictions",
        sa.Column("restriction_id", sa.Uuid(), nullable=False, comment="The decision, unless made by hand"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("by_hand", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("previous_status", sa.String(), nullable=True),
        sa.Column("holds", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "action IN ('suspend_project', 'request_changes')", name=op.f("ck_project_restrictions_action")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_project_restrictions_project_id_projects")
        ),
        sa.PrimaryKeyConstraint("restriction_id", name=op.f("pk_project_restrictions")),
    )
    op.create_index(op.f("ix_project_restrictions_project_id"), "project_restrictions", ["project_id"], unique=False)
    op.create_table(
        "clarification_questions",
        sa.Column("question_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("answer", sa.String(), nullable=True),
        sa.Column("answered_by", sa.Uuid(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["answered_by"], ["users.user_id"], name=op.f("fk_clarification_questions_answered_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_clarification_questions_project_id_projects")
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["analysis_runs.run_id"], name=op.f("fk_clarification_questions_run_id_analysis_runs")
        ),
        sa.PrimaryKeyConstraint("question_id", name=op.f("pk_clarification_questions")),
        sa.UniqueConstraint("run_id", "text", name=op.f("uq_clarification_questions_run_id_text")),
    )
    op.create_index(
        op.f("ix_clarification_questions_project_id"), "clarification_questions", ["project_id"], unique=False
    )
    op.create_table(
        "proposals",
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column("value", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("confidence", sa.Double(), nullable=False),
        sa.Column("evidence", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("status", sa.String(), server_default="pending", nullable=False),
        sa.Column("accepted_value", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected', 'superseded')", name=op.f("ck_proposals_status")
        ),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name=op.f("ck_proposals_confidence")),
        sa.ForeignKeyConstraint(["decided_by"], ["users.user_id"], name=op.f("fk_proposals_decided_by_users")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.project_id"], name=op.f("fk_proposals_project_id_projects")),
        sa.ForeignKeyConstraint(["run_id"], ["analysis_runs.run_id"], name=op.f("fk_proposals_run_id_analysis_runs")),
        sa.PrimaryKeyConstraint("proposal_id", name=op.f("pk_proposals")),
        sa.UniqueConstraint("run_id", "field", name=op.f("uq_proposals_run_id_field")),
    )
    op.create_index(op.f("ix_proposals_project_id"), "proposals", ["project_id"], unique=False)
    op.create_table(
        "submissions",
        sa.Column("submission_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(), server_default="submitted", nullable=False),
        sa.Column("submitted_by", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=True),
        sa.Column("reason_code", sa.String(), nullable=True),
        sa.Column("note", sa.String(), server_default="", nullable=False, comment="Shown to the team"),
        sa.Column("evidence", sa.String(), server_default="", nullable=False, comment="Only for staff"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('submitted', 'under_review', 'approved', 'changes_requested', 'rejected', 'published', 'withdrawn')",
            name=op.f("ck_submissions_status"),
        ),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["artifact_reports.artifact_id"], name=op.f("fk_submissions_artifact_id_artifact_reports")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_submissions_project_id_projects")
        ),
        sa.ForeignKeyConstraint(["reviewer_id"], ["users.user_id"], name=op.f("fk_submissions_reviewer_id_users")),
        sa.ForeignKeyConstraint(["submitted_by"], ["users.user_id"], name=op.f("fk_submissions_submitted_by_users")),
        sa.PrimaryKeyConstraint("submission_id", name=op.f("pk_submissions")),
        sa.UniqueConstraint("project_id", "number", name=op.f("uq_submissions_project_id_number")),
    )
    op.create_index("ix_submissions_queue", "submissions", ["status", "created_at"], unique=False)
    op.create_index(
        "uq_submissions_open",
        "submissions",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('submitted', 'under_review', 'approved')"),
    )
    op.add_column("projects", sa.Column("slug", sa.String(), nullable=True))
    op.add_column("projects", sa.Column("summary", sa.String(), server_default="", nullable=False))
    op.add_column("projects", sa.Column("description", sa.String(), server_default="", nullable=False))
    op.add_column("projects", sa.Column("category", sa.String(), nullable=True))
    op.add_column("projects", sa.Column("project_type", sa.String(), nullable=True))
    op.add_column("projects", sa.Column("tags", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False))
    op.add_column("projects", sa.Column("platforms", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False))
    op.add_column("projects", sa.Column("visibility", sa.String(), server_default="public", nullable=False))
    op.add_column("projects", sa.Column("status", sa.String(), server_default="draft", nullable=False))
    op.add_column(
        "projects",
        sa.Column("pending_changes", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
    )
    op.add_column("projects", sa.Column("revision", sa.Integer(), server_default="1", nullable=False))
    op.add_column("projects", sa.Column("ai_allowed", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("projects", sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("projects", sa.Column("last_published_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_projects_catalogue",
        "projects",
        ["last_published_at"],
        unique=False,
        postgresql_where=sa.text("status = 'published'"),
    )
    # Existing projects are drafts. Their owner can choose a better address before publishing.
    op.execute("UPDATE projects SET slug = CASE WHEN closed_at IS NULL THEN 'p-' ELSE 'deleted-' END || project_id")
    op.execute("UPDATE projects SET status = 'archived' WHERE closed_at IS NOT NULL")
    op.alter_column("projects", "slug", nullable=False)
    for name, rule in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_projects_{name}"), "projects", rule)
    op.create_unique_constraint(op.f("uq_projects_slug"), "projects", ["slug"])


def downgrade() -> None:
    for name in CHECKS:
        op.drop_constraint(op.f(f"ck_projects_{name}"), "projects", type_="check")
    op.drop_constraint(op.f("uq_projects_slug"), "projects", type_="unique")
    op.drop_index("ix_projects_catalogue", table_name="projects", postgresql_where=sa.text("status = 'published'"))
    op.drop_column("projects", "last_published_at")
    op.drop_column("projects", "published_at")
    op.drop_column("projects", "ai_allowed")
    op.drop_column("projects", "revision")
    op.drop_column("projects", "pending_changes")
    op.drop_column("projects", "status")
    op.drop_column("projects", "visibility")
    op.drop_column("projects", "platforms")
    op.drop_column("projects", "tags")
    op.drop_column("projects", "project_type")
    op.drop_column("projects", "category")
    op.drop_column("projects", "description")
    op.drop_column("projects", "summary")
    op.drop_column("projects", "slug")
    op.drop_index(
        "uq_submissions_open",
        table_name="submissions",
        postgresql_where=sa.text("status IN ('submitted', 'under_review', 'approved')"),
    )
    op.drop_index("ix_submissions_queue", table_name="submissions")
    op.drop_table("submissions")
    op.drop_index(op.f("ix_proposals_project_id"), table_name="proposals")
    op.drop_table("proposals")
    op.drop_index(op.f("ix_clarification_questions_project_id"), table_name="clarification_questions")
    op.drop_table("clarification_questions")
    op.drop_index(op.f("ix_project_restrictions_project_id"), table_name="project_restrictions")
    op.drop_table("project_restrictions")
    op.drop_index(op.f("ix_artifact_reports_project_id"), table_name="artifact_reports")
    op.drop_table("artifact_reports")
    op.drop_index(op.f("ix_analysis_runs_project_id"), table_name="analysis_runs")
    op.drop_table("analysis_runs")
