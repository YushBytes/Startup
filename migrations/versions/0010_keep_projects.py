"""projects outlive their owner's account

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_keep_projects"
down_revision = "0009_projects"
branch_labels = None
depends_on = None

TABLES = ("project_collaborators", "project_invitations")


def _replace_foreign_keys(ondelete: str | None) -> None:
    for table in TABLES:
        name = op.f(f"fk_{table}_project_id_projects")
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(name, table, "projects", ["project_id"], ["project_id"], ondelete=ondelete)


def upgrade() -> None:
    op.add_column("projects", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    _replace_foreign_keys(None)


def downgrade() -> None:
    _replace_foreign_keys("CASCADE")
    op.drop_column("projects", "closed_at")
