"""account suspensions

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_suspensions"
down_revision = "0007_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_suspensions",
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("previous_status", sa.String(), nullable=True),
        sa.Column("holds", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name=op.f("fk_account_suspensions_user_id_users")),
        sa.PrimaryKeyConstraint("decision_id", name=op.f("pk_account_suspensions")),
    )
    op.create_index(op.f("ix_account_suspensions_user_id"), "account_suspensions", ["user_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_account_suspensions_user_id"), table_name="account_suspensions")
    op.drop_table("account_suspensions")
