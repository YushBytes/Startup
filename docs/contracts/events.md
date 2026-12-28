# Event contract

Status: **in use by Persons 1, 2 and 4, awaiting review by Person 3.** The code is
`packages/event-contracts`; a test fails if this table and the code disagree.

## Envelope

| Field | Meaning |
| --- | --- |
| `event_id` | UUID. Consumers use it to ignore duplicates. |
| `event_type` | `subject.past_tense_verb` |
| `schema_version` | Integer, starts at 1 |
| `producer` | Set from the catalogue, not by the caller |
| `occurred_at` | Time of the business change, with timezone |
| `correlation_id` | UUID carried from the originating request through every later event |
| `trace_parent` | Optional W3C trace context |
| `payload` | Validated against the catalogue |

## Rules

1. Payloads hold identifiers and enumerated states only: no names, emails, free text, tokens or code. A consumer
   that needs more reads it from the owning module.
2. Delivery is at least once and order is not guaranteed. Consumers must be idempotent, and should read current
   state instead of trusting the order of events.
3. Adding an optional field keeps the version. Removing, renaming, retyping or adding a required field needs a new
   version, published beside the old one until every consumer has moved.
4. Money is an integer in the currency's minor unit, with an ISO 4217 code.
5. Password-reset and verification links carry tokens, so they never travel as events.

## Catalogue

| Type | Version | Producer | Payload | Meaning |
| --- | --- | --- | --- | --- |
| `user.registered` | 1 | core-api | `UserRef` | Account created |
| `user.status_changed` | 1 | core-api | `UserStatusChanged` | Account status changed |
| `user.deletion_requested` | 1 | core-api | `UserRef` | User asked for data erasure |
| `project.created` | 1 | core-api | `ProjectRef` | Project record created |
| `project.updated` | 1 | core-api | `ProjectRef` | Catalogue fields changed |
| `project.invitation_created` | 1 | core-api | `ProjectInvitation` | Someone was invited |
| `project.membership_changed` | 1 | core-api | `ProjectMembershipChanged` | Collaborator changed |
| `project.status_changed` | 1 | core-api | `ProjectStatusChanged` | Lifecycle transition |
| `analysis.requested` | 1 | core-api | `AnalysisRequested` | The team asked for AI suggestions |
| `release.published` | 1 | core-api | `ReleasePublished` | Version became available |
| `order.paid` | 1 | core-api | `OrderPaid` | Payment confirmed by the provider |
| `order.refunded` | 1 | core-api | `OrderRefunded` | Full or partial refund confirmed |
| `order.disputed` | 1 | core-api | `OrderDisputed` | Dispute or chargeback opened |
| `entitlement.granted` | 1 | core-api | `EntitlementChanged` | Access granted |
| `entitlement.revoked` | 1 | core-api | `EntitlementChanged` | Access removed |
| `analysis.completed` | 1 | ai-intelligence | `AnalysisCompleted` | Project analysis run finished |
| `artifact.uploaded` | 1 | artifact-processing | `ArtifactRef` | Upload stored and checksummed |
| `artifact.scan_completed` | 1 | artifact-processing | `ArtifactChecked` | Security scan finished |
| `artifact.build_completed` | 1 | artifact-processing | `ArtifactChecked` | Sandbox build finished |
| `artifact.downloaded` | 1 | artifact-processing | `ArtifactDownloaded` | Entitled download served |
| `compatibility.checked` | 1 | artifact-processing | `CompatibilityChecked` | Verdict returned |
| `notification.email_requested` | 1 | platform-ops | `NotificationRef` | Email is due |
| `moderation.case_decided` | 1 | platform-ops | `ModerationDecided` | Case decided |
| `moderation.appeal_decided` | 1 | platform-ops | `AppealDecided` | Appeal decided |
| `user.data_erased` | 1 | platform-ops | `ErasureCompleted` | A module finished erasure |
