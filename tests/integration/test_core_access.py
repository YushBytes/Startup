"""Access follows the money: nobody downloads what they did not pay for, and refunds, disputes and payouts add up."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from core_api import checks
from platform_ops.analytics import QualityResult
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.core import ARTIFACTS, PASSWORD, Person, Shop, World


@pytest.fixture
def shop(world: World) -> Shop:
    return Shop(world)


def version(shop: Shop) -> str:
    return str(shop.page["releases"][0]["release_id"])


def answer(world: World, person: Person, release_id: str) -> str:
    found = world.download(person, release_id)
    assert found["allowed"] == (found["artifact_id"] is not None) == (found["expires_at"] is not None)
    return str(found["reason"])


def newer(world: World, shop: Shop) -> str:
    """The seller publishes another version."""
    file = world.file(shop.project)
    release = world.release(shop.dev, shop.project, file)
    world.review(shop.mod, world.submit(shop.dev, shop.project, file)["submission_id"])
    shop.dev.post(f"/projects/{shop.project}/publish")
    return release


def owed(shop: Shop) -> int:
    return int(shop.dev.get("/me/earnings")[0]["owed_minor"])


def ask(shop: Shop, order: Any, **body: Any) -> Any:
    return shop.buyer.post(f"/orders/{order['order_id']}/refunds", {"reason": "Does not start"} | body, 201)


def approve(shop: Shop, refund: Any, expect: int = 200, **body: Any) -> Any:
    path = f"/admin/refunds/{refund['refund_id']}/decision"
    return shop.admin.post(path, {"approve": True, "answer": "We are sorry"} | body, expect)


# --- downloads --------------------------------------------------------------------------------------------------------


def test_only_a_confirmed_payment_gives_access(world: World, shop: Shop) -> None:
    release = version(shop)
    assert answer(world, shop.buyer, release) == "not_entitled"
    order = world.order(shop.buyer, shop.offer)["order"]
    assert answer(world, shop.buyer, release) == "not_entitled"
    world.webhook(world.notice(order))
    found = world.download(shop.buyer, release)
    assert (found["allowed"], found["reason"], found["sha256"]) == (True, "entitled", "ab" * 32)
    assert found["artifact_id"] == shop.page["file"]["artifact_id"]
    left = datetime.fromisoformat(found["expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=4) < left <= timedelta(minutes=5)
    assert answer(world, world.person("stranger"), release) == "not_entitled"
    assert world.events("entitlement.granted") == ["entitlement.granted"]
    mine = shop.buyer.get("/me/entitlements")
    assert [v["release_id"] for v in mine[0]["versions"]] == [release]
    assert world.person("other").get("/me/entitlements") == []


def test_both_the_service_and_the_person_must_prove_who_they_are(world: World, shop: Shop) -> None:
    world.buy(shop.buyer, shop.offer)
    body = {"release_id": version(shop)}
    path = "/api/v1/internal/downloads"
    assert world.client.post(path, json=body, headers=ARTIFACTS).status_code == 401
    assert world.client.post(path, json=body, headers=shop.buyer.headers).status_code == 401
    wrong = shop.buyer.headers | {"X-Service-Key": "local-only-ai-service-key"}
    assert world.client.post(path, json=body, headers=wrong).status_code == 401
    shop.buyer.post("/internal/downloads", {"release_id": str(uuid4())}, 404, X_Service_Key=ARTIFACTS["X-Service-Key"])


def test_the_update_period_decides_about_newer_versions(world: World, db: Engine) -> None:
    shop = Shop(world, update_months=0)
    all_updates = world.live(shop.dev, shop.mod, "Other Kit", offers=[{"update_months": None}])
    world.buy(shop.buyer, shop.offer)
    first, second = version(shop), newer(world, shop)
    assert [answer(world, shop.buyer, r) for r in (first, second)] == ["entitled", "not_entitled"]
    late = world.person("late")
    assert world.buy(late, shop.offer)["items"][0]["version_label"] == "1.1.0"
    assert [answer(world, late, r) for r in (first, second)] == ["not_entitled", "entitled"]

    other = shop.dev.get(f"/projects/{all_updates}/offers")[0]["offer_id"]
    world.buy(shop.buyer, other)
    old = shop.dev.get(f"/projects/{all_updates}/releases")[0]["release_id"]
    shop.project = all_updates
    new = newer(world, shop)
    assert [answer(world, shop.buyer, r) for r in (old, new)] == ["entitled", "entitled"]
    versions = shop.buyer.get("/me/entitlements")[0]["versions"]
    assert [v["release_id"] for v in versions] == [new, old]


def test_buyers_are_told_about_new_versions_they_can_get(world: World, db: Engine) -> None:
    shop = Shop(world, update_months=12)
    world.work()
    world.buy(shop.buyer, shop.offer)
    newer(world, shop)
    world.work()
    with db.connect() as conn:
        rows = conn.execute(
            text("SELECT user_id FROM notifications WHERE subject LIKE 'Version%' AND channel = 'in_app'")
        )
        assert [str(r[0]) for r in rows] == [str(shop.buyer.id)]


def test_buyers_keep_access_unless_the_file_or_project_turns_dangerous(world: World, shop: Shop) -> None:
    world.buy(shop.buyer, shop.offer)
    release, file = version(shop), shop.page["file"]["artifact_id"]
    shop.dev.post(f"/projects/{shop.project}/releases/{release}/withdraw")
    shop.dev.post(f"/projects/{shop.project}/archive")
    assert answer(world, shop.buyer, release) == "entitled"
    world.file(shop.project, "failed", file)
    assert [answer(world, p, release) for p in (shop.buyer, shop.dev, shop.mod)] == ["not_scanned"] * 3
    world.file(shop.project, "passed", file)


def test_a_moderation_decision_stops_downloads_until_it_is_lifted(world: World, shop: Shop, db: Engine) -> None:
    world.buy(shop.buyer, shop.offer)
    release = version(shop)
    for table, key, value in (("projects", "project_id", shop.project), ("releases", "release_id", release)):
        for status, expected in (("suspended", "suspended"), ("published", "entitled")):
            with db.begin() as conn:
                conn.execute(text(f"UPDATE {table} SET status = :s WHERE {key} = :i"), {"s": status, "i": value})  # noqa: S608
            assert answer(world, shop.buyer, release) == expected


def test_access_outlives_the_seller(world: World, shop: Shop) -> None:
    world.buy(shop.buyer, shop.offer)
    shop.dev.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    assert answer(world, shop.buyer, version(shop)) == "entitled"
    assert shop.buyer.get("/me/entitlements")[0]["project_title"] == "Invoice Kit"


def test_team_and_staff_have_their_own_rules(world: World, shop: Shop) -> None:
    draft = world.draft(shop.dev, title="Secret Kit")
    file = world.file(draft)
    release = world.release(shop.dev, draft, file)
    assert answer(world, shop.dev, release) == "team"
    assert [answer(world, p, release) for p in (shop.mod, shop.admin)] == ["not_entitled"] * 2  # never sent for review
    world.submit(shop.dev, draft, file)
    assert answer(world, shop.mod, release) == "staff"
    log = shop.admin.get("/admin/audit?action=file.opened")
    assert [(e["actor"], e["target_id"]) for e in log] == [(str(shop.mod.id), release)]


def test_downloads_are_limited(world: World, shop: Shop, db: Engine) -> None:
    world.buy(shop.buyer, shop.offer)
    release = version(shop)
    for _ in range(120):
        world.download(shop.buyer, release)
    body = {"release_id": release}
    shop.buyer.post("/internal/downloads", body, 429, X_Service_Key=ARTIFACTS["X-Service-Key"])


# --- refunds ----------------------------------------------------------------------------------------------------------


def test_a_refund_ends_access_when_the_provider_confirms(world: World, shop: Shop) -> None:
    order, release = world.buy(shop.buyer, shop.offer), version(shop)
    world.download(shop.buyer, release)
    refund = ask(shop, order)
    shop.buyer.post(f"/orders/{order['order_id']}/refunds", {"reason": "Again"}, 409)
    world.person("nosy").post(f"/orders/{order['order_id']}/refunds", {"reason": "Mine"}, 404)
    shown = shop.admin.get("/admin/refunds")[0]
    assert (shown["reason"], shown["amount_minor"], shown["downloads"]) == ("Does not start", 1900, 1)
    shop.mod.get("/admin/refunds", 403)
    assert approve(shop, refund)["status"] == "approved"
    approve(shop, refund, 409)
    assert list(world.payments.refunds.values()) == [1900]
    assert (answer(world, shop.buyer, release), owed(shop)) == ("entitled", 1710)

    done = world.later(order, "refund.succeeded", 1900, refund_id=refund["refund_id"])
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: world.webhook(done), range(4)))
    world.webhook(done.model_copy(update={"event_id": "again"}))
    assert (answer(world, shop.buyer, release), owed(shop), shop.status(order)) == ("not_entitled", 0, "refunded")
    assert world.events("order.refunded", "entitlement.revoked") == ["entitlement.revoked", "order.refunded"]
    assert shop.buyer.get(f"/orders/{order['order_id']}/refunds")[0]["status"] == "completed"
    assert len(shop.admin.get("/admin/audit?action=access.revoked")) == 1
    assert shop.problems() == []
    world.buy(shop.buyer, shop.offer)  # and can buy it again
    assert answer(world, shop.buyer, release) == "entitled"
    world.webhook(world.notice(order))  # a second charge of the refunded order
    assert shop.problems() == ["paid_twice"]


def test_partial_refunds_add_up_and_keep_access(world: World) -> None:
    shop = Shop(world, amount_minor=999)
    order, release = world.buy(shop.buyer, shop.offer), version(shop)
    item = order["items"][0]["order_item_id"]
    path = f"/admin/orders/{order['order_id']}/refunds"
    part = {"items": [{"order_item_id": item, "amount_minor": 333}], "answer": "A discount", "refunded_minor": 0}
    shop.admin.post(path, part | {"items": [{"order_item_id": item, "amount_minor": 1000}]}, 422)
    shop.admin.post(path, part | {"items": [{"order_item_id": str(uuid4()), "amount_minor": 1}]}, 422)
    for n in range(3):
        refund = shop.admin.post(path, part | {"refunded_minor": 333 * n}, 201)
        shop.admin.post(path, part | {"refunded_minor": 333 * n}, 409)
        assert (answer(world, shop.buyer, release), shop.status(order)) == ("entitled", "paid")
        world.webhook(world.later(order, "refund.succeeded", 333, refund_id=refund["refund_id"]))
    shop.admin.post(path, part, 409)
    assert (answer(world, shop.buyer, release), shop.status(order)) == ("not_entitled", "refunded")
    assert shop.dev.get("/me/earnings") == [
        {
            "currency": "USD",
            "sales_minor": 999,
            "refunds_minor": 999,
            "commission_minor": 0,
            "paid_out_minor": 0,
            "owed_minor": 0,
        }
    ]


def test_one_item_of_an_order_can_go_back(world: World, shop: Shop) -> None:
    second = world.live(shop.dev, shop.mod, "Other Kit", offers=[{"amount_minor": 500}])
    other = shop.dev.get(f"/projects/{second}/offers")[0]["offer_id"]
    order = world.buy(shop.buyer, shop.offer, other)
    item = next(i for i in order["items"] if i["offer_id"] == other)
    refund = ask(shop, order, order_item_ids=[item["order_item_id"]])
    approve(shop, refund)
    world.webhook(world.later(order, "refund.succeeded", 500, refund_id=refund["refund_id"]))
    release = shop.dev.get(f"/projects/{second}/releases")[0]["release_id"]
    assert [answer(world, shop.buyer, r) for r in (version(shop), release)] == ["entitled", "not_entitled"]
    assert (shop.status(order), owed(shop)) == ("paid", 1710)
    world.buy(shop.buyer, other)
    # A refund made in the provider's dashboard names no item: it is spread, and takes no access away.
    world.webhook(world.later(order, "refund.succeeded", 100))
    assert (answer(world, shop.buyer, version(shop)), shop.problems()) == ("entitled", [])


def test_refund_messages_that_do_not_fit(world: World, shop: Shop) -> None:
    order = world.buy(shop.buyer, shop.offer)
    refund = ask(shop, order)
    approve(shop, refund)
    world.webhook(world.later(order, "refund.succeeded", 1, refund_id=refund["refund_id"]))
    world.webhook(world.later(order, "refund.succeeded", 1901))
    assert shop.problems() == ["amount_mismatch", "refund_too_large"]
    assert (shop.status(order), owed(shop)) == ("paid", 1710)
    bare = world.later(order, "refund.succeeded", 1900).model_copy(update={"reference": None})
    world.webhook(bare, 400)


def test_messages_in_the_wrong_order(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    paid = world.notice(order)
    refunded = world.notice(order, "refund.succeeded", payment_ref=paid.payment_ref, reference="re_1")
    world.webhook(refunded, 409)  # the provider sends it again
    world.webhook(paid)
    world.webhook(refunded)
    assert (shop.status(order), owed(shop), shop.problems()) == ("refunded", 0, [])
    # Money that never paid an order goes back, too.
    second = world.order(world.person("other"), shop.offer)["order"]
    wrong = world.notice(second, amount_minor=5)
    world.webhook(wrong)
    world.webhook(world.notice(second, "refund.succeeded", payment_ref=wrong.payment_ref, amount_minor=5))
    assert shop.problems() == ["amount_mismatch"]


def test_a_refund_survives_an_outage_and_a_refusal(world: World, shop: Shop) -> None:
    order = world.buy(shop.buyer, shop.offer)
    refund = ask(shop, order)
    world.payments.is_down = True
    assert approve(shop, refund)["status"] == "approved"
    assert world.payments.refunds == {}
    world.payments.is_down = False
    done = world.later(order, "refund.succeeded", 1900, refund_id=refund["refund_id"])
    shop.reconcile()
    assert list(world.payments.refunds.values()) == [1900]
    world.payments.known[done.order_id] = [done]  # its message was lost
    shop.reconcile()
    assert shop.status(order) == "refunded"

    second = world.buy(shop.buyer, shop.offer)
    world.payments.refuses_refunds = True
    approve(shop, ask(shop, second))
    assert len(shop.admin.get("/admin/refunds?status=failed")) == 1
    assert shop.status(second) == "paid"
    world.payments.refuses_refunds = False
    approve(shop, ask(shop, second))
    world.webhook(world.later(second, "refund.failed", 1900, refund_id=list(world.payments.refunds)[-1]))
    assert len(shop.admin.get("/admin/refunds?status=failed")) == 2


def test_who_can_decide_about_a_refund(world: World, shop: Shop) -> None:
    order = world.buy(shop.admin, shop.offer)
    refund = shop.admin.post(f"/orders/{order['order_id']}/refunds", {"reason": "Mine"}, 201)
    approve(shop, refund, 403)
    boss = world.person("boss", "administrator")
    path = f"/admin/refunds/{refund['refund_id']}/decision"
    assert boss.post(path, {"approve": False, "answer": "It works"})["status"] == "rejected"
    assert world.payments.refunds == {}
    assert shop.admin.get(f"/orders/{order['order_id']}/refunds")[0]["answer"] == "It works"
    price = {"amount_minor": 0, "currency": "USD"}
    offer = shop.dev.post(f"/projects/{shop.project}/offers/{shop.offer}/reprice", price, 201)["offer_id"]
    gift = world.buy(shop.buyer, offer)
    shop.buyer.post(f"/orders/{gift['order_id']}/refunds", {"reason": "Nothing"}, 409)


def test_a_refund_and_a_download_at_the_same_time(world: World, shop: Shop) -> None:
    order, release = world.buy(shop.buyer, shop.offer), version(shop)
    done = world.later(order, "refund.succeeded", 1900)
    with ThreadPoolExecutor(6) as pool:
        tries = [pool.submit(answer, world, shop.buyer, release) for _ in range(5)]
        pool.submit(world.webhook, done).result(30)
        assert {t.result(30) for t in tries} <= {"entitled", "not_entitled"}
    assert answer(world, shop.buyer, release) == "not_entitled"


# --- disputes and payouts ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("result", "after", "left"), [("won", "entitled", 1710), ("lost", "not_entitled", 0)])
def test_a_dispute_pauses_downloads(world: World, shop: Shop, result: str, after: str, left: int) -> None:
    order, release = world.buy(shop.buyer, shop.offer), version(shop)
    opened = world.later(order, "dispute.opened", 1900, reference="dp_1")
    world.webhook(opened)
    world.webhook(opened.model_copy(update={"event_id": "again"}))
    assert answer(world, shop.buyer, release) == "disputed"
    assert shop.buyer.get("/me/entitlements")[0]["disputed"]
    assert len(shop.admin.get("/admin/disputes")) == 1
    shop.buyer.post(f"/orders/{order['order_id']}/refunds", {"reason": "Also this way"}, 409)
    world.webhook(world.later(order, f"dispute.{result}", 1900, reference="dp_1"))
    assert (answer(world, shop.buyer, release), owed(shop)) == (after, left)
    assert (shop.admin.get("/admin/disputes"), shop.problems()) == ([], [])
    assert world.events("order.disputed") == ["order.disputed"]
    world.webhook(world.later(order, "dispute.opened", 1900, reference="dp_1"))  # late
    assert answer(world, shop.buyer, release) == after
    world.work()


def test_a_lost_dispute_after_a_refund_is_not_counted_twice(world: World, shop: Shop) -> None:
    order = world.buy(shop.buyer, shop.offer)
    world.webhook(world.later(order, "refund.succeeded", 1900))
    world.webhook(world.later(order, "dispute.lost", 1900))
    assert (owed(shop), shop.problems()) == (0, ["refund_too_large"])


def test_payouts_match_what_is_owed(world: World, shop: Shop, db: Engine) -> None:
    order = world.buy(shop.buyer, shop.offer)
    assert shop.admin.get("/admin/balances") == [{"seller_id": str(shop.dev.id), "currency": "USD", "owed_minor": 1710}]
    body = {
        "seller_id": str(shop.dev.id),
        "currency": "USD",
        "amount_minor": 1710,
        "reference": "trf_1",
        "paid_at": datetime.now(UTC).isoformat(),
    }
    shop.mod.post("/admin/payouts", body, 403)
    assert shop.admin.post("/admin/payouts", body | {"amount_minor": 1700}, 409)["code"] == "balance_changed"

    def pay(n: int) -> int:
        sent = body | {"reference": f"trf_{n}"}
        return world.client.post("/api/v1/admin/payouts", json=sent, headers=shop.admin.headers).status_code

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(pay, range(4))) == [201, 409, 409, 409]
    assert shop.admin.get("/admin/balances") == []
    assert [p["amount_minor"] for p in shop.dev.get("/me/payouts")] == [1710]
    assert shop.buyer.get("/me/payouts") == []
    world.webhook(world.later(order, "refund.succeeded", 1900))
    assert owed(shop) == -1710  # taken off what the seller earns next


def test_a_second_charge_does_not_revive_a_refunded_order(world: World, shop: Shop) -> None:
    order = world.buy(shop.buyer, shop.offer)
    world.webhook(world.later(order, "refund.succeeded", 1900))
    world.webhook(world.notice(order))
    assert (shop.status(order), owed(shop), shop.problems()) == ("refunded", 0, ["paid_twice"])


def test_money_for_a_closed_account_goes_to_a_person(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    shop.buyer.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.webhook(world.notice(order))
    assert shop.problems() == ["account_gone"]


def test_erasure_removes_what_the_buyer_wrote(world: World, shop: Shop, db: Engine) -> None:
    ask(shop, world.buy(shop.buyer, shop.offer))
    shop.buyer.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    with db.connect() as conn:
        assert conn.execute(text("SELECT reason, amount_minor FROM refunds")).one() == ("", 1900)


def test_the_books_balance_after_everything(world: World, shop: Shop, db: Engine) -> None:
    """Whatever happened: access exactly for what is not fully refunded, and sales minus refunds is what is left."""
    buyers = [world.person(f"b-{n}") for n in range(6)]
    orders = [world.buy(b, shop.offer) for b in buyers]
    for order, kind, amount in zip(
        orders, ("refund.succeeded", "refund.succeeded", "dispute.lost", "dispute.opened"), (1900, 700, 1900, 1900),
        strict=False,
    ):  # fmt: skip
        world.webhook(world.later(order, kind, amount))
    assert set(broken(world).values()) == {0}


def broken(world: World) -> dict[str, int]:
    tasks = {task.name: task for task in world.adapter.tasks()}
    with Session(world.engine) as session, session.begin():
        tasks["payment-checks"].run(session)
        found = {r.check: r.violations for r in session.scalars(select(QualityResult))}
    assert set(found) == set(checks.CHECKS)
    return found


def test_wrong_books_are_noticed(world: World, shop: Shop, db: Engine) -> None:
    order = world.buy(shop.buyer, shop.offer)
    world.buy(world.person("other"), shop.offer)
    world.webhook(world.notice(order))
    world.payments.refuses_refunds = True
    approve(shop, ask(shop, order))
    assert broken(world) == dict.fromkeys(checks.CHECKS, 0) | {"payment_needs_attention": 1, "refund_failed": 1}
    ids = {"o": order["order_id"], "i": order["items"][0]["order_item_id"]}
    with db.begin() as conn:
        conn.execute(text("UPDATE orders SET refunded_minor = 5 WHERE order_id = :o"), ids)
        conn.execute(
            text("UPDATE entitlements SET status = 'revoked', revoked_at = now() WHERE order_item_id = :i"), ids
        )
        conn.execute(text("UPDATE orders SET status = 'cancelled' WHERE order_id <> :o"), ids)
    assert set(broken(world).values()) == {1}
