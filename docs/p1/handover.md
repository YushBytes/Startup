# Handover of Person 1's part

Start here. The [release list](phase-9-release.md) says what stops a launch.

## Who owns what

| Part | Owner | Where |
| --- | --- | --- |
| Accounts, projects, review, versions, offers, orders, access, refunds, payouts | Person 1 | `packages/core-api` |
| Suggestions and evidence from AI | Person 2 | Calls `/api/v1/internal/` with its own key |
| Files, scans, builds, downloads | Person 3 | Calls `/api/v1/internal/` with its own key |
| Events, worker, search, moderation, notifications, analytics, audit, infrastructure | Person 4 | `packages/platform-ops`, `infrastructure` |

One image, one PostgreSQL database, one list of migrations. Changes and their events are saved in the same transaction, and the worker
delivers the events, so a crash loses nothing.

## Where to read

| Topic | Document |
| --- | --- |
| All routes, who may call them, and contracts for Persons 2 and 3 | [core-http.md](../contracts/core-http.md), or `/docs` on a running API |
| Accounts, roles, two-factor sign-in, examples | [security.md](security.md) |
| Projects and teams | [projects.md](projects.md) |
| Review and publishing | [publishing.md](publishing.md) |
| Versions, offers, licences | [releases.md](releases.md) |
| Orders, payments, choosing a provider | [orders.md](orders.md) |
| Access, refunds, disputes, payouts | [access.md](access.md) |
| Threats, and what stays open | [threat-model.md](threat-model.md) |
| Settings, roles, deployment, rollback | [deployment.md](../deployment.md) |
| When something breaks | [runbooks](../runbooks/README.md) |
| Personal data | [data-inventory.md](../data-inventory.md) |

## Database

Person 1's migrations are 0007 to 0015 in `migrations/versions`. Only add new ones. Once refunds or payouts exist, 0014 refuses to be undone.
Roll back with the older image and leave the schema as it is.

## Regular work

| When | What | Who |
| --- | --- | --- |
| Daily | `GET /api/v1/admin/payment-problems` and `GET /api/v1/admin/refunds` | Administrator |
| Daily | Waiting reviews, `GET /api/v1/submissions` | Moderator |
| On an alert | The runbook named in the alert | Person on call |
| Per payout | Pay the seller outside the system, then record it ([payouts](access.md#payouts)) | Administrator |

## Checks

```bash
bash scripts/check.sh                                  # lint, format, types, all tests
uv run python -m tests.load.core                       # speed with 60,000 orders
bash scripts/restore-drill.sh startup_load             # a backup restores
docker build -f infrastructure/docker/Dockerfile -t candidate .
uv run python -m tests.walkthrough candidate           # the whole flow on the image
```

## Before each release

- [ ] The checks above pass on the exact commit, and hosted CI is green.
- [ ] The walkthrough passes with `--previous` and the image that runs now.
- [ ] No critical or high finding is open.
- [ ] A backup from today was restored.
- [ ] Staging ran the same image, with the provider's sandbox.
- [ ] A person approved the release. Nothing releases itself.
