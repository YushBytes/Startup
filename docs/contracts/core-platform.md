# What Person 1 provides, and what they get

Status: **in use.** The interface is `CorePlatform` in `packages/platform-ops/src/platform_ops/ports.py`. Person 1 implements it
in `core_api.platform_adapter`. `tests/fakes.py` is a stand-in for testing Person 4's module alone.

## Person 1 implements

| Method | Used for |
| --- | --- |
| `authenticate` | Every route that needs a signed-in user |
| `published_project`, `published_projects` | The search index and its rebuild |
| `owner_of` | Telling the affected person about a decision, and checking who may appeal |
| `email_address` | Sending email. The address is never stored here. |
| `release_audience` | Telling customers about a new release |

Point `CORE_ADAPTER` at a factory, for example `core_api.platform_adapter:create`.

An adapter may also have `consumers()`. The worker runs what it returns beside its own consumers. Person 1 uses it to finish
erasing accounts and to carry out `suspend_user`, `suspend_project`, `revoke_access` and `request_changes` decisions and overturned appeals.

**Announcing decisions:** Person 1's consumer announces decisions about people, projects and versions, and their reversal. It
calls `notifications.notify` in the transaction that makes the change, so nobody is told before it is true. Person 4's
`notifications` consumer announces the rest. Person 1's consumer also reads `moderation_decisions`, `moderation_cases` and
`moderation_appeals`, to check that an event matches a recorded decision.

`owner_of` answers for people, and for projects and versions that have been live, so nobody can test which drafts exist.
Reviews by customers do not exist yet.

## Person 1 calls

```python
from platform_ops import outbox

with Session(engine) as session, session.begin():
    project.status = "published"
    outbox.publish(session, "project.status_changed", ProjectStatusChanged(...))
```

The event commits or rolls back with the change. Publish `project.updated` when any searchable field changes,
including the developer's display name, and `project.status_changed` whenever visibility changes.

Record every sensitive action in the same transaction as the change: account status and role changes, project decisions,
payout changes, access revocation and administrator overrides.

```python
from platform_ops import audit

audit.record(
    session, audit.Action.PAYOUT_CHANGED, actor=admin_id, target_type="user", target_id=developer_id, reason=why
)
```

The [HTTP routes](http.md) run inside the core API: `core_api.app:create_app`. It calls `platform_ops.api.mount(app, Context(engine, core, pseudonym))`, with `pseudonym` from
`platform_ops.app.pseudonymizer(settings)`.

## Embeddings (Person 2)

The `vector` extension is installed. The embeddings table waits for Person 2 to choose a model, because the column
needs its dimension. Agreed so far: one table in this database, keyed by project, release and chunk, filled by a
consumer of the same events, and rebuildable.
