# Data quality

Run `uv run platform-ops quality` for current results.

| Check | Likely cause | Action |
| --- | --- | --- |
| `order_missing_from_analytics` | The analytics consumer is behind or has dead deliveries | [Queue backlog](queue-backlog.md); then replay |
| `refund_without_purchase` | The purchase event is dead or was never published | Same; if never published, tell Person 1 |
| `refund_exceeds_purchase` | Duplicate refund events, or a real over-refund | Compare with the payment provider at once |
| `order_paid_twice` | A payment webhook was handled twice | Tell Person 1; check for a double entitlement |
| `event_in_the_future` | A server clock is wrong | Fix time synchronisation |
| `payment_needs_attention` | Money arrived or went back that fits no order | An administrator works through `GET /api/v1/admin/payment-problems` ([what each means](../p1/orders.md#messages-from-the-provider)) |
| `refund_failed` | The provider could not pay a refund | An administrator looks at `GET /api/v1/admin/refunds?status=failed`, solves it at the provider and starts a new one |
| `paid_without_access`, `access_without_payment`, `ledger_mismatch` | A bug, or someone changed the database by hand | Stop payouts. Tell Person 1 at once |

After fixing the data, recalculate: `uv run platform-ops metrics-compute --since DATE`.
