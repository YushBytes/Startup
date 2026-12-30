# Startup

A marketplace where developers publish software and customers find, assess, buy and use it.

Four people own four parts of one platform. This repository currently holds three of them:

- **Person 1**: accounts, sign-in and roles ([accounts and access](docs/p1/security.md)), developer
  profiles, projects and teams ([projects](docs/p1/projects.md)), the catalogue, reviews and publishing
  ([publishing](docs/p1/publishing.md)), versions, offers and licences ([releases](docs/p1/releases.md)), orders and
  payments without a real provider yet ([orders](docs/p1/orders.md)), access, refunds and payouts ([access](docs/p1/access.md)).
- **Person 2**: model gateway, project analysis, publishing suggestions, compatibility, retrieval and evaluation
  ([handover](docs/p2/handover.md)).
- **Person 4**: infrastructure, events, search, analytics, moderation operations, observability and governance
  ([handover](docs/p4/handover.md)).

Person 3: start with the [handover](docs/p3/handover.md).

## Set up

You need Docker and [uv](https://docs.astral.sh/uv/). uv installs the right Python.

```bash
cp .env.example .env
uv sync --all-packages
docker compose up -d --wait postgres
uv run alembic upgrade head
```

Run the API with `uv run uvicorn core_api.app:create_app --factory --reload`, then open http://127.0.0.1:8000/docs. Emails
are printed in its terminal. To become administrator, sign up, confirm your email and turn on two-factor sign-in
(`/api/v1/me/mfa/start`). Then appoint yourself with:

```bash
uv run core-api set-role you@example.com administrator --operator you --reason "local setup"
```

To run the whole system in containers, with the API, worker, Prometheus and Grafana:

```bash
docker compose --profile app --profile observability up -d --build --wait
```

## Check your change

```bash
bash scripts/check.sh   # lint, format, types and tests, the same as CI
```

Tests create and drop their own `startup_test_*` databases. They do not touch your development data.

## Where things are

| Path | Contents |
| --- | --- |
| `packages/event-contracts` | Event envelope and catalogue ([contract](docs/contracts/events.md)) |
| `packages/common-utils` | Settings, database, logging, tracing and HTTP conventions |
| `packages/core-api` | Accounts, sign-in, roles, and the process that serves every route |
| `packages/platform-ops` | Events worker, search, moderation, notifications, analytics, governance |
| `packages/ai-intelligence` | The AI service: suggestions, compatibility, answers from documentation |
| `packages/artifact-processing` | The artifact service: uploads, security scans, facts about files, downloads |
| `infrastructure`, `scripts` | Image, monitoring, backups |
| `migrations` | One Alembic history for the whole platform |
| `docs/contracts` | What the four modules expect from each other |
| `docs/adr` | Decisions and the reasons for them |
| `docs/runbooks`, `docs/deployment.md` | Operating the platform |

## Working rules

- Team default: branch from `main` as `feat/pX-short-description` and open a pull request. Do not push to `main`. Person 1 currently publishes accepted phases to their feature branch without PRs; see the roadmap below.
- Never commit `.env`, credentials or customer data.
- Before adding a migration, inspect the approved base and coordinate with the team; run `uv run alembic heads`. There must be exactly one head. Do not blindly merge competing migration histories.

Person 4's modules were built with AI assistance (Claude Code).

## Person 1 — implementation and acceptance roadmap

This section is the execution brief for the Person 1 coding agent. It describes intended work, not a claim that every feature exists or that the platform is production-ready.

**Start prompt for Claude Code:** Read this README, the repository instructions and applicable `docs/p1/`, `docs/contracts/`, `docs/adr/` and deployment documentation. Inspect the current repository and remote. Complete the first outstanding Person 1 phase below, including its acceptance checklist. Stop and provide the evidence report for approval before publishing the phase or starting the next. Reuse verified code; fix gaps, do not rebuild sound work.

### Status and branch safety

| Phase | Deliverable | Status |
| --- | --- | --- |
| 1 | API foundation and shared contracts | Published, locally accepted |
| 2 | Accounts, authentication, MFA and authorization | Published, locally accepted |
| 3 | Developer profiles, ownership and collaborators | Published, locally accepted ([release list](docs/p1/phase-3-release.md)) |
| 4 | Catalogue, submissions, review and publishing | Published, locally accepted ([release list](docs/p1/phase-4-release.md)) |
| 5 | Releases, distribution offers, licensing and artifacts | Published, locally accepted ([release list](docs/p1/phase-5-release.md)) |
| 6 | Orders and payment provider integration | Published, locally accepted with a test double. **No real provider** ([release list](docs/p1/phase-6-release.md)) |
| 7 | Entitlements, refunds, cancellation and access | Published, locally accepted with test doubles. **No real provider, no download service** ([release list](docs/p1/phase-7-release.md)) |
| 8 | Integrated verification and production hardening | Published, locally accepted. **Not run in hosted CI or staging** ([release list](docs/p1/phase-8-release.md), [threat model](docs/p1/threat-model.md)) |
| 9 | Staging deployment, release readiness and handover | Handover published, and the full flow passes on the container image locally. **No staging, not ready for production** ([release list](docs/p1/phase-9-release.md), [handover](docs/p1/handover.md)) |

Person 1's publication destination is `origin/feat/p1-core-platform` in `YushBytes/Startup`. The last approved implementation commit before this roadmap was `8e3b9869f73bf9a3dae8823865fbe3ee7b2ace54` (Phase 2). This roadmap is a documentation-only update. The local Phase 3 candidate and its ownership correction must be reviewed before publication.

The historical local branch named `feat/p1-core-platform` contains a divergent early implementation and overlapping migrations. Do NOT push or merge that branch wholesale. Preserve it as reference material. Look for `review/p1-phase3-developers` and any newer local candidate before starting. Do not overwrite another agent's working tree. Fetch the exact remote head and use a fresh review branch or isolated worktree from it. Selectively transplant the Phase 3 implementation commits (including any correction) onto the updated remote baseline; preserve the original candidate and resolve documentation conflicts intentionally. Re-run acceptance checks on the resulting exact commit. Do not reset or rebase shared history.

For each subsequent phase, work from the latest approved remote commit plus any documentation-only updates. Create focused local Conventional Commits. Never publish later-phase code merely because it already exists locally. Following explicit phase approval, verify the destination and its current head, verify the candidate is a descendant, then fast-forward push only the exact approved commit to the feature branch. Verify the SHA remotely. No PR, force-push, or merge to main unless explicitly requested. The phase-specific push workflow does not replace the team's eventual integration review.

### Common instructions for every phase

- Audit existing code, tests, migrations, branch history and contracts first. Follow the actual repo layout and preserve approved behavior. Use the locked dependencies and official documentation for provider integrations; no guessed endpoints, credentials or provider behavior.
- Person 1 owns canonical identity, developer profiles, projects, submissions, releases, offers, orders, licenses and entitlements. Person 2 owns AI behavior; Person 3 owns artifact ingestion, scanning, sandbox execution, compatibility evidence and artifact storage; Person 4 owns event infrastructure, search indexing, analytics, notifications, operations and deployment. Coordinate with them through typed versioned contracts. Do not duplicate their subsystems. Mark unagreed interfaces as proposed.
- Keep the core a modular API using PostgreSQL as the authoritative store. Use /api/v1, typed schemas, service-layer authorization, consistent errors, pagination, stable identifiers, UTC timestamps, integer minor-unit monetary values with explicit currency, constraints and transactions. Keep one coherent Alembic migration history; add migrations rather than importing or rewriting the abandoned draft schema. Coordinate shared migration changes with other owners.
- Default to least privilege, resource ownership, verified staff MFA, secure configuration, audit records, idempotency and transactional outbox events. Treat uploaded content and AI outputs as untrusted. Never execute third-party code in the API or bypass Person 3's isolation. Never expose private code or personal data, store card details, commit secrets or use production data in tests. Publish claims only after appropriate confirmation.
- Use real disposable PostgreSQL for integration checks. Run `uv sync --locked --all-packages`, the repository's complete `bash scripts/check.sh`, applicable migration upgrade/check and rollback tests on disposable data, dependency and secret scans, and clean application startup. Verify the exact final candidate, including tests for success, failures, authorization, concurrency and regressions. Run realistic API/worker integration tests when needed. Distinguish actual live providers from simulations; report all skipped or unavailable checks. Do not claim hosted CI or staging passed without evidence.
- Update API examples, schema/migration notes, security and operational documentation, contract proposals and a phase release checklist with owner, verification procedure and status for every remaining blocker. Preserve earlier release gates. Do not hide defects or weaken tests to get a green result.
- Stop after the current phase, with one consolidated report: base and candidate SHAs, branch, initial audit, reused code, changes, API/event contracts and migrations, exact checks and counts, observed failures, limitations, external dependencies, release blockers, working tree status and local PASS/PARTIAL/FAIL. Ask for acceptance before push; after approval and verified push, the next phase may begin. Update the roadmap status only with verified evidence. Prioritize working business outcomes over unnecessary abstraction; be token-efficient without reducing scope, security or verification.

### Phase 3 — finish acceptance (developer ecosystem)

Review the existing Phase 3 candidate instead of implementing it again. Verify developer profile privacy and visibility, unique normalized usernames and safe public links, evidence-specific developer verification with staff MFA and audit records, project ownership, consent-based expiring invitations, owner/editor/viewer permissions, immediate revocation and authorization for Person 3's upload checks. Link verification must not imply identity or KYC.

Complete the ownership correction: account deletion must not silently destroy shared projects or future customer rights. Ensure explicit safe project disposition, closed/read-only state, collaborator and invitation integrity, revoked deleted-account access, database constraints and concurrency safety. Verify the existing correction if present, including a migration over existing data and deletion/modification race tests. Keep future commercial data compatible; no indefinite personal-data retention or unapproved transfer policy. Document username reuse and retention decisions requiring founders. Do not implement catalogue, publishing, releases or orders yet. Preserve the moderation enforcement corrections and prove no regression. Gate project reporting until enforcement and notifications accurately reflect applied decisions. Acceptance: exact clean candidate passes all checks, with documented privacy, verification and cross-team blockers.

### Phase 4 — catalogue and publishing workflow

**Goal:** an eligible developer can draft, submit, revise and publish an accurately described software project, with public visibility controlled by the authoritative lifecycle.

- Extend the existing canonical Project model; do not replace ownership or duplicate projects. Add title, unique slug, summary, description, category, tags, supported project types, visibility, publication metadata and timestamps. Use validated inputs, bounded pagination, filters and allowlisted sorting; private, closed, suspended and unpublished data must not leak.
- Implement owner/editor draft CRUD, submission and versioned review records. Define and enforce the allowed states and transitions (draft, submitted, under review, changes requested, approved, published, rejected, suspended, archived). Staff review requires explicit authorization and MFA; audit actor, reason, evidence and outcome. Avoid invalid concurrent transitions and stale approvals; edits that change reviewed claims must require appropriate review.
- Integrate Person 2's typed AI analysis and publishing suggestions: evidence, provenance, confidence, clarification and developer confirmation. AI proposals cannot directly overwrite canonical claims or publish. Integrate Person 3's artifact/check/compatibility references with explicit pending, failed, unsupported and verified states. Do not fabricate technical evidence or bypass inspection. Use documented adapters and test doubles only for unavailable external interfaces.
- Define required submission and publication facts, configurable moderation policy and blocking conditions. Coordinate with Person 4 on indexing, notifications, audit events and moderation enforcement; only publish success notices or index published visibility after the actual transaction. Preserve project history and future entitlement compatibility on archive/owner deletion.
- Verify end-to-end draft → submission → changes requested → approval → publication, negative authorization, rejected/unsupported/failed checks, stale AI results, race/retry handling, public/private queries, suspension/archive and search-event consistency. Demonstrate valid API output and no Phase 5+ commerce code. Document contracts, status transitions, public listing requirements, integration limitations and release gates.

### Phase 5 — releases, artifact references, offers and licensing

**Goal:** a published project exposes clearly versioned, reviewed software offers with precisely described rights.

- Add canonical release/version records, immutable version identifiers, release notes, compatibility declarations, artifact references/checksums and publication status. Preserve historical releases and avoid ambiguous re-use of version labels. Coordinate stable project/version/artifact linkage and technical evidence with Person 3.
- Establish release workflow and gates: ownership, approved technical evidence, scan/build statuses, integrity, compatibility evidence and explicit unknown/untested combinations. A bad or pending artifact cannot be represented as approved. Handle withdrawal, suspension, supersession and changed scanner evidence with auditable policies. Do not implement storage, scanning or execution.
- Model source-code distribution separately from hosted access. Implement explicit offer type, price in minor units, currency, availability, license type/version, scope, support/update terms and immutable snapshots for future purchases. First complete the source-code offer path. Model hosted offers without promising deployment, subscription billing or access that is not integrated.
- Validate license selection and seller declarations; flag conflicting or missing rights for review. Do not invent legal conclusions or third-party resale permission; record founder/counsel decisions needed. Define supported license terms with clear versioning and customer-facing terms.
- Coordinate entitlement/download contract with Person 3 and Person 4 events/operations; no public private-artifact download or simulated paid access. Test version integrity, offer and role permissions, currencies, invalid licenses, stale or withdrawn releases, pending scan gates, duplicate requests and migrations preserving Phase 4 data. Document API examples and release/offer state rules. No live payment yet.

### Phase 6 — orders and payments

**Goal:** record a real, auditable purchase safely using an approved marketplace-capable payment provider.

- Confirm launch geography, supported currencies, provider product and marketplace/merchant onboarding, seller payout model, commissions, tax/invoicing treatment and refund rules with founders. Review current official provider docs and approved credentials; no guessed integration or regulated money movement outside provider capabilities. Ask for missing decisions only when necessary; continue independent domain and test work first.
- Add orders/order items and immutable offer, release, price, currency, license and fee snapshots. Enforce eligible published offers and buyer identity; calculate totals server-side, use database money constraints and explicit order state transitions. Define idempotent checkout and safe concurrent purchase behavior.
- Implement the approved provider adapter and documented checkout creation, status retrieval, signed webhook validation, replay protection, deduplication, amount/currency/order matching, pending/success/failure/expiry handling and reconciliation. Do not accept client-declared payment success; handle late and out-of-order events, partial failures, provider outages and retries. Keep card data out of the platform and restrict administrative operations.
- Coordinate transactional payment/outbox state with Person 4; define the confirmed-payment contract for Phase 7. Do not issue downloadable access solely from client redirect or an unverified callback. Record payout/commission obligations accurately without promising unapproved settlement flows.
- Verify real PostgreSQL tests for forged or duplicate webhooks, mismatched amounts/currencies, failures, concurrency, state transitions and recovery. Exercise actual provider sandbox/test mode when credentials are available; live monetary transactions require explicit authorization. Report real sandbox evidence separately from mocks and retain missing-provider gates. Document settings, supplier onboarding, reconciliation and failure handling.

### Phase 7 — entitlements, refunds and secure delivery

**Goal:** eligible customers receive exactly the access they paid for and the system handles subsequent financial changes consistently.

- Create authoritative version-specific entitlements from verified payment and immutable order/license snapshots. Separate source package rights from hosted access/subscription scope. Use transactionally consistent issuance, idempotent event consumption, revocation/expiration rules, access histories and recovery/reconciliation for failed processing.
- Implement resource-level entitlement checks for secure artifact delivery via Person 3. Require buyer identity, correct project/version, valid scope and status on every request; support short-lived delivery authorization, checksum and audit evidence through the agreed contract. Do not host or store artifacts independently. Test expired/revoked access, cross-account access, alternate version attempts and moderator/admin access with explicit policy and audit.
- Integrate approved refund/cancellation/chargeback and payout workflows with the payment provider. Validate order/refund amounts, partial/full refunds, retry/deduplication and provider confirmation; define access/update consequences with founders. Account for irreversible knowledge of previously downloaded source code; do not claim a refund deletes existing copies. Keep order/license/entitlement and payout records consistent; reconcile discrepancy and dispute states.
- Preserve commercial records across seller/account deletion, release withdrawal or project archival consistent with approved retention policy. Separate hosted subscriptions and renewals; do not enable unverified hosted access.
- Verify full seller → review → release/offer → order → verified payment → authorized download and refund/revocation workflow on test services and real PostgreSQL. Test unauthorized access, concurrent payment/refund, duplicate and out-of-order events, failure recovery, audit and privacy. Report real integration gaps, contract status and acceptance criteria.

### Phase 8 — integration, security and production hardening

**Goal:** prove the complete Person 1 business flow and remove launch-critical defects.

- Review all Person 1 APIs, state machines, cross-domain authorization and contracts with Persons 2–4. Perform end-to-end workflows for developers, buyers, moderators and administrators including failures, suspensions, appeals, account lifecycle, releases, checkout, secure downloads, refunds, notifications and reconciliation. Verify real worker and provider test environments where available.
- Revisit outstanding account security, suspension/notification/appeal timing, username reuse, closed-project and retention policy, developer verification, OAuth token handling, privileged access and MFA recovery. Perform threat modeling and meaningful tests for IDOR, injection, authentication/authorization bypass, race conditions, webhook forgery/replay, unsafe uploads, prompt injection integration boundaries, rate limiting and proxy trust, sensitive logging and payment/access inconsistencies.
- Verify production configuration, TLS/proxy boundaries, CORS, secrets management, internal endpoint/service authentication, data isolation, migration safety and rollback, dependency vulnerabilities, event reliability, failed delivery alerts and audit integrity. Coordinate CI on feature pushes with Person 4; run exact-commit hosted checks when configured. Keep local results distinct.
- Measure realistic API latency, DB query/transaction behavior, concurrent purchase limits, failure/retry recovery and resource use against agreed targets; optimize observed bottlenecks. Work with Person 4 on monitoring/backup/restore/runbooks. Verify frontend-facing OpenAPI and error contracts; coordinate frontend and team integration without taking over their scope.
- Resolve critical/high-severity defects before launch; document residual risks with owners and measured evidence. Validate clean production image, disposable migration upgrades, all existing tests and release readiness checklist. Do not claim production ready if any blocker remains.

### Phase 9 — staging, release verification and handover

**Goal:** make the Person 1 backend genuinely deployable and provide a reproducible launch handover.

- Coordinate with Person 4 and founders on approved hosting, environment separation, secrets, domains/TLS, database/object-store/queue dependencies, budgets, backup/restore, CI/CD and release responsibilities. Do not spend money, enable production services, change team infrastructure or deploy publicly without authorization.
- Produce and verify a versioned production image from the exact candidate; conduct readiness, migration, rollback and deployment checks in a disposable or approved staging environment. Smoke-test real worker, email delivery, GitHub OAuth, payment provider sandbox and cross-team integrations. Verify privileged MFA, public/private endpoints, logs, alerts, backup/restore and failure recovery. No invented credentials or verification.
- Run a full staging acceptance walkthrough with a real developer and test buyer, including project review, release, purchase, entitlement, download and refund simulation or authorized sandbox transaction. Verify integration boundaries and hosted CI on the release commit. Record concrete evidence and environmental limitations.
- Provide operational handover: architecture and ownership, API examples, schema and migrations, required environment settings without secrets, deployment/rollback and incident runbooks, monitoring, provider configuration, security/privacy limitations, known blockers, test results, version/commit and release checklist.
- Final verdict must distinguish local implementation, team integration, staging and public production launch. Founders must approve legal/business policies (licenses, refunds, commission, payouts, retention, verification and seller onboarding), external provider credentials and operational ownership. Public production launch or merge to main requires explicit approval; do not auto-release.
- Stop with a consolidated launch readiness report. A portfolio/demo or a passing test suite is not evidence of a commercial production deployment.

### Persistent release gates

The [Phase 2 release checklist](docs/p1/phase-2-release.md) remains authoritative for already known blockers until verified closed. Read later phase release checklists as they appear. In particular retain hosted CI, staging, real email, real GitHub OAuth, Person 4 moderation/notification/alert review, Person 3 token/artifact integration, Person 2 evidence contracts, data retention and founder decisions, frontend flows, payment-provider testing, and verified operational handover. Close each only with observed evidence.
