"""Lists must not run more queries when they have more rows."""

from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from tests.core import Shop, World


def count(world: World, call: Callable[[], Any]) -> int:
    seen: list[str] = []

    def note(_c: Any, _cursor: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    event.listen(world.engine, "before_cursor_execute", note)
    try:
        call()
    finally:
        event.remove(world.engine, "before_cursor_execute", note)
    return len(seen)


def test_lists_need_the_same_queries_for_one_row_and_for_many(world: World) -> None:
    shop = Shop(world)

    def fill(number: int) -> None:
        project = world.live(shop.dev, shop.mod, f"Kit {number}", offers=[{}])
        offer = shop.dev.get(f"/projects/{project}/offers")[0]["offer_id"]
        order = world.buy(shop.buyer, offer)
        shop.buyer.post(f"/orders/{order['order_id']}/refunds", {"reason": "Does not start"}, 201)
        file = world.file(project)
        world.submit(shop.dev, project, file)

    def rebuild() -> int:
        with Session(world.engine) as session:
            return len(list(world.adapter.published_projects(session)))

    lists: dict[str, Callable[[], Any]] = {
        "catalogue": lambda: world.client.get("/api/v1/catalogue").json(),
        "projects": lambda: shop.dev.get("/projects"),
        "orders": lambda: shop.buyer.get("/orders"),
        "entitlements": lambda: shop.buyer.get("/me/entitlements"),
        "refunds": lambda: shop.admin.get("/admin/refunds"),
        "submissions": lambda: shop.mod.get("/submissions"),
        "search index": rebuild,
    }
    fill(1)
    few = {name: count(world, call) for name, call in lists.items()}
    for number in range(2, 5):
        fill(number)
    assert len(shop.buyer.get("/orders")) == len(shop.mod.get("/submissions")) == 4
    many = {name: count(world, call) for name, call in lists.items()}
    assert many == few
