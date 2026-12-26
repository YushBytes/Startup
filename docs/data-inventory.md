# Data inventory

What Person 4's module stores. Retention periods are proposals: **the founders must confirm them with qualified
counsel**, along with the points at the end. A test fails if a table is missing here or a period differs from the code.

| Table | Class | Contents and purpose | Kept |
| --- | --- | --- | --- |
| `outbox_events` | Internal | Business events; IDs and states only | 90 days |
| `event_deliveries` | Internal | Delivery status; deleted with its event | 90 days |
| `event_subscriptions` | Internal | Which consumer receives what | While in use |
| `periodic_runs` | Internal | Last success of each recurring task | While in use |
| `search_documents` | Public | Copy of published catalogue fields; rebuildable | While published |
| `search_queries` | Internal | Search text without the person; emails scrubbed | 90 days |
| `analytics_events` | Pseudonymous | Behaviour and orders | 400 days; orders are kept |
| `analytics_consents` | Personal | Consent choices and the matching pseudonym | Until erasure |
| `daily_metrics` | Internal | Daily totals | Not deleted |
| `data_quality_results` | Internal | Latest check results | Latest only |
| `notifications` | Personal | Messages sent to a user; no address | 365 days |
| `email_opt_outs` | Personal | Email choices | Until erasure |
| `moderation_cases` | Confidential | Reported item and status | Not deleted |
| `moderation_reports` | Personal, confidential | Reporter, free text, takedown claimant | Text and reporter 730 days after filing, once decided; takedown notices are kept |
| `moderation_decisions` | Confidential | Decision, moderator, internal note | Not deleted |
| `moderation_appeals` | Personal, confidential | Appeal statement | Until erasure |
| `audit_log` | Confidential | Sensitive actions; append-only | 2555 days |
| `legal_holds` | Confidential | Who is on hold and the case reference | Not deleted |
| `erasure_requests` | Internal | Proof of erasure; former account ID | Not deleted |

Never stored here: passwords, tokens, card data, source code, email addresses (read from Person 1 when sending), IP
addresses or device fingerprints. The one exception is the contact a takedown claimant provides.

## Rights and holds

- **Erasure** starts from `user.deletion_requested`. This module deletes or anonymises its rows and publishes
  `user.data_erased`. Person 1 can finish deleting the account once every module has reported.
- **Export**: `GET /api/v1/privacy/export` returns what this module holds about the caller.
- **A legal hold** stops erasure and retention for that person. Audit and event retention pauses for everyone while any
  hold is active. Releasing the hold carries out a waiting erasure.
- Backups still contain erased people until the backups expire. After a restore, replay erasures: see
  [the restore runbook](runbooks/restore.md).

## Access

Production data is for administrators only. Development and tests use synthetic data. Never copy production data to a
laptop.

## For the founders and counsel

- Legal basis for the pseudonym on orders and publishing without separate consent.
- Retention periods, especially orders, audit entries and takedown notices.
- Keeping takedown notices and audit entries after an erasure request.
- Cross-border terms of the hosting, email and AI providers, once chosen.
