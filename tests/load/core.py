"""Measures buying and downloading against a full database, over HTTP. Run: uv run python -m tests.load.core

Synthetic data and the payment test double. Uses its own database, `startup_load`, like `tests.load`.
"""

import random
import statistics
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx2
import uvicorn
from core_api import checks, orders
from core_api.payments import SIGNATURE_HEADER
from core_api.security import hash_password
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.core import ARTIFACTS, Shop, World
from tests.load.__main__ import fresh_database

PROJECTS, BUYERS, ORDERS, REQUESTS, CLIENTS = 10_000, 4_000, 60_000, 800, 8

# Copies of one real project, version, file, offer, order and entitlement.
SEED = """
CREATE TEMP TABLE p AS SELECT n, gen_random_uuid() AS project, gen_random_uuid() AS file, gen_random_uuid() AS release,
    gen_random_uuid() AS offer FROM generate_series(1, :projects) n;
CREATE UNIQUE INDEX ON p (n);
INSERT INTO projects SELECT (jsonb_populate_record(x, jsonb_build_object('project_id', project, 'slug', 'kit-' || n,
    'title', 'Kit ' || n, 'last_published_at', now() - n * interval '1 minute'))).*
    FROM p, projects x;
INSERT INTO artifact_reports SELECT (jsonb_populate_record(x, jsonb_build_object('project_id', project,
    'artifact_id', file))).* FROM p, artifact_reports x;
INSERT INTO releases SELECT (jsonb_populate_record(x, jsonb_build_object('project_id', project, 'artifact_id', file,
    'release_id', release))).* FROM p, releases x;
INSERT INTO offers SELECT (jsonb_populate_record(x, jsonb_build_object('project_id', project, 'offer_id', offer))).*
    FROM p, offers x;
CREATE TEMP TABLE b AS SELECT n, gen_random_uuid() AS buyer FROM generate_series(1, :buyers) n;
CREATE UNIQUE INDEX ON b (n);
INSERT INTO users (user_id, email, password_hash, email_verified_at)
    SELECT buyer, 'load-' || n || '@example.com', 'x', now() FROM b;
INSERT INTO user_tokens (token_hash, user_id, purpose, expires_at)
    SELECT encode(sha256(('load-' || n)::bytea), 'hex'), buyer, 'session', now() + interval '1 day' FROM b;
CREATE TEMP TABLE o AS SELECT gen_random_uuid() AS "order", gen_random_uuid() AS item, b.buyer, p.*
    FROM (SELECT 1 + n % :buyers AS bn, 1 + (n * 7919 + n / :buyers) % :projects AS pn
          FROM generate_series(1, :orders) n) s
    JOIN b ON b.n = bn JOIN (SELECT n AS pn2, project, release, offer FROM p) p ON p.pn2 = pn;
"""


def seed(engine: Engine, order_id: str) -> None:
    values = {"projects": PROJECTS, "buyers": BUYERS, "orders": ORDERS, "id": order_id}
    rest = """
INSERT INTO orders SELECT (jsonb_populate_record(x, jsonb_build_object('order_id', "order", 'buyer_id', buyer,
    'idempotency_key', "order", 'provider_ref', "order", 'payment_ref', "order",
    'created_at', now() - random() * interval '300 days', 'paid_at', now() - random() * interval '300 days'))).*
    FROM o, orders x WHERE x.order_id = :id;
INSERT INTO order_items SELECT (jsonb_populate_record(x, jsonb_build_object('order_id', "order", 'order_item_id', item,
    'project_id', project, 'release_id', release, 'offer_id', offer))).*
    FROM o, order_items x WHERE x.order_id = :id;
INSERT INTO entitlements (entitlement_id, user_id, project_id, offer_id, order_item_id, release_id)
    SELECT gen_random_uuid(), buyer, project, offer, item, release FROM o ON CONFLICT DO NOTHING;
INSERT INTO seller_ledger SELECT (jsonb_populate_record(x, jsonb_build_object('entry_id', gen_random_uuid(),
    'order_item_id', item))).* FROM o, seller_ledger x;
"""
    with engine.begin() as conn:
        for statement in (SEED + rest).split(";\n"):
            if statement.strip():
                named = {name: value for name, value in values.items() if f":{name}" in statement}
                conn.execute(text(statement), named)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("VACUUM ANALYZE"))


def buyer() -> dict[str, str]:
    return {"Authorization": f"Bearer load-{random.randint(1, BUYERS)}"}  # noqa: S311


