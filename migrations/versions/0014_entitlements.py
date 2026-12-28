"""entitlements, downloads, refunds, disputes and payouts

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op

revision = "0014_entitlements"
down_revision = "0013_orders"
branch_labels = None
depends_on = None

CHECKS = [
    ("orders", "ck_orders_status", "status IN ('pending', 'paid', 'expired', 'cancelled', 'refunded')"),
    ("orders", "ck_orders_refunded", "refunded_minor BETWEEN 0 AND total_minor"),
    ("seller_ledger", "ck_seller_ledger_entry", "entry IN ('sale', 'refund', 'payout')"),
    ("seller_ledger", "ck_seller_ledger_adds_up", "entry = 'payout' OR net_minor = gross_minor - commission_minor"),
    (
        "seller_ledger",
        "ck_seller_ledger_source",
        "(entry = 'payout') = (payout_id IS NOT NULL) AND (entry = 'payout') = (order_item_id IS NULL) "
        "AND (entry = 'refund') = (refund_id IS NOT NULL)",
    ),
]
# Orders that were paid before access existed.
BACKFILL = """
INSERT INTO entitlements (entitlement_id, user_id, project_id, offer_id, order_item_id, release_id, updates_until)
SELECT gen_random_uuid(), o.buyer_id, i.project_id, i.offer_id, i.order_item_id, i.release_id,
       o.created_at + make_interval(months => i.update_months)
