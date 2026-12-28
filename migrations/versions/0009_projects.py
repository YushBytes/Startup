"""developer profile details, projects and their teams

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009_projects"
down_revision = "0008_suspensions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["developer_profiles.user_id"], name=op.f("fk_projects_owner_id_developer_profiles")
        ),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_projects")),
    )
    op.create_index(op.f("ix_projects_owner_id"), "projects", ["owner_id"], unique=False)
    op.create_table(
        "project_collaborators",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("role IN ('editor', 'viewer')", name=op.f("ck_project_collaborators_role")),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.project_id"],
            name=op.f("fk_project_collaborators_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["developer_profiles.user_id"],
            name=op.f("fk_project_collaborators_user_id_developer_profiles"),
        ),
        sa.PrimaryKeyConstraint("project_id", "user_id", name=op.f("pk_project_collaborators")),
    )
    op.create_index(op.f("ix_project_collaborators_user_id"), "project_collaborators", ["user_id"], unique=False)
    op.create_table(
        "project_invitations",
        sa.Column("invitation_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("role IN ('editor', 'viewer')", name=op.f("ck_project_invitations_role")),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.project_id"],
            name=op.f("fk_project_invitations_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["developer_profiles.user_id"], name=op.f("fk_project_invitations_user_id_developer_profiles")
        ),
        sa.PrimaryKeyConstraint("invitation_id", name=op.f("pk_project_invitations")),
        sa.UniqueConstraint("project_id", "user_id", name=op.f("uq_project_invitations_project_id_user_id")),
    )
    op.create_index(op.f("ix_project_invitations_user_id"), "project_invitations", ["user_id"], unique=False)
    op.add_column("developer_profiles", sa.Column("headline", sa.String(), server_default="", nullable=False))
    op.add_column("developer_profiles", sa.Column("portfolio_url", sa.String(), nullable=True))
    op.add_column(
        "developer_profiles",
        sa.Column("social_links", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_developer_profiles_username_lower"), "developer_profiles", "username = lower(username)"
    )
    op.add_column("developer_verifications", sa.Column("claim", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("developer_verifications", "claim")
    op.drop_constraint(op.f("ck_developer_profiles_username_lower"), "developer_profiles")
    op.drop_column("developer_profiles", "social_links")
    op.drop_column("developer_profiles", "portfolio_url")
    op.drop_column("developer_profiles", "headline")
    op.drop_index(op.f("ix_project_invitations_user_id"), table_name="project_invitations")
    op.drop_table("project_invitations")
    op.drop_index(op.f("ix_project_collaborators_user_id"), table_name="project_collaborators")
    op.drop_table("project_collaborators")
    op.drop_index(op.f("ix_projects_owner_id"), table_name="projects")
    op.drop_table("projects")