def measure(name: str, call: Callable[[httpx2.Client], httpx2.Response | None]) -> float:
    def client_loop(_: int) -> list[float]:
        times = []
        with httpx2.Client(base_url="http://127.0.0.1:58902/api/v1", timeout=30) as client:
            for _ in range(REQUESTS // CLIENTS):
                start = time.perf_counter()
                reply = call(client)
                times.append((time.perf_counter() - start) * 1000)
                assert reply is None or reply.status_code < 300, reply.text
        return times

    start = time.perf_counter()
    with ThreadPoolExecutor(CLIENTS) as pool:
        times = [t for batch in pool.map(client_loop, range(CLIENTS)) for t in batch]
    rate = len(times) / (time.perf_counter() - start)
    cuts = statistics.quantiles(times, n=100)
    print(f"{name:<17} {rate:>4.0f}/s, p50 {cuts[49]:>4.0f} ms, p95 {cuts[94]:>4.0f} ms, p99 {cuts[98]:>4.0f} ms")
    return cuts[94]


def main() -> None:
    engine = fresh_database()
    world = World(engine)
    shop = Shop(world)
    order_id = world.buy(shop.buyer, shop.offer)["order_id"]
    start = time.perf_counter()
    seed(engine, order_id)
    print(f"seeded {PROJECTS} projects and {ORDERS} orders in {time.perf_counter() - start:.0f} s")
    with engine.connect() as conn:
        found = conn.execute(text("SELECT offer_id FROM offers"))
        offers = [str(row[0]) for row in found]
        rows = conn.execute(
            text("""SELECT u.email, e.release_id FROM entitlements e JOIN users u USING (user_id)
                    WHERE u.email LIKE 'load-%' LIMIT 20000""")
        )
        owned = [(row[0].split("@")[0], str(row[1])) for row in rows]
    server = uvicorn.Server(uvicorn.Config(world.app, port=58902, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    results: Counter[int] = Counter()

    def purchase(client: httpx2.Client) -> httpx2.Response | None:
        """Order and pay. Buying something twice is refused, which is right."""
        body = {"offer_ids": [random.choice(offers)], "terms_accepted": True}  # noqa: S311
        reply = client.post("/orders", json=body, headers=buyer() | {"Idempotency-Key": uuid4().hex})
        results[reply.status_code] += 1
        if reply.status_code == 409:
            return None
        assert reply.status_code == 201, reply.text
        sent = world.notice(reply.json()["order"]).model_dump_json().encode()
        signed = {SIGNATURE_HEADER: world.payments.sign(sent)}
        return client.post("/payments/local/webhook", content=sent, headers=signed)

    def download(client: httpx2.Client) -> httpx2.Response:
        token, release = random.choice(owned)  # noqa: S311
        headers = ARTIFACTS | {"Authorization": f"Bearer {token}"}
        reply = client.post("/internal/downloads", json={"release_id": release}, headers=headers)
        assert reply.json()["allowed"], reply.text
        return reply

    def deep_page() -> dict[str, int]:
        return {"page": random.randint(1, 100)}  # noqa: S311

    seller, admin = shop.dev.headers, shop.admin.headers
    try:
        slowest = max(
            measure("catalogue", lambda c: c.get("/catalogue", params=deep_page())),
            measure("project page", lambda c: c.get(f"/catalogue/kit-{random.randint(1, PROJECTS)}")),  # noqa: S311
            measure("own orders", lambda c: c.get("/orders", headers=buyer())),
            measure("own access", lambda c: c.get("/me/entitlements", headers=buyer())),
            measure("download", download),
            measure("order and pay", purchase),
            measure("seller earnings", lambda c: c.get("/me/earnings", headers=seller)),
            measure("seller projects", lambda c: c.get("/projects", headers=seller)),
            measure("admin balances", lambda c: c.get("/admin/balances", headers=admin)),
        )
        print(f"orders: {results[201]} new, {results[409]} refused because already bought")
        with Session(engine) as session:
            start = time.perf_counter()
            found_projects = len(list(world.adapter.published_projects(session)))
            print(f"index export      {found_projects} projects in {time.perf_counter() - start:.1f} s")
        start = time.perf_counter()
        orders.reconcile(engine, world.payments)
        print(f"reconcile         200 orders in {time.perf_counter() - start:.1f} s")
        start = time.perf_counter()
        with Session(engine) as session, session.begin():
            checks.run(session)
        print(f"payment checks    in {time.perf_counter() - start:.1f} s")
        start = time.perf_counter()
        hash_password("correct horse battery")
        print(f"password hash     {(time.perf_counter() - start) * 1000:.0f} ms")
        with engine.connect() as conn:
            unpaid = conn.scalar(text("SELECT count(*) FROM orders WHERE status <> 'paid'"))
            wrong = conn.scalar(
                text("SELECT count(*) FROM order_items LEFT JOIN entitlements e USING (order_item_id) WHERE e IS NULL")
            )
    finally:
        server.should_exit = True
        thread.join()
        engine.dispose()
    assert (unpaid, results[201] + results[409]) == (0, REQUESTS), "an order was lost"
    print(f"orders without access: {wrong}")
    # The latency objective in docs/slo.md.
    assert slowest < 1000, f"p95 of {slowest:.0f} ms misses the 1 s objective"


if __name__ == "__main__":
    main()
