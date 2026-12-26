# Phase 8: checks across everything, and what is still needed before release

All results are from one Windows computer with PostgreSQL in Docker. **Hosted CI has not run on this branch**, and nothing was measured in
staging. All blockers in the [Phase 2](phase-2-release.md), [Phase 3](phase-3-release.md), [Phase 4](phase-4-release.md),
[Phase 5](phase-5-release.md), [Phase 6](phase-6-release.md) and [Phase 7](phase-7-release.md) lists still stand.

## Found and fixed

| Problem | Fix |
| --- | --- |
| Lists of orders, projects and refunds, and the search index export, ran extra queries for every row | One query for all rows. A test counts them |
| Failed payments and refunds were only written to the log | Five checks every 15 minutes raise the existing DataQuality alert |
| A stuck query could hold a connection for ever | The API gives up after 20 seconds |
| The API description showed the wrong error format, and not which routes need a session | Both are described, so clients can be generated |
| The list of bought things read all entitlements | An index |

## Measured

`uv run python -m tests.load.core`: 10,000 projects, 60,000 orders, 8 clients at once, one API process on the same computer as the clients.

| | Requests per second | p50 | p95 |
| --- | --- | --- | --- |
| Catalogue | 126 | 62 ms | 83 ms |
| Project page | 149 | 51 ms | 71 ms |
| Own orders | 123 | 62 ms | 93 ms |
| Download decision | 90 | 86 ms | 117 ms |
| Order and payment message, together | 19 | 424 ms | 583 ms |

The target is 1 second for 95% of requests. No order was lost, and every paid order had its access. Results move by about half between
runs. A restore drill with 295,908 rows, orders included, matched row by row.

## Needed

| Needed | Who | How to verify | Status |
| --- | --- | --- | --- |
| Independent security review | Founders | A person outside this work goes through the [threat model](threat-model.md) | Open |
| Hosted CI on the release commit | Person 4 | Green run on the exact commit | Open |
| Separate database roles for the application and migrations | Person 4 | The application cannot drop a trigger | Open |
| Request size limits, private `/internal` and `/metrics` | Person 4 | Requests from outside are refused in staging | Open |
| Alerts reach a person | Person 4 | A test violation arrives | Open |
| The same measurement in staging | Person 4 | p95 below 1 second | Open |
| Review by Person 4 | Person 4 | They approve the changes below | Open |

## Changes to Person 4's files

- `common_utils/db.py`: optional time limit for queries. Only the API uses it.
- `platform_ops/analytics.py`: `check_quality` can run other checks, too.
- `docs/runbooks/data-quality.md`, `docs/runbooks/restore.md`.

## Migration

`0015_entitlement_list` adds one index. On a large table, create it by hand with `CONCURRENTLY` first.
