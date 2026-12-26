"""Orders: nobody pays a wrong price, pays twice unnoticed, or gets an order marked as paid without paying."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from core_api import orders
from core_api.payments import PaymentNotice
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.core import PASSWORD, Person, World


class Shop:
    """One live project with one offer for 19 dollars, and someone who wants it."""

    def __init__(self, world: World, **offer: Any) -> None:
        self.world = world
        self.dev, self.mod = world.person("dev", developer=True), world.person("mod", "moderator")
        self.admin, self.buyer = world.person("admin", "administrator"), world.person("buyer")
        self.project = world.live(self.dev, self.mod, offers=[offer])
        self.page = world.client.get("/api/v1/catalogue/invoice-kit").json()
        self.offer = self.page["offers"][0]["offer_id"]

    def status(self, order: Any) -> str:
        found: str = self.buyer.get(f"/orders/{order['order_id']}")["status"]
        return found

    def problems(self) -> list[str]:
        return [p["outcome"] for p in self.admin.get("/admin/payment-problems")]

    def reconcile(self) -> int:
        return orders.reconcile(self.world.engine, self.world.payments, older_than=timedelta(0))

    def expire(self) -> None:
        with self.world.engine.begin() as conn:
            conn.execute(text("UPDATE orders SET expires_at = now() - interval '1 minute' WHERE status = 'pending'"))


@pytest.fixture
def shop(world: World) -> Shop:
    return Shop(world)


def test_an_order_is_paid_only_when_the_provider_says_so(world: World, shop: Shop) -> None:
    placed = world.order(shop.buyer, shop.offer)
    order = placed["order"]
    assert placed["checkout_url"]
    assert (order["status"], order["total_minor"], order["currency"]) == ("pending", 1900, "USD")
    line = order["items"][0]
    assert (line["version_label"], line["sha256"], line["licence_code"]) == ("1.0.0", "ab" * 32, "MIT")
    assert world.events("order.paid") == []
    world.webhook(world.notice(order, "payment.failed"))
    found = shop.buyer.get(f"/orders/{order['order_id']}")
    assert (found["status"], found["payment_failed_at"] is None) == ("pending", False)
    world.webhook(world.notice(order))
    assert shop.status(order) == "paid"
    assert world.events("order.paid") == ["order.paid"]
    assert shop.dev.get("/me/earnings") == [
        {"currency": "USD", "sales_minor": 1900, "commission_minor": 190, "owed_minor": 1710}
    ]
    assert shop.buyer.get("/me/earnings") == []
    world.work()


def test_webhooks_must_be_signed(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    notice = world.notice(order)
    body = notice.model_dump_json().encode()
    world.webhook(notice, 400, sign="0" * 64)
    world.webhook(notice, 400, body=body.replace(b"1900", b"1901"))
    world.webhook(notice, 400, body=b"{}", sign=world.payments.sign(b"{}"))
    large = b"x" * (256 * 1024 + 1)
    world.webhook(notice, 413, body=large, sign=world.payments.sign(large))
    assert world.client.post("/api/v1/payments/local/webhook", content=body).status_code == 400
    assert world.client.post("/api/v1/payments/other/webhook", content=body).status_code == 404
    assert (shop.status(order), shop.problems()) == ("pending", [])


def test_a_message_counts_once(world: World, shop: Shop, db: Engine) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    notice = world.notice(order)
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda _: world.webhook(notice), range(6)))
    world.webhook(notice.model_copy(update={"event_id": "another-message-about-the-same-payment"}))
    assert (shop.status(order), shop.problems()) == ("paid", [])
    assert world.events("order.paid") == ["order.paid"]
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM seller_ledger")) == 1


def test_money_that_does_not_fit_is_kept_for_a_person(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    wrong = [
        ({"amount_minor": 1}, "amount_mismatch"),
        ({"currency": "INR"}, "amount_mismatch"),
        ({"order_id": uuid4()}, "unknown_order"),
        ({"provider_ref": "local_of_another_order"}, "wrong_checkout"),
    ]
    for change, _ in wrong:
        world.webhook(world.notice(order, **change))
    assert (shop.status(order), shop.problems()) == ("pending", [problem for _, problem in wrong])
    paid = world.notice(order)
    world.webhook(paid)
    world.webhook(world.notice(order))  # a second charge for the same order
    second = world.order(world.person("other"), shop.offer)["order"]
    world.webhook(world.notice(second, payment_ref=paid.payment_ref))  # one charge cannot pay two orders
    assert shop.problems()[4:] == ["paid_twice", "payment_reused"]

    first = shop.admin.get("/admin/payment-problems")[0]["payment_event_id"]
    path = f"/admin/payment-problems/{first}/solve"
    shop.mod.post(path, {"note": "Refunded"}, 403)
    shop.admin.post(path, {"note": "Refunded at the provider, re_1"}, 204)
    shop.admin.post(path, {"note": "Again"}, 409)
    assert len(shop.problems()) == 5


def test_requests_can_be_repeated_but_not_changed(world: World, shop: Shop) -> None:
    def place(key: str) -> tuple[int, str | None]:
        body = {"offer_ids": [shop.offer], "terms_accepted": True}
        reply = world.client.post("/api/v1/orders", json=body, headers=shop.buyer.headers | {"Idempotency-Key": key})
        return reply.status_code, reply.json().get("order", {}).get("order_id")

    with ThreadPoolExecutor(5) as pool:
        same = set(pool.map(place, ["key-number-1"] * 5))
        assert len(same) == 1
        others = Counter(code for code, _ in pool.map(place, [f"key-number-{n}" for n in range(2, 7)]))
    assert others == {409: 5}  # the first order still waits for payment
    order_id = next(iter(same))[1]
    another = world.live(shop.dev, shop.mod, "Other Kit", offers=[{}])
    other_offer = shop.dev.get(f"/projects/{another}/offers")[0]["offer_id"]
    found = world.order(shop.buyer, other_offer, key="key-number-1", expect=409)
    assert found["code"] == "idempotency_conflict"
    world.person("nosy").get(f"/orders/{order_id}", 404)
    world.person("nosy2").post(f"/orders/{order_id}/cancel", expect=404)
    shop.buyer.post("/orders", {"offer_ids": [shop.offer], "terms_accepted": True}, 422)  # no key
    shop.buyer.post("/orders", {"offer_ids": [shop.offer]}, 422, Idempotency_Key="key-number-8")
    priced = {"offer_ids": [shop.offer], "terms_accepted": True, "total_minor": 1}
    shop.buyer.post("/orders", priced, 422, Idempotency_Key="key-number-9")


def test_what_cannot_be_bought(world: World, shop: Shop) -> None:
    def refused(buyer: Person, *offers: str) -> str:
        reply = world.client.post(
            "/api/v1/orders",
            json={"offer_ids": offers or [shop.offer], "terms_accepted": True},
            headers=buyer.headers | {"Idempotency-Key": uuid4().hex},
        )
        assert reply.status_code >= 400, reply.text
        code: str = reply.json()["code"]
        return code

    assert refused(shop.dev) == "own_project"
    assert refused(shop.buyer, str(uuid4())) == "offer_unavailable"
    draft = world.offer(shop.dev, shop.project)["offer_id"]
    assert refused(shop.buyer, draft) == "offer_unavailable"
    rupees = world.live(shop.dev, shop.mod, "Rupee Kit", offers=[{"currency": "INR"}])
    rupee_offer = shop.dev.get(f"/projects/{rupees}/offers")[0]["offer_id"]
    assert refused(shop.buyer, shop.offer, rupee_offer) == "mixed_currencies"

    file = shop.page["file"]["artifact_id"]
    world.file(shop.project, "failed", file)
    assert refused(shop.buyer) == "offer_unavailable"
    world.file(shop.project, "passed", file)
    status = f"/admin/users/{shop.dev.id}/status"
    shop.admin.call("PUT", status, {"status": "suspended", "reason_code": "fraud"}, 204)
    assert refused(shop.buyer) == "offer_unavailable"
    shop.admin.call("PUT", status, {"status": "active", "reason_code": "cleared"}, 204)
    world.buy(shop.buyer, shop.offer)
    assert refused(shop.buyer) == "already_bought"
    dev = world.sign_in(shop.dev.id, shop.dev.email)
    dev.post(f"/projects/{shop.project}/offers/{shop.offer}/retire")
    assert refused(world.person("late")) == "offer_unavailable"


def test_later_changes_do_not_reach_an_order(world: World, shop: Shop, db: Engine) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    price = {"amount_minor": 9900, "currency": "USD"}
    shop.dev.post(f"/projects/{shop.project}/offers/{shop.offer}/reprice", price, 201)
    world.webhook(world.notice(order))
    found = shop.buyer.get(f"/orders/{order['order_id']}")
    assert (found["status"], found["items"]) == ("paid", order["items"])
    for broken in (
        "UPDATE order_items SET amount_minor = 1",
        "DELETE FROM order_items",
        "UPDATE seller_ledger SET net_minor = 0, gross_minor = 0, commission_minor = 0",
        "DELETE FROM seller_ledger",
        "UPDATE orders SET payment_ref = NULL",
        "UPDATE orders SET total_minor = -1",
        "UPDATE orders SET status = 'free'",
    ):
        with pytest.raises(IntegrityError), db.begin() as conn:
            conn.execute(text(broken))


def test_a_price_change_and_an_order_wait_for_each_other(world: World, shop: Shop) -> None:
    """Whoever is first, the buyer gets the price that was valid or a refusal, never a mixture."""
    price = {"amount_minor": 5000, "currency": "USD"}
    body = {"offer_ids": [shop.offer], "terms_accepted": True}
    with ThreadPoolExecutor(2) as pool:
        headers = shop.buyer.headers | {"Idempotency-Key": uuid4().hex}
        ordered = pool.submit(world.client.post, "/api/v1/orders", json=body, headers=headers)
        shop.dev.post(f"/projects/{shop.project}/offers/{shop.offer}/reprice", price, 201)
        reply = ordered.result(30)
    assert reply.status_code in (201, 404)
    if reply.status_code == 201:
        assert reply.json()["order"]["total_minor"] == 1900


def test_free_offers_need_no_payment(world: World) -> None:
    shop = Shop(world, amount_minor=0)
    placed = world.order(shop.buyer, shop.offer)
    assert (placed["order"]["status"], placed["checkout_url"]) == ("paid", None)
    assert shop.dev.get("/me/earnings") == []


def test_when_the_provider_is_down_nothing_is_lost(world: World, shop: Shop) -> None:
    world.payments.is_down = True
    assert world.order(shop.buyer, shop.offer, key="same-key-1", expect=503)["code"] == "provider_unavailable"
    order = shop.buyer.get("/orders")[0]
    shop.expire()
    assert shop.reconcile() == 1
    assert shop.status(order) == "pending"  # not ended, because the provider might have been paid
    world.payments.is_down = False
    assert shop.reconcile() == 0
    assert shop.status(order) == "expired"
    assert world.order(shop.buyer, shop.offer, key="same-key-1")["checkout_url"] is None
    assert world.order(shop.buyer, shop.offer, key="same-key-2")["checkout_url"]


def test_a_lost_message_is_found_by_asking(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    notice = world.notice(order)
    world.payments.paid[notice.order_id] = [notice]
    shop.expire()  # paid in the last minute
    shop.reconcile()
    shop.reconcile()
    assert (shop.status(order), world.events("order.paid")) == ("paid", ["order.paid"])
    world.webhook(notice.model_copy(update={"event_id": "late"}))
    assert (shop.problems(), world.events("order.paid")) == ([], ["order.paid"])


def test_money_that_arrives_after_a_cancellation_counts(world: World, shop: Shop) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    assert shop.buyer.post(f"/orders/{order['order_id']}/cancel")["status"] == "cancelled"
    assert [str(o) for o in world.payments.closed] == [order["order_id"]]
    shop.buyer.post(f"/orders/{order['order_id']}/cancel", expect=409)
    world.webhook(world.notice(order))
    assert shop.status(order) == "paid"


def test_paying_an_old_order_after_buying_with_a_new_one(world: World, shop: Shop) -> None:
    old = world.order(shop.buyer, shop.offer)["order"]
    shop.buyer.post(f"/orders/{old['order_id']}/cancel")
    new = world.order(shop.buyer, shop.offer)["order"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(world.webhook, [world.notice(old), world.notice(new)]))
    assert sorted([shop.status(old), shop.status(new)]) in (["cancelled", "paid"], ["paid", "pending"])
    assert (shop.problems(), world.events("order.paid")) == (["paid_twice"], ["order.paid"])


def test_a_cancellation_and_a_payment_at_the_same_time(world: World, shop: Shop) -> None:
    for n in range(4):
        buyer = world.person(f"buyer-{n}")
        order = world.order(buyer, shop.offer)["order"]
        path = f"/api/v1/orders/{order['order_id']}/cancel"
        with ThreadPoolExecutor(2) as pool:
            cancelled = pool.submit(world.client.post, path, headers=buyer.headers)
            pool.submit(world.webhook, world.notice(order)).result(30)
        assert cancelled.result().status_code in (200, 409)
        assert buyer.get(f"/orders/{order['order_id']}")["status"] == "paid"
    assert world.events("order.paid") == ["order.paid"] * 4


def test_a_failure_while_processing_leaves_nothing_half_done(
    world: World, shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = world.order(shop.buyer, shop.offer)["order"]
    notice = world.notice(order)

    def broken(*_: Any) -> None:
        raise RuntimeError("the database went away")

    with monkeypatch.context() as patch:
        patch.setattr(orders.outbox, "publish", broken)
        with pytest.raises(RuntimeError), Session(world.engine) as session, session.begin():
            orders.process(session, "local", notice)
    assert (shop.status(order), shop.dev.get("/me/earnings")) == ("pending", [])
    world.webhook(notice)  # the provider repeats it
    assert shop.status(order) == "paid"


def test_without_a_provider_only_free_offers_can_be_ordered(db: Engine) -> None:
    world = World(db, payment_provider="none")
    shop = Shop(world)
    assert world.order(shop.buyer, shop.offer, expect=503)["code"] == "payments_unavailable"
    assert shop.buyer.get("/orders") == []
    price = {"amount_minor": 0, "currency": "USD"}
    free = shop.dev.post(f"/projects/{shop.project}/offers/{shop.offer}/reprice", price, 201)["offer_id"]
    assert world.order(shop.buyer, free)["order"]["status"] == "paid"
    assert world.client.post("/api/v1/payments/local/webhook", content=b"{}").status_code == 404


def test_nothing_can_be_sold_before_the_commission_is_decided(db: Engine) -> None:
    shop = Shop(World(db, commission_bps=None))
    assert shop.world.order(shop.buyer, shop.offer, expect=503)["code"] == "payments_unavailable"


def test_records_outlive_both_accounts(world: World, shop: Shop, db: Engine) -> None:
    world.buy(shop.buyer, shop.offer)
    for person in (shop.buyer, shop.dev):
        person.post("/me/delete", {"current_password": PASSWORD}, 202)
    world.work()
    with db.connect() as conn:
        row = conn.execute(text("SELECT status, project_title, net_minor FROM orders, order_items, seller_ledger"))
        assert tuple(row.one()) == ("paid", "Invoice Kit", 1710)


def test_a_suspended_buyer_still_sees_their_orders(world: World, shop: Shop) -> None:
    world.buy(shop.buyer, shop.offer)
    status = {"status": "suspended", "reason_code": "spam"}
    shop.admin.call("PUT", f"/admin/users/{shop.buyer.id}/status", status, 204)
    buyer = world.sign_in(shop.buyer.id, shop.buyer.email)
    assert len(buyer.get("/orders")) == 1
    world.order(buyer, shop.offer, expect=403)


def test_the_worker_reconciles(world: World, shop: Shop) -> None:
    tasks = {task.name: task for task in world.adapter.tasks()}
    order = world.order(shop.buyer, shop.offer)["order"]
    with world.engine.begin() as conn:
        conn.execute(text("UPDATE orders SET created_at = now() - interval '1 hour'"))
    notice: PaymentNotice = world.notice(order)
    world.payments.paid[notice.order_id] = [notice]
    with Session(world.engine) as session:
        tasks["payments"].run(session)
    assert shop.status(order) == "paid"
