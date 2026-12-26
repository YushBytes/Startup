# Person 4 plan

Scope: shared infrastructure, event pipeline, search indexing, analytics, moderation operations, notifications,
observability and data governance. Each phase ends with a gate that must pass before the next starts.

| Phase | Builds | Gate |
| --- | --- | --- |
| 1. Foundation | Workspace, Compose, CI, configuration, event contract | Checks pass; migrations reverse; shared environments refuse local secrets |
| 2. Observability | JSON logs, metrics, tracing, correlation IDs, error format | One request can be followed by one ID; secrets never reach logs |
| 3. Events | Transactional outbox, worker, retries, dead letters, replay | No lost event and no duplicate effect when workers crash or race |
| 4. Search | Full-text index, filters, query analytics, relevance evaluation | Index rebuilds from the source and matches incremental indexing |
| 5. Trust | Audit trail, reports, cases, takedowns, appeals, notifications | Every sensitive action is traceable; permissions hold |
| 6. Analytics | Event intake, metrics, quality checks, governed exports | Metrics match hand-computed values and can be recomputed |
| 7. Governance | Retention, erasure, export, legal holds, backups, runbooks | A backup restores and matches; erasure leaves no personal data |
| 8. Readiness | Load, failure and recovery tests, images, deployment | Measured results; recovery without manual repair |

## Boundaries

Person 4 does not own users, projects or orders (Person 1), AI behaviour (Person 2), or scanning and sandboxing
(Person 3). Where this module needs their data it defines a small interface for the owner to implement.
