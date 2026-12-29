# What Person 4 needs from others

Persons 1 and 4 are connected and tested together. These items belong to other owners, so they were not built here.

## Everyone

- [ ] Review the proposals: [events](../contracts/events.md), [ADR 1](../adr/0001-foundation.md), [ADR 2](../adr/0002-events-in-postgresql.md).
- [ ] Add tables through the one Alembic history, using `common_utils.db.Base`.
- [ ] Call `setup_logging`, `setup_tracing` and `common_utils.web.install(app)` in every service.
- [ ] On `user.deletion_requested`, erase the person from your own tables and report `user.data_erased`.

## Person 1: core API

- [x] The adapter, the events, the audit records, moderation decisions, account emails and erasure. Person 4 reviewed them, and the
      whole flow passes on the container image: `uv run python -m tests.walkthrough IMAGE`.
- [ ] Connect the payment provider, once the founders choose one ([orders](../p1/orders.md)). Until then only free offers can be ordered.

## Person 2: AI

- [x] Choose the embedding model and its dimension: `gemini-embedding-2`, 768 ([handover](../p2/handover.md)).
- [x] Send analysis results to `POST /api/v1/internal/` routes ([contract](../contracts/core-http.md)) and publish `analysis.completed`.
- [x] Expose the three `ai_*` metrics in the [telemetry contract](../contracts/telemetry.md). They need the AI
      service to be switched on.
- [x] Store evaluation results: in `ai_evaluations`.
- [ ] Review the training export's consent and exclusion rules.

## Person 3: artifacts and security

- [x] Report scans, and ask before every upload and download ([contract](../contracts/core-http.md), [rules](../p1/access.md)).
- [ ] Publish the five `artifact-processing` events: upload, scan, build, download and compatibility check. The build event is
      tested, but never sent until there is an isolated machine ([list for Person 4](../p3/plans.md#a-sandbox)).
- [x] Expose the two `scanner_*` metrics in the [telemetry contract](../contracts/telemetry.md). They need the artifact
      service to be switched on.
- [ ] Run scans and builds in a separate worker with its own timeout and isolation. Scans do. Builds wait for the machine.
- [ ] Choose object storage and its retention, and review the [malicious upload runbook](../runbooks/malicious-upload.md).

## Repository administrator

- [ ] Protect `main`: require a pull request, one review, and the `check`, `security`, `stack` and `image` jobs.
- [ ] Decide whether the repository should be public. The engineering pack is marked "Internal".

## Founders

- [ ] Choose a server and domain, an email provider, and who receives alerts. The [setup](../deployment.md) is ready for them.
- [ ] Choose the payment provider, commission, and refund and payout rules.
- [ ] Confirm retention periods and the legal questions in the [data inventory](../data-inventory.md) with counsel.
