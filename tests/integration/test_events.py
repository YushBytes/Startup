import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from common_utils.correlation import correlation, current_correlation_id
from event_contracts import EventEnvelope
from event_contracts.payloads import UserRef
from platform_ops import outbox
from platform_ops.worker import Consumer, PermanentError, QueueCollector, Worker, drain, process_one, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session


def consumer(handle: Callable[[Session, EventEnvelope], None], **options: object) -> Consumer:
    return Consumer("test", frozenset({"user.registered"}), handle, **options)  # type: ignore[arg-type]


def publish(db: Engine, count: int = 1) -> list[UUID]:
    with Session(db) as session, session.begin():
        return [outbox.publish(session, "user.registered", UserRef(user_id=uuid4())).event_id for _ in range(count)]


def relay(db: Engine) -> int:
    with Session(db) as session, session.begin():
        return outbox.relay(session)


def deliveries(db: Engine) -> list[tuple[str, int, str | None]]:
    with db.connect() as conn:
        rows = conn.execute(text("SELECT status, attempts, failure_reason FROM event_deliveries ORDER BY id"))
        return [(r[0], r[1], r[2]) for r in rows]


def make_due(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("UPDATE event_deliveries SET next_attempt_at = now() - interval '1 second'"))


def test_event_rolls_back_with_the_business_change(db: Engine) -> None:
    with pytest.raises(RuntimeError), Session(db) as session, session.begin():
        outbox.publish(session, "user.registered", UserRef(user_id=uuid4()))
        raise RuntimeError
    assert relay(db) == 0


def test_event_reaches_only_its_subscribers_once(db: Engine) -> None:
    seen: list[UUID] = []
    ours = consumer(lambda _, e: seen.append(e.event_id))
    other = Consumer("other", frozenset({"project.created"}), lambda _, e: seen.append(e.event_id))
    register(db, [ours, other])
    ids = publish(db, 3)
    assert drain(db, [ours, other]) == 3
    assert drain(db, [ours, other]) == 0
    assert sorted(seen) == sorted(ids)


def test_correlation_id_follows_the_event_and_its_children(db: Engine) -> None:
    seen: list[UUID | None] = []

    def handle(session: Session, event: EventEnvelope) -> None:
        seen.append(current_correlation_id())
        if len(seen) == 1:
            outbox.publish(session, "user.registered", UserRef(user_id=uuid4()))

    register(db, [consumer(handle)])
    with correlation() as sent:
        publish(db)
    drain(db, [consumer(handle)])
    assert seen == [sent, sent]


def test_failure_rolls_back_and_retries_later(db: Engine) -> None:
    calls = 0

    def handle(session: Session, event: EventEnvelope) -> None:
        nonlocal calls
        calls += 1
        outbox.set_subscriptions(session, "written-by-handler", ["project.created"])
        if calls == 1:
            raise RuntimeError("token=SECRET is broken")

    register(db, [consumer(handle)])
    publish(db)
    drain(db, [consumer(handle)])
    assert deliveries(db) == [("pending", 1, "RuntimeError: token=[redacted] is broken")]
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM event_subscriptions")) == 1
    make_due(db)
    drain(db, [consumer(handle)])
    assert deliveries(db) == [("done", 2, None)]


def test_exhausted_delivery_is_dead_until_requeued(db: Engine) -> None:
    broken = True

    def handle(session: Session, event: EventEnvelope) -> None:
        if broken:
            raise RuntimeError("down")

    ours = consumer(handle, max_attempts=2)
    register(db, [ours])
    publish(db)
    for _ in range(4):
        drain(db, [ours])
        make_due(db)
    assert deliveries(db) == [("dead", 2, "RuntimeError: down")]
    broken = False
    with Session(db) as session, session.begin():
        assert outbox.requeue_dead(session, "test") == 1
    drain(db, [ours])
    assert deliveries(db) == [("done", 1, None)]


def test_permanent_error_skips_retries(db: Engine) -> None:
    def handle(session: Session, event: EventEnvelope) -> None:
        raise PermanentError("project no longer exists")

    register(db, [consumer(handle)])
    publish(db)
    drain(db, [consumer(handle)])
    assert deliveries(db)[0][:2] == ("dead", 1)


