"""an index for the list of what a person bought

Owner: Person 1
"""

from alembic import op

revision = "0015_entitlement_list"
down_revision = "0014_entitlements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_entitlements_user", "entitlements", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_entitlements_user", table_name="entitlements")
