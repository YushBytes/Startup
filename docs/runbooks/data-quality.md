# Data quality

Run `uv run platform-ops quality` for current results.

| Check | Likely cause | Action |
| --- | --- | --- |
| `order_missing_from_analytics` | The analytics consumer is behind or has dead deliveries | [Queue backlog](queue-backlog.md); then replay |
| `refund_without_purchase` | The purchase event is dead or was never published | Same; if never published, tell Person 1 |
| `refund_exceeds_purchase` | Duplicate refund events, or a real over-refund | Compare with the payment provider at once |
| `order_paid_twice` | A payment webhook was handled twice | Tell Person 1; check for a double entitlement |
| `event_in_the_future` | A server clock is wrong | Fix time synchronisation |

After fixing the data, recalculate: `uv run platform-ops metrics-compute --since DATE`.
