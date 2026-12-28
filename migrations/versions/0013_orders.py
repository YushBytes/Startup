"""orders, payments and what sellers are owed

Owner: Person 1
"""

import sqlalchemy as sa
from alembic import op

revision = "0013_orders"
down_revision = "0012_releases"
branch_labels = None
depends_on = None

# What was agreed and what is owed never changes. A correction is a new entry.
PROTECT = """
CREATE FUNCTION refuse_commerce_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'rows of % cannot be changed or deleted', TG_TABLE_NAME USING ERRCODE = 'integrity_constraint_violation';
END $$;
CREATE TRIGGER order_items_fixed BEFORE UPDATE OR DELETE ON order_items
    FOR EACH ROW EXECUTE FUNCTION refuse_commerce_change();
CREATE TRIGGER seller_ledger_fixed BEFORE UPDATE OR DELETE ON seller_ledger
    FOR EACH ROW EXECUTE FUNCTION refuse_commerce_change();
"""


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("buyer_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), server_default="pending", nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("total_minor", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=True),
        sa.Column("provider_ref", sa.String(), nullable=True),
        sa.Column("payment_ref", sa.String(), nullable=True),
        sa.Column("checkout_url", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "checked_at", sa.DateTime(timezone=True), nullable=True, comment="When the provider was last asked about it"
        ),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_orders_currency")),
        sa.CheckConstraint("status <> 'paid' OR paid_at IS NOT NULL", name=op.f("ck_orders_paid_since")),
        sa.CheckConstraint(
            "status <> 'paid' OR total_minor = 0 OR payment_ref IS NOT NULL", name=op.f("ck_orders_paid_with")
        ),
        sa.CheckConstraint("status IN ('pending', 'paid', 'expired', 'cancelled')", name=op.f("ck_orders_status")),
        sa.CheckConstraint("total_minor >= 0", name=op.f("ck_orders_total")),
        sa.ForeignKeyConstraint(["buyer_id"], ["users.user_id"], name=op.f("fk_orders_buyer_id_users")),
        sa.PrimaryKeyConstraint("order_id", name=op.f("pk_orders")),
        sa.UniqueConstraint("buyer_id", "idempotency_key", name=op.f("uq_orders_buyer_id_idempotency_key")),
        sa.UniqueConstraint("provider", "payment_ref", name=op.f("uq_orders_provider_payment_ref")),
        sa.UniqueConstraint("provider", "provider_ref", name=op.f("uq_orders_provider_provider_ref")),
    )
    op.create_index("ix_orders_buyer", "orders", ["buyer_id", "created_at"], unique=False)
    op.create_index(
        "ix_orders_open", "orders", ["created_at"], unique=False, postgresql_where=sa.text("status <> 'paid'")
    )
    op.create_table(
        "payment_events",
        sa.Column("payment_event_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("provider_event_id", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("payment_ref", sa.String(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("solved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"], name=op.f("fk_payment_events_order_id_orders")),
        sa.PrimaryKeyConstraint("payment_event_id", name=op.f("pk_payment_events")),
        sa.UniqueConstraint("provider", "provider_event_id", name=op.f("uq_payment_events_provider_provider_event_id")),
    )
    op.create_index(op.f("ix_payment_events_order_id"), "payment_events", ["order_id"], unique=False)
    op.create_index("ix_payment_events_payment", "payment_events", ["provider", "payment_ref"], unique=False)
    op.create_table(
        "order_items",
        sa.Column("order_item_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("release_id", sa.Uuid(), nullable=True),
        sa.Column("seller_id", sa.Uuid(), nullable=False),
        sa.Column("project_title", sa.String(), nullable=False),
        sa.Column("offer_name", sa.String(), nullable=False),
        sa.Column("version_label", sa.String(), nullable=True),
        sa.Column("sha256", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("billing", sa.String(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("commission_minor", sa.Integer(), nullable=False),
        sa.Column("licence_code", sa.String(), nullable=False),
        sa.Column("licence_version", sa.String(), nullable=False),
        sa.Column("licence_text", sa.String(), nullable=False),
        sa.Column("max_users", sa.Integer(), nullable=True),
        sa.Column("update_months", sa.Integer(), nullable=True),
        sa.Column("support", sa.String(), nullable=False),
        sa.CheckConstraint(
            "amount_minor >= 0 AND commission_minor BETWEEN 0 AND amount_minor", name=op.f("ck_order_items_amounts")
        ),
        sa.ForeignKeyConstraint(["offer_id"], ["offers.offer_id"], name=op.f("fk_order_items_offer_id_offers")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"], name=op.f("fk_order_items_order_id_orders")),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.project_id"], name=op.f("fk_order_items_project_id_projects")
        ),
        sa.ForeignKeyConstraint(
            ["release_id"], ["releases.release_id"], name=op.f("fk_order_items_release_id_releases")
        ),
        sa.ForeignKeyConstraint(["seller_id"], ["users.user_id"], name=op.f("fk_order_items_seller_id_users")),
        sa.PrimaryKeyConstraint("order_item_id", name=op.f("pk_order_items")),
        sa.UniqueConstraint("order_id", "offer_id", name=op.f("uq_order_items_order_id_offer_id")),
    )
    op.create_index(op.f("ix_order_items_offer_id"), "order_items", ["offer_id"], unique=False)
    op.create_index(op.f("ix_order_items_project_id"), "order_items", ["project_id"], unique=False)
    op.create_table(
        "seller_ledger",
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("seller_id", sa.Uuid(), nullable=False),
        sa.Column("order_item_id", sa.Uuid(), nullable=False),
        sa.Column("entry", sa.String(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("gross_minor", sa.BigInteger(), nullable=False),
        sa.Column("commission_minor", sa.BigInteger(), nullable=False),
        sa.Column("net_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("entry IN ('sale')", name=op.f("ck_seller_ledger_entry")),
        sa.CheckConstraint("net_minor = gross_minor - commission_minor", name=op.f("ck_seller_ledger_adds_up")),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["order_items.order_item_id"], name=op.f("fk_seller_ledger_order_item_id_order_items")
        ),
        sa.ForeignKeyConstraint(["seller_id"], ["users.user_id"], name=op.f("fk_seller_ledger_seller_id_users")),
        sa.PrimaryKeyConstraint("entry_id", name=op.f("pk_seller_ledger")),
    )
    op.create_index("ix_seller_ledger_seller", "seller_ledger", ["seller_id", "currency"], unique=False)
    op.create_index(
        "uq_seller_ledger_sale",
        "seller_ledger",
        ["order_item_id"],
        unique=True,
        postgresql_where=sa.text("entry = 'sale'"),
    )
    op.execute(PROTECT)


def downgrade() -> None:
    op.drop_index("uq_seller_ledger_sale", table_name="seller_ledger", postgresql_where=sa.text("entry = 'sale'"))
    op.drop_index("ix_seller_ledger_seller", table_name="seller_ledger")
    op.drop_table("seller_ledger")
    op.drop_index(op.f("ix_order_items_project_id"), table_name="order_items")
    op.drop_index(op.f("ix_order_items_offer_id"), table_name="order_items")
    op.drop_table("order_items")
    op.drop_index("ix_payment_events_payment", table_name="payment_events")
    op.drop_index(op.f("ix_payment_events_order_id"), table_name="payment_events")
    op.drop_table("payment_events")
    op.drop_index("ix_orders_open", table_name="orders", postgresql_where=sa.text("status <> 'paid'"))
    op.drop_index("ix_orders_buyer", table_name="orders")
    op.drop_table("orders")
    op.execute("DROP FUNCTION refuse_commerce_change()")
