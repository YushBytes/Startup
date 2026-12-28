# Provider outage

| Provider | What happens | What to do |
| --- | --- | --- |
| Email | In-app notifications still appear. Emails retry for about two hours, then go dead. | When it returns: `uv run platform-ops requeue --consumer email-sender --operator YOU --reason "provider back"` |
| Payments (Person 1) | New orders fail. Existing access is unaffected. | Do not grant access by hand. Reconcile with the provider's records when it returns. |
| AI (Person 2) | Analysis and drafts wait. Publishing by hand still works. | Check the gateway's fallback. For high spend, lower its limits before turning it off. |
| Object storage (Person 3) | Uploads and downloads fail. | Tell users. Do not serve files another way. |

Leaked or expired credential: create a new one, deploy it, confirm it works, then revoke the old one. If it leaked, revoke
it first and accept the outage.
