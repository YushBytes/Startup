# What Person 4 needs from others

All four modules are connected. These items are still open.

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
- [ ] Write the storage adapter, once the storage is chosen. Until then the service cannot run in staging.
- [ ] Run scans and builds in a separate worker with its own timeout and isolation. Scans do. Builds wait for the machine.
- [ ] Choose object storage and its retention, and review the [malicious upload runbook](../runbooks/malicious-upload.md).

## Repository administrator

- [x] Protect `main`.
- [ ] Decide whether the repository should be public. The engineering pack is marked "Internal".

## Founders

- [ ] Choose a server and domain, an email provider, and who receives alerts. The [setup](../deployment.md) is ready for them.
- [ ] Choose the file storage and its region, and whether a sandbox provider may see uploaded code ([decisions](../p3/plans.md#decisions)).
- [ ] Choose the payment provider, commission, and refund and payout rules.
- [ ] Confirm retention periods and the legal questions in the [data inventory](../data-inventory.md) with counsel.

## Person 4: after those decisions

- [ ] Deploy to a server, once there is one ([guide](../deployment.md)).
- [ ] Set up isolated machines for builds, once the founders choose where ([list](../p3/plans.md#a-sandbox)).
- [x] Everything else: the server setup also covers the AI and artifact services.