def test_racing_workers_handle_each_event_exactly_once(db: Engine) -> None:
    """The handler's own write would show any duplicate: the table has no unique constraint."""
    with db.begin() as conn:
        conn.execute(text("CREATE TABLE effects (event_id uuid)"))
    try:
        ours = consumer(lambda s, e: s.execute(text("INSERT INTO effects VALUES (:id)"), {"id": e.event_id}))  # type: ignore[func-returns-value]
        workers = [Worker(db, [ours], threads=3, poll_seconds=0.01) for _ in range(3)]
        register(db, [ours])
        ids = publish(db, 200)
        threads = [threading.Thread(target=w.run) for w in workers]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 30
        while Counter(d[0] for d in deliveries(db))["done"] < 200 and time.monotonic() < deadline:
            time.sleep(0.05)
        for worker in workers:
            worker.stop()
        for thread in threads:
            thread.join()
        with db.connect() as conn:
            effects = conn.scalars(text("SELECT event_id FROM effects")).all()
        assert sorted(effects) == sorted(ids)
    finally:
        with db.begin() as conn:
            conn.execute(text("DROP TABLE effects"))


def test_worker_that_lost_its_lease_cannot_commit(db: Engine) -> None:
    ran: list[str] = []

    def slow(session: Session, event: EventEnvelope) -> None:
        outbox.set_subscriptions(session, "zombie", ["project.created"])
        make_due(db)  # the lease expires while this handler is still running
        assert process_one(db, consumer(lambda _s, _e: ran.append("second")))

    register(db, [consumer(slow)])
    publish(db)
    relay(db)
    assert process_one(db, consumer(slow))
    assert ran == ["second"]
    assert deliveries(db) == [("done", 2, None)]
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM event_subscriptions WHERE consumer = 'zombie'")) == 0


def test_handler_that_outlives_its_timeout_is_cut_off(db: Engine) -> None:
    ours = consumer(
        lambda s, _: s.execute(text("SELECT pg_sleep(5)")),  # type: ignore[arg-type, return-value]
        timeout=timedelta(milliseconds=200),
    )
    register(db, [ours])
    publish(db)
    relay(db)
    start = time.monotonic()
    process_one(db, ours)
    assert time.monotonic() - start < 3
    assert deliveries(db)[0][0] == "pending"


def test_crash_on_the_last_attempt_ends_in_dead_letters(db: Engine) -> None:
    ours = consumer(lambda _s, _e: None, max_attempts=1)
    register(db, [ours])
    publish(db)
    relay(db)
    with db.begin() as conn:  # what a killed worker leaves behind
        conn.execute(text("UPDATE event_deliveries SET status = 'running', attempts = 1, next_attempt_at = now()"))
    assert not process_one(db, ours)
    assert deliveries(db)[0][0] == "dead"


def test_replay_covers_events_from_before_the_subscription(db: Engine) -> None:
    seen: list[UUID] = []
    ours = consumer(lambda _, e: seen.append(e.event_id))
    ids = publish(db, 2)
    relay(db)
    register(db, [ours])
    now = datetime.now(UTC)
    for expected in (2, 4):  # the second replay repeats finished deliveries
        with Session(db) as session, session.begin():
            assert outbox.replay(session, "test", now - timedelta(hours=1), now + timedelta(hours=1)) == 2
        drain(db, [ours])
        assert len(seen) == expected
    assert set(seen) == set(ids)


def test_queue_metrics_reflect_the_database(db: Engine) -> None:
    ours = consumer(lambda _s, _e: None)
    register(db, [ours])
    publish(db, 2)
    metrics = {m.name: m.samples for m in QueueCollector(db).collect()}
    assert metrics["outbox_undispatched_events"][0].value == 2
    relay(db)
    metrics = {m.name: m.samples for m in QueueCollector(db).collect()}
    depth = {s.labels["status"]: s.value for s in metrics["event_queue_depth"]}
    assert depth == {"pending": 2, "running": 0, "dead": 0}
    assert metrics["database_up"][0].value == 1
