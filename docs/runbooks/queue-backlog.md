# Queue backlog and dead deliveries

**What users see:** late notifications, stale search results or metrics. Purchases and sign-in do not depend on the queue.

## Growing backlog

1. Check that workers run and are not restarting. Look for `event handler failed` in their logs.
2. If one consumer is failing, fix its cause. Others keep working.
3. If all are healthy but slow, start another worker. Workers share the load safely.
4. `outbox_undispatched_events` rising while workers run means the relay cannot write. Check the database.

## Dead deliveries

A delivery is dead after 10 attempts, about 13 minutes (14 attempts and two hours for email), or at once if retrying cannot help.

1. `uv run platform-ops dead` shows each one with its reason. Find its log lines by `event_id`.
2. Fix the cause first.
3. `uv run platform-ops requeue --consumer NAME --operator YOU --reason "what you fixed"`

## Rebuilding derived data

- Search: `uv run platform-ops search-rebuild`
- Analytics from events, for the last 90 days: `uv run platform-ops replay --consumer analytics --since 2026-01-01T00:00:00Z
  --operator YOU --reason WHY`, then `uv run platform-ops metrics-compute --since 2026-01-01`

Replaying `notifications` does not send anything twice: each event creates a message only once per person.

## Overdue task

Look for `task failed` in the worker log. The task runs again within 30 seconds of being fixed.
