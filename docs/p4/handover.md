# Person 4 handover

State of the module after its eight planned phases. "Proposed" means built and tested here, but not yet agreed with the
other owners. Nothing has run in staging or production.

## Modules

| Path | Contents |
| --- | --- |
| `packages/event-contracts` | Event envelope, payloads, catalogue |
| `packages/common-utils` | Settings, database conventions, logs, tracing, HTTP conventions |
| `packages/platform-ops` | Outbox and worker, search, moderation, notifications, analytics, governance, API routes, CLI |
| `infrastructure` | Image, Prometheus alerts, Grafana dashboard |
| `scripts` | `check.sh`, `backup.sh`, `restore.sh`, `restore-drill.sh`, `refresh-collations.sh` |

## Interfaces

- Events: [catalogue and rules](../contracts/events.md). 22 types, version 1.
- HTTP: under `/api/v1`; open `/docs` on a running API. Areas: search, reports, moderation, notifications, analytics,
  privacy, and admin (audit, metrics, legal holds). Errors are `application/problem+json`.
- From Person 1: [the `CorePlatform` adapter](../contracts/core-platform.md).
- From Persons 2 and 3: [metric names](../contracts/telemetry.md).
- Operator commands: `uv run platform-ops --help`.

## Database

19 tables in migrations 0001 to 0006, listed in the [data inventory](../data-inventory.md). Extensions: `vector`,
`pg_trgm`.

## Settings

See `.env.example` and the [deployment guide](../deployment.md).

## Results

Run on 26 December 2026, on a Windows 11 laptop with 8 threads and PostgreSQL 17 in Docker.

| Gate | Command | Result |
| --- | --- | --- |
| Lint, format, types, tests | `bash scripts/check.sh` | 106 tests pass |
| Alert rules | `promtool test rules` (see CI) | Pass |
| Dependencies | `pip-audit` | No known vulnerabilities |
| Secrets in history | `gitleaks git` | No leaks |
| Backup restores | `bash scripts/restore-drill.sh startup_load` | 20 tables and 34,008 rows match |
| Whole system starts | `docker compose --profile app --profile observability up -d --build --wait` | Healthy; also recovered by itself from a database restart |
| Image vulnerabilities | `grype --only-fixed --fail-on high` | No high or critical; 4 medium and 1 low in Python 3.13, fixed only in newer Python versions |
| Load | `uv run python -m tests.load` | Below |

| Measure | Result |
| --- | --- |
| Events, one worker with 8 threads | 153 deliveries per second |
| Search over 10,000 projects, 8 clients | p50 168 ms, p95 339 ms, 39 requests per second |
| Analytics intake, 8 clients | p50 45 ms, p95 71 ms, 169 requests per second |
| Search index rebuild | 10,000 projects in 32 s |

The load generator, API and database shared one laptop, so these show there is room to start. They do not predict a server's
capacity.

The GitHub workflows have not run yet. Their commands were run locally, apart from the release workflow.

## Limits and open points

**Needs another owner**

- Person 1: the adapter. Until it exists nobody can sign in, the catalogue is empty, and staging refuses to start.
- Person 1: apply `moderation.case_decided` and reverse it on an overturned `moderation.appeal_decided`. This module records
  decisions; it does not change projects or accounts.
- Person 1: send password-reset and verification emails directly, not as events.
- Person 2: choose an embedding model, so the vector table can be added.
- Person 3: run long scans and builds with their own worker and timeout ([ADR 2](../adr/0002-events-in-postgresql.md)).

**Needs a team decision**

- Agreement on both ADRs and the contracts in `docs/contracts`.
- Hosting, the email provider, and where alerts are sent.
- Retention periods and the legal questions in the [data inventory](../data-inventory.md).

**Known limits**

- Search understands English word forms only.
- Relevance is checked on 16 synthetic queries. Real queries should replace them.
- Reporting and takedown notices need an account. A public form for rights holders is not built.
- Analytics can be rebuilt from events for 90 days back, which is how long events are kept.
- Notification text is fixed in code, in English.
- The audit log resists mistakes, but someone with database owner rights can still alter it.
