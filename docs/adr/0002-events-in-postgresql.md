# ADR 2: PostgreSQL carries events and jobs; no Redis yet

Status: proposed by Person 4. Needs agreement from Persons 1, 2 and 3.

## Context

The product overview suggests Redis with Celery or Dramatiq as a starting point. It also asks for a transactional
outbox, and says not to add a service without a demonstrated need.

## Decision

The outbox and the queue are PostgreSQL tables. A relay creates one delivery per subscribed consumer, and workers
claim deliveries with `FOR UPDATE SKIP LOCKED` and a lease.

- With a separate broker, a handler can commit its work and then fail to acknowledge the message. Here both happen in
  one transaction, so database effects happen exactly once.
- There is one system to back up, monitor and restore.

## Consequences

- Workers poll, so an event waits up to about half a second.
- A handler holds a transaction for as long as it runs. That suits short work. Person 3's long builds should run with
  their own worker, a longer timeout, and few threads.
- Revisit when measured load reaches a meaningful share of the measured throughput (153 deliveries per second on a laptop, in the [handover](../p4/handover.md)), or when something
  needs a shared cache or rate limiter. `publish` and the handler signature would stay the same.
