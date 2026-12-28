# What Person 4 needs from others

The platform side is ready to connect. These items belong to other owners, so they were not built here.

## Everyone

- [ ] Review the proposals: [events](../contracts/events.md), [ADR 1](../adr/0001-foundation.md), [ADR 2](../adr/0002-events-in-postgresql.md).
- [ ] Add tables through the one Alembic history, using `common_utils.db.Base`.
- [ ] Call `setup_logging`, `setup_tracing` and `common_utils.web.install(app)` in every service.
- [ ] On `user.deletion_requested`, erase the person from your own tables and report `user.data_erased`.

## Person 1: core API

Blocks sign-in, real search results and staging.

- [ ] Implement the [`CorePlatform` adapter](../contracts/core-platform.md): six methods (all but `release_audience` are proposed), then set `CORE_ADAPTER`.
- [ ] Publish the 12 `core-api` events through the outbox, in the same transaction as each change.
- [ ] Record account, project, payout, revocation and override actions with `audit.record`.
- [ ] Apply `moderation.case_decided`, and reverse it when `moderation.appeal_decided` overturns it. This module records
      decisions; it does not change projects or accounts.
- [ ] Send password-reset and verification emails directly. Their links must never travel as events.
- [ ] Delete the account only after every module has reported `user.data_erased`.
- [ ] Reconcile orders with the payment provider, and confirm the [metric formulas](../contracts/metrics.md).

## Person 2: AI

- [ ] Choose the embedding model and its dimension, so the vector table can be added.
- [ ] Publish `analysis.completed`.
- [ ] Expose the three `ai_*` metrics in the [telemetry contract](../contracts/telemetry.md). The cost and failure alerts
      stay silent until then.
- [ ] Agree where evaluation results are stored, and review the training export's consent and exclusion rules.

## Person 3: artifacts and security

- [ ] Publish the five `artifact-processing` events: upload, scan, build, download and compatibility check.
- [ ] Expose the two `scanner_*` metrics in the [telemetry contract](../contracts/telemetry.md). The stale-scanner alert
      stays silent until then.
- [ ] Run scans and builds in a separate worker with its own timeout and isolation.
- [ ] Choose object storage and its retention, and review the [malicious upload runbook](../runbooks/malicious-upload.md).

## Repository administrator

- [ ] Protect `main`: require a pull request, one review, and the `check`, `security` and `stack` jobs.
- [ ] Decide whether the repository should be public. The engineering pack is marked "Internal".

## Founders

- [ ] Choose hosting, the email provider and where alerts are sent.
- [ ] Confirm retention periods and the legal questions in the [data inventory](../data-inventory.md) with counsel.
