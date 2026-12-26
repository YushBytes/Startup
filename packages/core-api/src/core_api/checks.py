"""Rules that must always hold for money and access. A violation raises Person 4's DataQuality alert."""

from platform_ops.analytics import check_quality
from sqlalchemy.orm import Session

CHECKS = {
    # Work for a person, see GET /admin/payment-problems
    "payment_needs_attention": """
        SELECT count(*) FROM payment_events WHERE solved_at IS NULL AND outcome IN ('unknown_order', 'wrong_checkout',
            'amount_mismatch', 'payment_reused', 'paid_twice', 'account_gone', 'refund_too_large')
    """,
    # Until someone starts a new refund
    "refund_failed": """
        SELECT count(*) FROM refunds f WHERE f.status = 'failed' AND NOT EXISTS (
            SELECT 1 FROM refunds later WHERE later.order_id = f.order_id AND later.created_at > f.created_at)
    """,
    "paid_without_access": """
        WITH refunded AS (SELECT order_item_id, -sum(gross_minor) AS minor FROM seller_ledger
                          WHERE entry = 'refund' GROUP BY order_item_id)
        SELECT count(*) FROM order_items i JOIN orders o USING (order_id)
        LEFT JOIN entitlements e ON e.order_item_id = i.order_item_id AND e.status = 'active'
        LEFT JOIN refunded r ON r.order_item_id = i.order_item_id
        WHERE o.status = 'paid' AND i.kind = 'source_code' AND e.entitlement_id IS NULL
          AND (i.amount_minor = 0 OR i.amount_minor > coalesce(r.minor, 0))
    """,
    "access_without_payment": """
        SELECT count(*) FROM entitlements e JOIN order_items i USING (order_item_id) JOIN orders o USING (order_id)
        WHERE e.status = 'active' AND o.status <> 'paid'
    """,
    "ledger_mismatch": """
        WITH booked AS (SELECT i.order_id, sum(l.gross_minor) AS minor
                        FROM seller_ledger l JOIN order_items i USING (order_item_id) GROUP BY i.order_id)
        SELECT count(*) FROM orders o LEFT JOIN booked b USING (order_id)
        WHERE o.status IN ('paid', 'refunded') AND o.total_minor - o.refunded_minor <> coalesce(b.minor, 0)
    """,
}


def run(session: Session) -> None:
    # shortcut: reads every order each time. When it takes seconds, look at recent orders only.
    check_quality(session, CHECKS)
