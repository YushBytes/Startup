# HTTP contract

Status: **proposed by Person 4, awaiting review by Person 1.** The full schemas are on `/docs` of a running API. A test
fails if this table and the code disagree.

- `CorePlatform.authenticate` identifies the caller. "Moderator" includes administrators.
- Errors are `application/problem+json` with a stable `code` and the `correlation_id`.
- Long lists use `page` and `page_size`, or `before` and `limit`.
- Sending an analytics event twice is safe: its `event_id` identifies it.

| Method | Path | Access | Request | Response |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/search` | Anyone | - | `SearchResponse` |
| POST | `/api/v1/reports` | Signed in | `ReportRequest` | `MyReport` |
| GET | `/api/v1/reports/mine` | Signed in | - | list of `MyReport` |
| POST | `/api/v1/moderation/decisions/{decision_id}/appeal` | Signed in | `AppealRequest` | `AppealView` |
| GET | `/api/v1/moderation/cases` | Moderator | - | list of `CaseSummary` |
| GET | `/api/v1/moderation/cases/{case_id}` | Moderator | - | `CaseDetail` |
| POST | `/api/v1/moderation/cases/{case_id}/assign` | Moderator | - | `CaseSummary` |
| POST | `/api/v1/moderation/cases/{case_id}/decision` | Moderator | `DecisionRequest` | `CaseDetail` |
| GET | `/api/v1/moderation/appeals` | Moderator | - | list of `AppealView` |
| POST | `/api/v1/moderation/appeals/{decision_id}/decision` | Moderator | `AppealDecisionRequest` | `AppealView` |
| GET | `/api/v1/admin/audit` | Administrator | - | list of `AuditView` |
| GET | `/api/v1/notifications` | Signed in | - | `Inbox` |
| POST | `/api/v1/notifications/{notification_id}/read` | Signed in | - | - |
| GET | `/api/v1/notifications/preferences` | Signed in | - | `EmailPreferences` |
| PUT | `/api/v1/notifications/preferences` | Signed in | `EmailPreferences` | `EmailPreferences` |
| POST | `/api/v1/analytics/events` | Anyone | `ClientBatch` | `IntakeResult` |
| GET | `/api/v1/analytics/projects/{project_id}` | Signed in | - | `ProjectStats` |
| GET | `/api/v1/admin/metrics` | Administrator | - | list of `MetricPoint` |
| GET | `/api/v1/privacy/consent` | Signed in | - | `ConsentChoice` |
| PUT | `/api/v1/privacy/consent` | Signed in | `ConsentChoice` | `ConsentChoice` |
| GET | `/api/v1/privacy/export` | Signed in | - | JSON object |
| GET | `/api/v1/admin/legal-holds` | Administrator | - | list of `HoldView` |
| POST | `/api/v1/admin/legal-holds` | Administrator | `HoldRequest` | `HoldView` |
| POST | `/api/v1/admin/legal-holds/{hold_id}/release` | Administrator | - | `HoldView` |

`GET /healthz`, `GET /readyz` and `GET /metrics` serve the platform itself. Keep `/metrics` off the internet.
