# Person 1 foundation (Phase 1)

Status: **proposed**. Persons 2, 3 and 4 have not agreed to the interfaces yet. Terms are in the [glossary](../glossary.md).

## Plan

| Phase 1 item | Where it is | Origin |
| --- | --- | --- |
| Workspace, lock file, CI, event contracts | `pyproject.toml`, `uv.lock`, `.github/workflows` | Already on `main` |
| Settings, database, errors, logs, tracing, `/healthz` | `packages/common-utils` | Person 4's branch, reused |
| Outbox, audit log, `/readyz` | `packages/platform-ops` | Person 4's branch, reused |
| API process, Person 1's settings and service boundaries | `packages/core-api` | Person 1 |
| Glossary, conventions, interface proposals | `docs` | Person 1 |

Accounts came next: see [accounts and access](security.md) and [what the release still needs](phase-2-release.md).

## Conventions

| Topic | Rule |
| --- | --- |
| IDs, time, money | UUID; UTC with timezone; integer minor units with an ISO 4217 code |
| Routes | `/api/v1`. Routes for other modules are under `/api/v1/internal` |
| Validation and errors | Pydantic models; `application/problem+json` with a stable `code`. Rejected values are never echoed |
| Pagination | `page` from 1 and `page_size` up to 100 |
| Authorization | Routes check identity and role. The service function checks ownership. Someone else's private record is 404, not 403 |
| Transactions | The route opens one transaction and service functions join it. Calls to other systems happen outside it |
| Migrations | One Alembic history and one head. Never edit a migration that has been merged |
| Idempotency | `Idempotency-Key` on orders; unique provider event ID on webhooks; `run_id` on analysis results |
| Business events | `outbox.publish` in the same transaction as the change |
| Tracing | `X-Correlation-ID` is kept or created, returned, logged and carried by events. No bodies, tokens or emails in logs |

## Interface proposals

| With | Proposal | Contract |
| --- | --- | --- |
| Person 2 | Sends analysis results as suggestions with confidence and evidence. The developer confirms each one | [core-http](../contracts/core-http.md) |
| Person 3 | Reports artifact ID, checksum and scan outcome, and asks before every upload and download | [core-http](../contracts/core-http.md) |
| Person 4 | Audit records, outbox events, notifications and search updates | [core-platform](../contracts/core-platform.md), [events](../contracts/events.md) |

## Version choices

`uv.lock` holds the exact versions. The shared stack is explained in [ADR 1](../adr/0001-foundation.md) and
[ADR 2](../adr/0002-events-in-postgresql.md). Person 1 added three direct dependencies:

- `cryptography`: encrypts stored GitHub tokens with [Fernet](https://cryptography.io/en/latest/fernet/). Python has no
  authenticated encryption in its standard library.
- `pyotp`: makes and checks the codes of authenticator apps. Added in Phase 2.
- `httpx2`: calls GitHub. The workspace already used it for tests.
