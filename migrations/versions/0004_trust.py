"""trust

Owner: Person 4
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


# Guards against mistakes, not against the table's owner. Retention sets app.audit_maintenance for its own transaction.
APPEND_ONLY = """
CREATE FUNCTION refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('app.audit_maintenance', true) = 'on' AND TG_OP <> 'UPDATE' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_rows BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION refuse_audit_change();
CREATE TRIGGER audit_log_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_audit_change();
"""


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("target_type", sa.String(), nullable=False),
        sa.Column("target_id", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("correlation_id", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(op.f("ix_audit_log_actor_id"), "audit_log", ["actor", "id"], unique=False)
    op.create_index(op.f("ix_audit_log_occurred_at"), "audit_log", ["occurred_at"], unique=False)
    op.create_index(op.f("ix_audit_log_target_id_id"), "audit_log", ["target_id", "id"], unique=False)
    op.create_table(
        "email_opt_outs",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "category", name=op.f("pk_email_opt_outs")),
    )
    op.create_table(
        "moderation_cases",
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("target_type", sa.String(), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), server_default="open", nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("assigned_to", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('open', 'in_review', 'decided')", name=op.f("ck_moderation_cases_status")),
        sa.PrimaryKeyConstraint("case_id", name=op.f("pk_moderation_cases")),
    )
    op.create_index(
        "ix_moderation_cases_queue",
        "moderation_cases",
        ["status", sa.literal_column("priority DESC"), "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_moderation_cases_active_target",
        "moderation_cases",
        ["target_type", "target_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'decided'"),
    )
    op.create_table(
        "notifications",
        sa.Column("notification_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("link", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("channel IN ('in_app', 'email')", name=op.f("ck_notifications_channel")),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'suppressed', 'failed')", name=op.f("ck_notifications_status")
        ),
        sa.PrimaryKeyConstraint("notification_id", name=op.f("pk_notifications")),
        sa.UniqueConstraint("event_id", "user_id", "channel", name=op.f("uq_notifications_event_id_user_id_channel")),
    )
    op.create_index(
        "ix_notifications_inbox",
        "notifications",
        ["user_id", sa.literal_column("created_at DESC")],
        unique=False,
        postgresql_where=sa.text("channel = 'in_app'"),
    )
    op.create_table(
        "moderation_decisions",
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("reason_code", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=False, comment="Internal; never shown to the owner or reporter"),
        sa.Column("decided_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["moderation_cases.case_id"], name=op.f("fk_moderation_decisions_case_id_moderation_cases")
        ),
        sa.PrimaryKeyConstraint("decision_id", name=op.f("pk_moderation_decisions")),
        sa.UniqueConstraint("case_id", name=op.f("uq_moderation_decisions_case_id")),
    )
    op.create_table(
        "moderation_reports",
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("reporter_id", sa.Uuid(), nullable=True, comment="Null once the reporter's data is erased"),
        sa.Column("reason_code", sa.String(), nullable=False),
        sa.Column("details", sa.String(), nullable=False),
        sa.Column("evidence_urls", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("takedown", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["moderation_cases.case_id"], name=op.f("fk_moderation_reports_case_id_moderation_cases")
        ),
        sa.PrimaryKeyConstraint("report_id", name=op.f("pk_moderation_reports")),
        sa.UniqueConstraint("case_id", "reporter_id", name=op.f("uq_moderation_reports_case_id_reporter_id")),
    )
    op.create_index(
        op.f("ix_moderation_reports_reporter_id_created_at"),
        "moderation_reports",
        ["reporter_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "moderation_appeals",
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("appellant_id", sa.Uuid(), nullable=True),
        sa.Column("statement", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("outcome IN ('upheld', 'overturned')", name=op.f("ck_moderation_appeals_outcome")),
        sa.ForeignKeyConstraint(
            ["decision_id"],
            ["moderation_decisions.decision_id"],
            name=op.f("fk_moderation_appeals_decision_id_moderation_decisions"),
        ),
        sa.PrimaryKeyConstraint("decision_id", name=op.f("pk_moderation_appeals")),
    )
    op.execute(APPEND_ONLY)


def downgrade() -> None:
    op.drop_table("moderation_appeals")
    op.drop_index(op.f("ix_moderation_reports_reporter_id_created_at"), table_name="moderation_reports")
    op.drop_table("moderation_reports")
    op.drop_table("moderation_decisions")
    op.drop_index("ix_notifications_inbox", table_name="notifications", postgresql_where=sa.text("channel = 'in_app'"))
    op.drop_table("notifications")
    op.drop_index(
        "uq_moderation_cases_active_target",
        table_name="moderation_cases",
        postgresql_where=sa.text("status <> 'decided'"),
    )
    op.drop_index("ix_moderation_cases_queue", table_name="moderation_cases")
    op.drop_table("moderation_cases")
    op.drop_table("email_opt_outs")
    op.drop_index(op.f("ix_audit_log_target_id_id"), table_name="audit_log")
    op.drop_index(op.f("ix_audit_log_occurred_at"), table_name="audit_log")
    op.drop_index(op.f("ix_audit_log_actor_id"), table_name="audit_log")
    op.drop_table("audit_log")
    op.execute("DROP FUNCTION refuse_audit_change")
