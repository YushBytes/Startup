"""Runs consumers. Several workers can share the load: every claim is locked and leased.

A handler runs in the same transaction that marks its delivery done, so its database effects happen exactly once.
Effects outside the database, such as an email, happen at least once.
"""

import logging
import random
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from common_utils.correlation import correlation
from common_utils.logs import describe_exception
from common_utils.tracing import context_from, tracer
from event_contracts import EventContractError, EventEnvelope
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import Engine, Row, text
from sqlalchemy.orm import Session

from platform_ops import outbox
from platform_ops.periodic import Task, run_if_due

log = logging.getLogger(__name__)

HANDLED = Counter("event_deliveries_handled_total", "Delivery attempts", ["consumer", "outcome"])
DURATION = Histogram(
    "event_handler_duration_seconds",
    "Handler duration",
    ["consumer"],
    buckets=(0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 30, 120, 600),
)

Handler = Callable[[Session, EventEnvelope], None]


class PermanentError(Exception):
    """Raise from a handler when retrying cannot help. The delivery goes straight to the dead letters."""


class LeaseLostError(Exception):
    """Another worker took this delivery over because we ran past the timeout."""


@dataclass(frozen=True)
class Consumer:
    name: str
    event_types: frozenset[str]
    handle: Handler
    timeout: timedelta = timedelta(seconds=30)
    max_attempts: int = 10

    def retry_delay(self, attempt: int) -> timedelta:
        """2 s, 4 s, 8 s ... up to an hour, with jitter so that failures do not retry together."""
        return timedelta(seconds=min(2**attempt, 3600) * random.uniform(0.5, 1))  # noqa: S311


_EXPIRE = text("""
    UPDATE event_deliveries SET status = 'dead', finished_at = now(),
        failure_reason = 'Worker stopped or timed out on the last attempt'
    WHERE consumer = :consumer AND status = 'running' AND next_attempt_at <= now()
      AND attempts >= :max_attempts
    RETURNING id
""")

_CLAIM = text("""
    WITH due AS (
        SELECT id FROM event_deliveries
        WHERE consumer = :consumer AND status IN ('pending', 'running') AND next_attempt_at <= now()
          AND attempts < :max_attempts
        ORDER BY next_attempt_at LIMIT 1 FOR UPDATE SKIP LOCKED
    ), claimed AS (
        UPDATE event_deliveries d
        SET status = 'running', attempts = attempts + 1, lease_token = :token,
            next_attempt_at = now() + :timeout
        FROM due WHERE d.id = due.id RETURNING d.id, d.event_id, d.attempts, d.lease_token
    )
    SELECT c.id AS delivery_id, c.attempts, c.lease_token, o.* FROM claimed c JOIN outbox_events o USING (event_id)
""")

_FINISH = text("""
    UPDATE event_deliveries SET status = 'done', finished_at = now(), failure_reason = NULL
    WHERE id = :id AND status = 'running' AND lease_token = :token RETURNING id
""")

_FAIL = text("""
    UPDATE event_deliveries
    SET status = CASE WHEN :dead THEN 'dead' ELSE 'pending' END,
        finished_at = CASE WHEN :dead THEN now() END,
        next_attempt_at = now() + :delay, failure_reason = :reason
    WHERE id = :id AND status = 'running' AND lease_token = :token
""")


def _claim(engine: Engine, consumer: Consumer) -> Row[Any] | None:
    params = {
        "consumer": consumer.name,
        "max_attempts": consumer.max_attempts,
        "token": uuid4(),
        "timeout": consumer.timeout,
    }
    with engine.begin() as conn:
        for _ in conn.execute(_EXPIRE, params):
            HANDLED.labels(consumer.name, "dead").inc()
        return conn.execute(_CLAIM, params).one_or_none()


def process_one(engine: Engine, consumer: Consumer) -> bool:
    """Claim and handle one due delivery. Returns False when nothing is due."""
    row = _claim(engine, consumer)
    if row is None:
        return False
    event = EventEnvelope.model_validate(dict(row._mapping))
    key = {"id": row.delivery_id, "token": row.lease_token}
    fields = {
        "consumer": consumer.name,
        "event_type": event.event_type,
        "event_id": event.event_id,
        "job_id": row.delivery_id,
        "attempt": row.attempts,
    }
    start = time.perf_counter()
    with (
        correlation(event.correlation_id),
        tracer.start_as_current_span(
            f"{consumer.name} {event.event_type}",
            context=context_from(event.trace_parent),
            kind=SpanKind.CONSUMER,
        ) as span,
    ):
        try:
            with Session(engine) as session, session.begin():
                # PostgreSQL ends the transaction itself if the handler outlives its lease.
                milliseconds = int(consumer.timeout.total_seconds() * 1000)
                session.execute(text(f"SET LOCAL transaction_timeout = {milliseconds}"))
                consumer.handle(session, event)
                session.flush()
                if session.execute(_FINISH, key).one_or_none() is None:
                    raise LeaseLostError("delivery was taken over by another worker")
            outcome = "done"
            log.info("event handled", extra=fields)
        except Exception as exc:
            permanent = isinstance(exc, PermanentError | EventContractError)
            dead = permanent or row.attempts >= consumer.max_attempts
            outcome = "dead" if dead else "retry"
            span.set_status(Status(StatusCode.ERROR))
            log.log(
                logging.ERROR if dead else logging.WARNING,
                "event handler failed",
                exc_info=True,
                extra={**fields, "outcome": outcome},
            )
            with engine.begin() as conn:
                conn.execute(
                    _FAIL,
                    {
                        **key,
                        "dead": dead,
                        "delay": consumer.retry_delay(row.attempts),
                        "reason": describe_exception(exc),
                    },
                )
    HANDLED.labels(consumer.name, outcome).inc()
    DURATION.labels(consumer.name).observe(time.perf_counter() - start)
    return True


