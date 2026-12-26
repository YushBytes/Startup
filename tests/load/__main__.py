"""Measures event throughput, search and API latency on synthetic data. Run: uv run python -m tests.load

Uses its own database, `startup_load`, and leaves it behind so the restore drill has real volume to work on.
"""

import os
import random
import statistics
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx2
import uvicorn
from alembic import command
from alembic.config import Config
from common_utils.db import make_engine
from common_utils.web import install
from event_contracts.payloads import OrderItem, OrderPaid
from fastapi import FastAPI
from platform_ops import analytics, governance, notifications, outbox, search
from platform_ops.api import Context, mount
from platform_ops.worker import Worker, register
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.orm import Session

from tests.fakes import FakeCore, project

ADMIN = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql+psycopg://startup:startup-local-only@127.0.0.1:55432/startup"
)
URL = make_url(ADMIN).set(database="startup_load").render_as_string(hide_password=False)
EVENTS, PROJECTS, REQUESTS, CLIENTS = 3_000, 10_000, 1_500, 8
WORDS = [
    "python",
    "react",
    "invoice",
    "billing",
    "chat",
    "agent",
    "support",
    "login",
    "session",
    "backup",
    "search",
    "image",
    "video",
    "audio",
    "map",
    "weather",
    "calendar",
    "editor",
    "parser",
    "compiler",
    "queue",
    "cache",
    "graph",
    "vector",
    "model",
    "training",
    "dataset",
    "chart",
    "report",
    "export",
    "import",
    "mobile",
    "browser",
    "extension",
    "theme",
    "template",
    "form",
    "table",
    "grid",
    "payment",
    "order",
    "stock",
    "crm",
    "email",
    "sms",
    "push",
    "alert",
    "log",
    "trace",
]


def fresh_database() -> Engine:
    admin = create_engine(ADMIN, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS startup_load WITH (FORCE)"))
        conn.execute(text("CREATE DATABASE startup_load"))
    admin.dispose()
    os.environ["DATABASE_URL"] = URL
    command.upgrade(Config("alembic.ini"), "head")
    return make_engine(URL, pool_size=20)


def events(engine: Engine, core: FakeCore) -> None:
    pseudonym = analytics.Pseudonymizer(b"load")
    consumers = [analytics.consumer(pseudonym), notifications.notifier(core), governance.consumer(pseudonym)]
    register(engine, consumers)
    with Session(engine) as session, session.begin():
        for _ in range(EVENTS):
            item = OrderItem(project_id=uuid4(), offer_kind="hosted", amount_minor=random.randint(100, 9999))  # noqa: S311
            order = OrderPaid(order_id=uuid4(), buyer_id=uuid4(), currency="INR", items=(item,))
            outbox.publish(session, "order.paid", order)
    worker = Worker(engine, consumers, threads=8, poll_seconds=0.05)
    runner = threading.Thread(target=worker.run)
    start = time.perf_counter()
    runner.start()
    done = 0
    while done < EVENTS * 2 and time.perf_counter() - start < 120:
        time.sleep(0.1)
        with engine.connect() as conn:
            done = conn.scalar(text("SELECT count(*) FROM event_deliveries WHERE status = 'done'")) or 0
    seconds = time.perf_counter() - start
    worker.stop()
    runner.join()
    assert done == EVENTS * 2, f"only {done} deliveries finished"
    print(f"events    {done} deliveries in {seconds:.1f} s = {done / seconds:.0f}/s, one worker with 8 threads")


def fill_index(engine: Engine, core: FakeCore) -> None:
    pick = random.Random(7)  # noqa: S311
    for _ in range(PROJECTS):
        core.add(
            project(
                " ".join(pick.sample(WORDS, 3)).title(),
                summary=" ".join(pick.sample(WORDS, 10)),
                description=" ".join(pick.choices(WORDS, k=200)),
                category=pick.choice(["ai", "finance", "media"]),
                tags=tuple(pick.sample(WORDS, 3)),
                updated_at=datetime.now(UTC),
            )
        )
    start = time.perf_counter()
    with Session(engine) as session, session.begin():
        search.rebuild(session, core)
    print(f"rebuild   {PROJECTS} projects in {time.perf_counter() - start:.1f} s")


def measure(name: str, request: Callable[[httpx2.Client], httpx2.Response]) -> float:
    def client_loop(_: int) -> list[float]:
        times = []
        with httpx2.Client(base_url="http://127.0.0.1:58901/api/v1") as client:
            for _ in range(REQUESTS // CLIENTS):
                start = time.perf_counter()
                response = request(client)
                times.append((time.perf_counter() - start) * 1000)
                assert response.status_code < 300, response.text
        return times

    start = time.perf_counter()
    with ThreadPoolExecutor(CLIENTS) as pool:
        times = [t for batch in pool.map(client_loop, range(CLIENTS)) for t in batch]
    rate = len(times) / (time.perf_counter() - start)
    cuts = statistics.quantiles(times, n=100)
    print(f"{name:<9} {rate:.0f} requests/s, p50 {cuts[49]:.0f} ms, p95 {cuts[94]:.0f} ms, p99 {cuts[98]:.0f} ms")
    return cuts[94]


def main() -> None:
    engine, core = fresh_database(), FakeCore()
    events(engine, core)
    fill_index(engine, core)
    ids: list[UUID] = list(core.projects)

    app = FastAPI()
    install(app)
    mount(app, Context(engine, core, analytics.Pseudonymizer(b"load")))
    server = uvicorn.Server(uvicorn.Config(app, port=58901, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    try:

        def find(client: httpx2.Client) -> httpx2.Response:
            return client.get("/search", params={"q": " ".join(random.sample(WORDS, 2))})

        def view(client: httpx2.Client) -> httpx2.Response:
            now = datetime.now(UTC).isoformat()
            sent = {"event_id": str(uuid4()), "name": "project_view", "occurred_at": now}
            return client.post("/analytics/events", json={"events": [sent | {"project_id": str(random.choice(ids))}]})  # noqa: S311

        slowest = max(measure("search", find), measure("intake", view))
    finally:
        server.should_exit = True
        thread.join()
        engine.dispose()
    # The latency objective in docs/slo.md.
    assert slowest < 1000, f"p95 of {slowest:.0f} ms misses the 1 s objective"


if __name__ == "__main__":
    main()
