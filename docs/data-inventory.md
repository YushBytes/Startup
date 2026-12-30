# Data inventory

What the modules store. Retention periods are proposals: **the founders must confirm them with qualified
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
| `users` | Personal | Email, password hash, role, status | Until erasure; the empty row stays, because the audit log refers to it |
| `user_tokens` | Credentials | Hashes of sessions and single-use links; a new email address, authenticator secret (encrypted) or GitHub check value while it is being set up. Random device tokens, which say nothing about the device | Until used, or cleared at the next sign-in after it expires. Device tokens: 90 days |
| `mfa_factors` | Credentials | Encrypted authenticator secret | Until turned off, reset or erasure |
| `mfa_recovery_codes` | Credentials | Hashes of unused recovery codes | Until used, replaced or erasure |
| `account_suspensions` | Confidential | Which moderation decision suspended an account, and whether it was undone; IDs and states only | Not deleted, like `moderation_decisions` |
| `rate_limits` | Internal | Counts of attempts, under a keyed hash of the network address, email or account | Cleared at the next sign-in after the window ends, which is at most a day |
| `github_links` | Credentials | GitHub ID, login, encrypted token | Until unlinked or erasure |
| `developer_profiles` | Public | Username, name, headline, bio, links | Until erasure |
| `developer_verifications` | Confidential | Who verified a developer, how, the checked link and the evidence | Link and evidence until erasure |
| `projects` | Public once published, confidential before | Owner, address, text, status and settings | The text until the owner's erasure, or until the last collaborator leaves if that is later. The row stays with an ID that leads to an empty account |
| `submissions` | Confidential | What was sent for review, the reviewer, the decision, the note and what was checked | Text, note and evidence as long as the project's text. The row is not deleted |
| `artifact_reports` | Internal | Checksums and check results of files from Person 3; no file contents | Not deleted |
| `releases` | Public once published | Versions: label, notes, file, declared systems and licences | Notes as long as the project's text. The row is not deleted, because customers keep what they bought |
| `offers` | Public once active | Prices and licence terms | Text as long as the project's text. The row is not deleted |
| `project_restrictions` | Confidential | Which moderation decision took a project or version down; IDs and states only | Not deleted, like `moderation_decisions` |
| `orders` | Confidential | Buyer, status, total, the provider's references; no card details | Not deleted: business records. The buyer's ID leads to an empty account after erasure |
| `order_items` | Confidential | What was bought, from whom, and the terms at that moment | Not deleted, and cannot be changed |
| `payment_events` | Confidential | IDs, amount and outcome of each message from the provider; not the message itself | Not deleted |
| `seller_ledger` | Confidential | What sellers are owed, and the commission | Not deleted, and cannot be changed |
| `entitlements` | Confidential | Who may download which versions, and why it ended | Not deleted: business records |
| `downloads` | Personal | Who was allowed to get which file, and when | Not deleted, as evidence for disputes. The user's ID leads to an empty account after erasure |
| `refunds` | Personal, confidential | The buyer's reason, the answer, status and amount | The reason until the buyer's erasure. The row is not deleted |
| `refund_items` | Confidential | How much of which item goes back | Not deleted |
| `disputes` | Confidential | The provider's reference, amount and result | Not deleted |
| `payouts` | Confidential | Transfers to sellers, with the provider's reference | Not deleted |
| `analysis_runs` | Internal | Which AI run read which version of a project | As long as the project's text |
| `proposals` | Confidential | Text suggested by AI, its evidence, and who accepted it | As long as the project's text |
| `clarification_questions` | Confidential | Questions by the AI and the developer's answers | As long as the project's text |
| `ai_calls` | Internal | Cost, duration and outcome of AI requests, without their content | 90 days |
| `rag_chunks` | Internal | Pieces of published project pages and their embeddings | Until the project is no longer public |
| `ai_evaluations` | Internal | Scores of AI evaluation runs on synthetic data | Not deleted |
| `artifacts` | Confidential | Uploaded files: name, size, checksum, state of the scan; not the content and not who uploaded it | Not deleted: customers keep what they bought |
| `artifact_checks` | Confidential | What each security check found: rule, path and line, never the secret itself | Not deleted, as evidence of what was known when |
| `sandbox_runs` | Confidential | Attempts to build a file: recipe, image, limits, result and the end of the output | Not deleted, as evidence of what was tested |
| `project_collaborators` | Confidential | Who works on a project, and their role | Until removed or erasure |
| `project_invitations` | Confidential | Open invitations | Until answered or withdrawn; expired ones until the next invitation for the project, or erasure |

**Files:** the artifact service keeps uploaded source code, and facts and texts taken from it, in its private storage (`ARTIFACTS_STORAGE_DIR`),
as long as the row in `artifacts`. Class: confidential.

Never stored in the database: readable passwords or session tokens, card data, source code, device fingerprints, or readable IP
addresses (see `rate_limits`). Email addresses are in `users`, and in `user_tokens` while a change waits for its link; Person 4's module reads them when sending. The one exception is the contact a takedown claimant provides.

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
