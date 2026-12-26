# Phase 2: what is still needed before release

Everything here was tested on one computer: PostgreSQL in Docker, a local mail server, and stand-ins for GitHub and Have I Been
Pwned. **None of the rows below is verified.**

| Needed | Who | How to verify |
| --- | --- | --- |
| Real email provider | Founders choose, Person 4 sets up | Set the `SMTP_*` settings in staging. Sign up with addresses at two large providers. The emails arrive outside spam, and SPF, DKIM and DMARC pass |
| GitHub OAuth app | Founders create it, Person 1 checks | Link, unlink and delete an account in staging. After each, the access is gone from the person's GitHub settings |
| Have I Been Pwned from staging | Person 4 allows the outgoing connection | A sign-up with a well-known password is refused with `password_compromised` |
| Hosted CI | Person 4 | Today it runs only for pull requests and pushes to `main`. Add the branch to `push` in `ci.yml`, or open a pull request. All jobs pass |
| Staging | Person 4 | Deploy with production settings. `/readyz` answers, migrations run, and two people behind the proxy do not share one sign-in limit (`FORWARDED_ALLOW_IPS`) |
| Review by Person 4 | Person 4 | They approve the changes to their files, listed below |
| **Blocker:** suspension notices | Persons 4 and 1 | Person 4 agrees that Person 1's consumer announces suspensions. See [the proposal](../contracts/core-platform.md) |
| **Blocker:** suspension in staging | Person 4 | With the real worker, decide `suspend_user` on a test account. The enforcement route says `completed`, the old session is refused, and the email arrives. Stop the worker and decide again: it says `pending` |
| **Blocker:** alert on failed suspensions | Person 4 | The alert on dead deliveries reaches a person. Until someone acts, the account stays open |
| Agreement with Person 3 | Persons 1 and 3 | How the import uses `/internal/users/{user_id}/github-token`: public repositories only, the token is never stored or logged, and `github_relink_needed` is shown to the person |
| Website | Frontend owner | Pages for the links and the second factor. The QR code is made in the browser. `device_token` is kept after signing out |
| First administrator | Founders | Signs up, turns on two-factor sign-in, and is then appointed with `core-api set-role`. A second administrator exists, so that one can help the other |
| Retention and re-registration | Founders with counsel | Decide the points at the end of [accounts and access](security.md) |

## What this branch contains

It starts from the approved Phase 1 commit `efa2f6a` and adds accounts, sign-in, roles and developer profiles.

**Tables.** An earlier draft created 20 tables in one migration, 15 of them for projects, publishing and orders. Accounts do not refer
to any of those, so they are left out. `0007_accounts` creates 8 tables: `users`, `user_tokens`, `github_links`, `developer_profiles`,
`developer_verifications`, `rate_limits`, `mfa_factors` and `mfa_recovery_codes`. `0008_suspensions` adds `account_suspensions`.

**The draft branch `feat/p1-core-platform` must not be merged after this one.** Both create the account tables, so Alembic would find two
heads. Later phases move over one at a time, each with a new migration after `0008_suspensions`. A local database made from the draft
branch has to be created again.

**Changes to Person 4's files:**

- `platform_ops/app.py`: the worker also runs the adapter's own `consumers()`.
- `platform_ops/notifications.py`: the SMTP certificate is checked. This also protects their own emails. The `notifications`
  consumer leaves suspensions and their reversal to Person 1's consumer.
- `platform_ops/audit.py`: four new actions, for password, email, second factor and GitHub changes.
- `migrations/env.py`, `tests/conftest.py`, `docker-compose.yml`, `.env.example`, `uv.lock`, and the shared documents.