FROM order_items i JOIN orders o USING (order_id)
WHERE o.status = 'paid' AND i.kind = 'source_code'
"""


def upgrade() -> None:
    op.create_table(
        "payouts",
        sa.Column("payout_id", sa.Uuid(), nullable=False),
        sa.Column("seller_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_payouts_amount")),
        sa.ForeignKeyConstraint(["recorded_by"], ["users.user_id"], name=op.f("fk_payouts_recorded_by_users")),
        sa.ForeignKeyConstraint(["seller_id"], ["users.user_id"], name=op.f("fk_payouts_seller_id_users")),
        sa.PrimaryKeyConstraint("payout_id", name=op.f("pk_payouts")),
        sa.UniqueConstraint("reference", name=op.f("uq_payouts_reference")),
    )
    op.create_index(op.f("ix_payouts_seller_id"), "payouts", ["seller_id"], unique=False)
    op.create_table(
        "disputes",
        sa.Column("dispute_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("provider_ref", sa.String(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('open', 'won', 'lost')", name=op.f("ck_disputes_status")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"], name=op.f("fk_disputes_order_id_orders")),
        sa.PrimaryKeyConstraint("dispute_id", name=op.f("pk_disputes")),
        sa.UniqueConstraint("order_id", "provider_ref", name=op.f("uq_disputes_order_id_provider_ref")),
    )
    op.create_table(
        "refunds",
        sa.Column("refund_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(), server_default="refund", nullable=False),
        sa.Column("status", sa.String(), server_default="requested", nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(), server_default="", nullable=False),
        sa.Column("answer", sa.String(), server_default="", nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_ref", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('refund', 'chargeback')", name=op.f("ck_refunds_kind")),
        sa.CheckConstraint(
            "status IN ('requested', 'approved', 'rejected', 'failed', 'completed')", name=op.f("ck_refunds_status")
        ),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_refunds_amount")),
        sa.ForeignKeyConstraint(["decided_by"], ["users.user_id"], name=op.f("fk_refunds_decided_by_users")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"], name=op.f("fk_refunds_order_id_orders")),
        sa.ForeignKeyConstraint(["requested_by"], ["users.user_id"], name=op.f("fk_refunds_requested_by_users")),
        sa.PrimaryKeyConstraint("refund_id", name=op.f("pk_refunds")),
        sa.UniqueConstraint("order_id", "kind", "provider_ref", name=op.f("uq_refunds_order_id_kind_provider_ref")),
    )
    op.create_index("ix_refunds_status", "refunds", ["status", "created_at"], unique=False)
    op.create_index(
        "uq_refunds_open",
        "refunds",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('requested', 'approved')"),
    )
    op.create_table(
        "entitlements",
        sa.Column("entitlement_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("order_item_id", sa.Uuid(), nullable=False),
        sa.Column("release_id", sa.Uuid(), nullable=False, comment="The version that was bought"),
        sa.Column("updates_until", sa.DateTime(timezone=True), nullable=True, comment="Empty: all later versions"),
        sa.Column("status", sa.String(), server_default="active", nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(status = 'revoked') = (revoked_at IS NOT NULL)", name=op.f("ck_entitlements_revoked_since")
        ),
        sa.CheckConstraint("status IN ('active', 'revoked')", name=op.f("ck_entitlements_status")),
        sa.ForeignKeyConstraint(["offer_id"], ["offers.offer_id"], name=op.f("fk_entitlements_offer_id_offers")),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["order_items.order_item_id"], name=op.f("fk_entitlements_order_item_id_order_items")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_entitlements_project_id_projects")
        ),
        sa.ForeignKeyConstraint(
            ["release_id"], ["releases.release_id"], name=op.f("fk_entitlements_release_id_releases")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name=op.f("fk_entitlements_user_id_users")),
        sa.PrimaryKeyConstraint("entitlement_id", name=op.f("pk_entitlements")),
        sa.UniqueConstraint("order_item_id", name=op.f("uq_entitlements_order_item_id")),
    )
    op.create_index(op.f("ix_entitlements_project_id"), "entitlements", ["project_id"], unique=False)
    op.create_index(
        "uq_entitlements_offer",
        "entitlements",
        ["user_id", "offer_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "refund_items",
        sa.Column("refund_id", sa.Uuid(), nullable=False),
        sa.Column("order_item_id", sa.Uuid(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_refund_items_amount")),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["order_items.order_item_id"], name=op.f("fk_refund_items_order_item_id_order_items")
        ),
        sa.ForeignKeyConstraint(["refund_id"], ["refunds.refund_id"], name=op.f("fk_refund_items_refund_id_refunds")),
        sa.PrimaryKeyConstraint("refund_id", "order_item_id", name=op.f("pk_refund_items")),
    )
    op.create_table(
        "downloads",
        sa.Column("download_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("release_id", sa.Uuid(), nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("entitlement_id", sa.Uuid(), nullable=True),
        sa.Column("via", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("(via = 'entitled') = (entitlement_id IS NOT NULL)", name=op.f("ck_downloads_entitled_by")),
        sa.CheckConstraint("via IN ('entitled', 'team', 'staff')", name=op.f("ck_downloads_via")),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["artifact_reports.artifact_id"], name=op.f("fk_downloads_artifact_id_artifact_reports")
        ),
        sa.ForeignKeyConstraint(
            ["entitlement_id"], ["entitlements.entitlement_id"], name=op.f("fk_downloads_entitlement_id_entitlements")
        ),
        sa.ForeignKeyConstraint(["release_id"], ["releases.release_id"], name=op.f("fk_downloads_release_id_releases")),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name=op.f("fk_downloads_user_id_users")),
        sa.PrimaryKeyConstraint("download_id", name=op.f("pk_downloads")),
    )
    op.create_index(op.f("ix_downloads_entitlement_id"), "downloads", ["entitlement_id"], unique=False)
    op.create_index(op.f("ix_downloads_user_id"), "downloads", ["user_id"], unique=False)
    op.add_column("orders", sa.Column("refunded_minor", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("seller_ledger", sa.Column("refund_id", sa.Uuid(), nullable=True))
    op.add_column("seller_ledger", sa.Column("payout_id", sa.Uuid(), nullable=True))
    op.alter_column("seller_ledger", "order_item_id", existing_type=sa.UUID(), nullable=True)
    op.create_unique_constraint(op.f("uq_seller_ledger_payout_id"), "seller_ledger", ["payout_id"])
    op.create_unique_constraint(
        op.f("uq_seller_ledger_refund_id_order_item_id"), "seller_ledger", ["refund_id", "order_item_id"]
    )
    op.create_foreign_key(
        op.f("fk_seller_ledger_refund_id_refunds"), "seller_ledger", "refunds", ["refund_id"], ["refund_id"]
    )
    op.create_foreign_key(
        op.f("fk_seller_ledger_payout_id_payouts"), "seller_ledger", "payouts", ["payout_id"], ["payout_id"]
    )
    for table, name, rule in CHECKS:
        op.drop_constraint(op.f(name), table, type_="check", if_exists=True)
        op.create_check_constraint(op.f(name), table, rule)
    op.execute(BACKFILL)


def downgrade() -> None:
    # This fails, and changes nothing, once there is a refund or a payout: the older version cannot hold them.
    for table, name, rule in [
        ("orders", "ck_orders_status", "status IN ('pending', 'paid', 'expired', 'cancelled')"),
        ("seller_ledger", "ck_seller_ledger_entry", "entry IN ('sale')"),
        ("seller_ledger", "ck_seller_ledger_adds_up", "net_minor = gross_minor - commission_minor"),
    ]:
        op.drop_constraint(op.f(name), table, type_="check")
        op.create_check_constraint(op.f(name), table, rule)
    op.drop_constraint(op.f("ck_orders_refunded"), "orders", type_="check")
    op.drop_constraint(op.f("ck_seller_ledger_source"), "seller_ledger", type_="check")
    op.drop_constraint(op.f("fk_seller_ledger_payout_id_payouts"), "seller_ledger", type_="foreignkey")
    op.drop_constraint(op.f("fk_seller_ledger_refund_id_refunds"), "seller_ledger", type_="foreignkey")
    op.drop_constraint(op.f("uq_seller_ledger_refund_id_order_item_id"), "seller_ledger", type_="unique")
    op.drop_constraint(op.f("uq_seller_ledger_payout_id"), "seller_ledger", type_="unique")
    op.alter_column("seller_ledger", "order_item_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("seller_ledger", "payout_id")
    op.drop_column("seller_ledger", "refund_id")
    op.drop_column("orders", "refunded_minor")
    op.drop_index(op.f("ix_downloads_user_id"), table_name="downloads")
    op.drop_index(op.f("ix_downloads_entitlement_id"), table_name="downloads")
    op.drop_table("downloads")
    op.drop_table("refund_items")
    op.drop_index("uq_entitlements_offer", table_name="entitlements", postgresql_where=sa.text("status = 'active'"))
    op.drop_index(op.f("ix_entitlements_project_id"), table_name="entitlements")
    op.drop_table("entitlements")
    op.drop_index(
        "uq_refunds_open", table_name="refunds", postgresql_where=sa.text("status IN ('requested', 'approved')")
    )
    op.drop_index("ix_refunds_status", table_name="refunds")
    op.drop_table("refunds")
    op.drop_table("disputes")
    op.drop_index(op.f("ix_payouts_seller_id"), table_name="payouts")
    op.drop_table("payouts")
