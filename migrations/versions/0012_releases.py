"""versions, offers and licences

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_releases"
down_revision = "0011_publishing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_project_restrictions_action"), "project_restrictions", type_="check")
    op.create_check_constraint(
        op.f("ck_project_restrictions_action"),
        "project_restrictions",
        "action IN ('suspend_project', 'request_changes', 'revoke_access')",
    )
    op.create_table(
        "offers",
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), server_default="draft", nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("billing", sa.String(), nullable=False),
        sa.Column("licence_code", sa.String(), nullable=False),
        sa.Column("licence_version", sa.String(), server_default="", nullable=False),
        sa.Column("licence_text", sa.String(), server_default="", nullable=False),
        sa.Column("max_users", sa.Integer(), nullable=True),
        sa.Column("update_months", sa.Integer(), nullable=True, comment="Later versions included. 0: none, empty: all"),
        sa.Column("support", sa.String(), server_default="", nullable=False),
        sa.Column("hosted_url", sa.String(), nullable=True),
        sa.Column("replaces_offer_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("billing IN ('once', 'monthly', 'yearly')", name=op.f("ck_offers_billing")),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_offers_currency")),
        sa.CheckConstraint(
            "kind = 'hosted' OR (billing = 'once' AND hosted_url IS NULL)", name=op.f("ck_offers_source_code_once")
        ),
        sa.CheckConstraint("kind IN ('hosted', 'source_code')", name=op.f("ck_offers_kind")),
        sa.CheckConstraint("status <> 'active' OR activated_at IS NOT NULL", name=op.f("ck_offers_active_since")),
        sa.CheckConstraint("status IN ('draft', 'active', 'retired')", name=op.f("ck_offers_status")),
        sa.CheckConstraint("amount_minor >= 0", name=op.f("ck_offers_amount")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.project_id"], name=op.f("fk_offers_project_id_projects")),
        sa.ForeignKeyConstraint(
            ["replaces_offer_id"], ["offers.offer_id"], name=op.f("fk_offers_replaces_offer_id_offers")
        ),
        sa.PrimaryKeyConstraint("offer_id", name=op.f("pk_offers")),
    )
    op.create_index(op.f("ix_offers_project_id"), "offers", ["project_id"], unique=False)
    op.create_table(
        "releases",
        sa.Column("release_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version_label", sa.String(), nullable=False),
        sa.Column("notes", sa.String(), server_default="", nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=True),
        sa.Column("declared_systems", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("has_components", sa.Boolean(), nullable=True),
        sa.Column("component_licences", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("status", sa.String(), server_default="draft", nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status = 'draft' OR (published_at IS NOT NULL AND artifact_id IS NOT NULL)",
            name=op.f("ck_releases_published_has_file"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'published', 'withdrawn', 'suspended')", name=op.f("ck_releases_status")
        ),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["artifact_reports.artifact_id"], name=op.f("fk_releases_artifact_id_artifact_reports")
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.project_id"], name=op.f("fk_releases_project_id_projects")),
        sa.PrimaryKeyConstraint("release_id", name=op.f("pk_releases")),
        sa.UniqueConstraint("artifact_id", name=op.f("uq_releases_artifact_id")),
    )
    op.create_index(
        "uq_releases_version", "releases", ["project_id", sa.literal_column("lower(version_label)")], unique=True
    )
    op.add_column(
        "project_restrictions", sa.Column("release_id", sa.Uuid(), nullable=True, comment="Empty: the whole project")
    )
    op.create_foreign_key(
        op.f("fk_project_restrictions_release_id_releases"),
        "project_restrictions",
        "releases",
        ["release_id"],
        ["release_id"],
    )
    op.add_column("submissions", sa.Column("release_id", sa.Uuid(), nullable=True))
    op.add_column(
        "submissions", sa.Column("release", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True)
    )
    op.add_column(
        "submissions", sa.Column("offers", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False)
    )
    op.add_column("submissions", sa.Column("flags", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False))
    op.create_foreign_key(
        op.f("fk_submissions_release_id_releases"), "submissions", "releases", ["release_id"], ["release_id"]
    )


def downgrade() -> None:
    # These rows are about versions, which end with this step.
    op.execute("DELETE FROM project_restrictions WHERE release_id IS NOT NULL")
    op.drop_constraint(op.f("ck_project_restrictions_action"), "project_restrictions", type_="check")
    op.create_check_constraint(
        op.f("ck_project_restrictions_action"),
        "project_restrictions",
        "action IN ('suspend_project', 'request_changes')",
    )
    op.drop_constraint(op.f("fk_submissions_release_id_releases"), "submissions", type_="foreignkey")
    op.drop_column("submissions", "flags")
    op.drop_column("submissions", "offers")
    op.drop_column("submissions", "release")
    op.drop_column("submissions", "release_id")
    op.drop_constraint(op.f("fk_project_restrictions_release_id_releases"), "project_restrictions", type_="foreignkey")
    op.drop_column("project_restrictions", "release_id")
    op.drop_index("uq_releases_version", table_name="releases")
    op.drop_table("releases")
    op.drop_index(op.f("ix_offers_project_id"), table_name="offers")
    op.drop_table("offers")