def register(engine: Engine, consumers: Iterable[Consumer]) -> None:
    with Session(engine) as session, session.begin():
        for consumer in consumers:
            outbox.set_subscriptions(session, consumer.name, consumer.event_types)


def drain(engine: Engine, consumers: Sequence[Consumer]) -> int:
    """Relay and process until nothing is due. For tests and one-off commands."""
    handled = 0
    while True:
        with Session(engine) as session, session.begin():
            busy = outbox.relay(session) > 0
        for consumer in consumers:
            while process_one(engine, consumer):
                handled += 1
                busy = True
        if not busy:
            return handled


class Worker:
    def __init__(
        self,
        engine: Engine,
        consumers: Sequence[Consumer],
        tasks: Sequence[Task] = (),
        *,
        threads: int = 4,
        poll_seconds: float = 0.5,
    ) -> None:
        self.engine, self.consumers, self.tasks = engine, consumers, tasks
        self.threads, self.poll_seconds = threads, poll_seconds
        self.stopping = threading.Event()

    def stop(self) -> None:
        """Finish the deliveries in progress, then return from run()."""
        self.stopping.set()

    def _loop(self, step: Callable[[], bool]) -> None:
        while not self.stopping.is_set():
            try:
                busy = step()
            except Exception:
                # Usually the database is unreachable. Keep trying: leases protect the work in progress.
                log.exception("worker step failed")
                self.stopping.wait(2)
                continue
            if not busy:
                self.stopping.wait(self.poll_seconds)

    def _relay(self) -> bool:
        with Session(self.engine) as session, session.begin():
            return outbox.relay(session) > 0

    def _process(self) -> bool:
        # One delivery per consumer per round, so a busy consumer cannot starve the others.
        return any([process_one(self.engine, c) for c in self.consumers if not self.stopping.is_set()])

    def _schedule(self) -> bool:
        for task in self.tasks:
            try:
                if run_if_due(self.engine, task):
                    log.info("task finished", extra={"task": task.name})
            except Exception:
                # One broken task must not hold up the others. It stays due.
                log.exception("task failed", extra={"task": task.name})
        self.stopping.wait(30)
        return True

    def run(self) -> None:
        register(self.engine, self.consumers)
        steps = [self._relay] + [self._process] * self.threads
        if self.tasks:
            steps.append(self._schedule)
        workers = [threading.Thread(target=self._loop, args=(step,)) for step in steps]
        log.info("worker started", extra={"consumers": [c.name for c in self.consumers]})
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join()
        log.info("worker stopped")


class QueueCollector(Collector):
    """Reads queue and database health when Prometheus scrapes, so the numbers cannot drift."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def describe(self) -> Iterable[GaugeMetricFamily]:
        return []

    def collect(self) -> Iterable[GaugeMetricFamily]:
        up = GaugeMetricFamily("database_up", "1 when the worker can query PostgreSQL")
        depth = GaugeMetricFamily("event_queue_depth", "Deliveries", labels=["consumer", "status"])
        age = GaugeMetricFamily("event_queue_oldest_seconds", "Age of oldest due", labels=["consumer"])
        waiting = GaugeMetricFamily("outbox_undispatched_events", "Events the relay has not picked up")
        size = GaugeMetricFamily("database_size_bytes", "Database size on disk")
        quality = GaugeMetricFamily("data_quality_violations", "Rows breaking a rule", labels=["check"])
        succeeded = GaugeMetricFamily("periodic_task_last_success_seconds", "Unix time", labels=["task"])
        connections = GaugeMetricFamily("database_connections_ratio", "Used share of max_connections")
        try:
            with self.engine.connect() as conn:
                for consumer, status, count, oldest in conn.execute(
                    text("""
                        SELECT s.consumer, st.status, count(d.id),
                               coalesce(extract(epoch FROM now() - min(d.next_attempt_at)), 0)
                        FROM (SELECT DISTINCT consumer FROM event_subscriptions) s
                        CROSS JOIN unnest(ARRAY['pending', 'running', 'dead']) st(status)
                        LEFT JOIN event_deliveries d ON d.consumer = s.consumer AND d.status = st.status
                        GROUP BY 1, 2
                    """)
                ):
                    depth.add_metric([consumer, status], count)
                    if status == "pending":
                        age.add_metric([consumer], max(0.0, float(oldest)))
                for check, violations in conn.execute(text('SELECT "check", violations FROM data_quality_results')):
                    quality.add_metric([check], violations)
                for task, moment in conn.execute(
                    text("SELECT task, extract(epoch FROM succeeded_at) FROM periodic_runs")
                ):
                    succeeded.add_metric([task], float(moment))
                row = conn.execute(
                    text("""
                        SELECT (SELECT count(*) FROM outbox_events WHERE dispatched_at IS NULL),
                               pg_database_size(current_database()),
                               (SELECT count(*) FROM pg_stat_activity)::float
                                   / current_setting('max_connections')::int
                    """)
                ).one()
                waiting.add_metric([], row[0])
                size.add_metric([], row[1])
                connections.add_metric([], row[2])
            up.add_metric([], 1)
        except Exception:
            log.exception("queue metrics unavailable")
            up.add_metric([], 0)
        return [up, depth, age, waiting, size, connections, quality, succeeded]
