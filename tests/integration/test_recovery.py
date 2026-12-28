"""What happens when things die at the worst moment."""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from event_contracts import EventEnvelope
from event_contracts.payloads import UserRef
from platform_ops import outbox
from platform_ops.worker import Consumer, Worker, register
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

# Writes its effect, reports that it did, then hangs before the transaction can commit.
DOOMED_WORKER = """
import os, time
from datetime import timedelta
from common_utils.db import make_engine
from platform_ops.worker import Consumer, Worker
from sqlalchemy import text

def handle(session, event):
    session.execute(text("INSERT INTO effects VALUES (:id)"), {"id": event.event_id})
    print("working", flush=True)
    time.sleep(60)

consumer = Consumer("crash", frozenset({"user.registered"}), handle, timeout=timedelta(seconds=3))
Worker(make_engine(os.environ["DATABASE_URL"]), [consumer], threads=1, poll_seconds=0.05).run()
"""


def record_effect(session: Session, event: EventEnvelope) -> None:
    session.execute(text("INSERT INTO effects VALUES (:id)"), {"id": event.event_id})


CONSUMER = Consumer("crash", frozenset({"user.registered"}), record_effect, timeout=timedelta(seconds=3))


@pytest.fixture
def effects(db: Engine) -> Iterator[Engine]:
    """A table with no unique constraint, so a duplicate effect would show."""
    with db.begin() as conn:
        conn.execute(text("CREATE TABLE effects (event_id uuid)"))
    register(db, [CONSUMER])
    yield db
    with db.begin() as conn:
        conn.execute(text("DROP TABLE effects"))


def publish(db: Engine, count: int) -> list[UUID]:
    with Session(db) as session, session.begin():
        return [outbox.publish(session, "user.registered", UserRef(user_id=uuid4())).event_id for _ in range(count)]


def recorded(db: Engine) -> list[UUID]:
    with db.connect() as conn:
        return list(conn.scalars(text("SELECT event_id FROM effects")))


def run_until_done(db: Engine, count: int, during: threading.Event | None = None) -> None:
    worker = Worker(db, [CONSUMER], threads=4, poll_seconds=0.05)
    thread = threading.Thread(target=worker.run)
    thread.start()
    deadline = time.monotonic() + 40
    try:
        while time.monotonic() < deadline:
            try:
                done = len(recorded(db))
            except Exception:
                done = 0  # our own connection was cut too
            if during and done > 20:
                during.set()
            if done >= count:
                return
            time.sleep(0.05)
        pytest.fail("the worker did not recover in time")
    finally:
        worker.stop()
        thread.join()


def test_killed_worker_leaves_no_trace_and_another_finishes_its_work(effects: Engine) -> None:
    ids = publish(effects, 1)
    process = subprocess.Popen([sys.executable, "-c", DOOMED_WORKER], stdout=subprocess.PIPE, env=os.environ.copy())
    assert process.stdout is not None
    with process.stdout:
        assert process.stdout.readline().strip() == b"working"
        process.kill()
        process.wait()
    run_until_done(effects, 1)
    assert recorded(effects) == ids


def test_cut_database_connections_lose_and_repeat_nothing(effects: Engine) -> None:
    ids = publish(effects, 400)
    halfway = threading.Event()

    def cut() -> None:
        halfway.wait(30)
        for _ in range(3):
            with effects.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                    )
                )
            time.sleep(0.3)

    saboteur = threading.Thread(target=cut)
    saboteur.start()
    run_until_done(effects, 400, halfway)
    saboteur.join()
    assert halfway.is_set()
    assert sorted(recorded(effects)) == sorted(ids)
