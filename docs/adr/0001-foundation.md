# ADR 1: Shared foundation

Status: proposed by Person 4. Needs agreement from Persons 1, 2 and 3.

## Decisions

- **Python 3.13 and one uv workspace.** One lock file, so everyone runs the same versions.
- **Synchronous SQLAlchemy 2 with psycopg 3.** Simpler to reason about than async. FastAPI runs synchronous handlers
  in a thread pool. An async module can still call shared helpers through `AsyncSession.run_sync`.
- **One Alembic history.** Everyone's tables share `common_utils.db.Base`, which names constraints consistently. A
  test fails on two heads, on a migration that does not reverse, and on a model changed without a migration.
- **UUID primary keys, UTC timestamps with timezone, money as integer minor units.**
- **Errors use `application/problem+json`** (RFC 9457).
- **Configuration comes from the environment.** Local placeholder secrets contain `local-only`, and staging and
  production refuse to start with them.

## Consequences

Nobody can create a second migration root. Changing any of these later touches all four modules.
