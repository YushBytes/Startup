# Provider outage

| Provider | What happens | What to do |
| --- | --- | --- |
| Email | In-app notifications still appear. Emails retry for about two hours, then go dead. | When it returns: `uv run platform-ops requeue --consumer email-sender --operator YOU --reason "provider back"` |
| Payments (Person 1) | Paid orders fail with `provider_unavailable` or stay `pending`. Existing access is unaffected. | Do not mark orders as paid by hand. The worker asks the provider again every five minutes. Afterwards look at `GET /api/v1/admin/payment-problems` ([orders](../p1/orders.md)). |
| AI (Person 2) | Analysis and drafts wait. Publishing by hand still works. | Check the gateway's fallback. For high spend, lower its limits before turning it off. |
| Object storage (Person 3) | Uploads and downloads fail. | Tell users. Do not serve files another way. |

Leaked or expired credential: create a new one, deploy it, confirm it works, then revoke the old one. If it leaked, revoke
it first and accept the outage.
