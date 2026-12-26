"""Knowing an ID must give nobody anything: every route with an ID is tried by people it does not belong to."""

import re
from typing import Any

import pytest
from core_api.api import router
from fastapi.routing import APIRoute

from tests.core import Shop, World

# Bodies that are fine, so that the refusal is about the person.
BODIES: dict[str, Any] = {
    "PATCH /projects/{project_id}": {"summary": "Mine now"},
    "PUT /projects/{project_id}/collaborators/{user_id}": {"role": "editor"},
    "POST /projects/{project_id}/invitations": {"username": "eve", "role": "editor"},
    "POST /projects/{project_id}/releases": {"version_label": "9.0.0", "has_components": False},
    "PATCH /projects/{project_id}/releases/{release_id}": {"notes": "Mine now"},
    "POST /projects/{project_id}/offers": {
        "kind": "source_code",
        "name": "Mine now",
        "licence_code": "MIT",
        "amount_minor": 0,
        "currency": "USD",
    },
    "PUT /projects/{project_id}/offers/{offer_id}": {
        "kind": "source_code",
        "name": "Mine now",
        "licence_code": "MIT",
        "amount_minor": 0,
        "currency": "USD",
    },
    "POST /projects/{project_id}/offers/{offer_id}/reprice": {"amount_minor": 0, "currency": "USD"},
    "POST /projects/{project_id}/proposals/{proposal_id}/decision": {"accept": True},
    "POST /projects/{project_id}/questions/{question_id}/answer": {"answer": "Mine now"},
    "POST /projects/{project_id}/submissions": {"revision": 1, "rights_confirmed": True, "claims_confirmed": True},
    "POST /orders/{order_id}/refunds": {"reason": "Give it to me"},
}
OPEN = {"/developers/{username}", "/catalogue/{slug}", "/payments/{provider}/webhook"}


@pytest.mark.parametrize("who", ["stranger", "other developer", "customer"])
def test_nobody_reaches_what_belongs_to_someone_else(world: World, who: str) -> None:
    shop = Shop(world)
    order = world.buy(shop.buyer, shop.offer)
    world.person("ravi", developer=True)
    invited = shop.dev.post(f"/projects/{shop.project}/invitations", {"username": "ravi", "role": "viewer"}, 201)
    eve = {
        "stranger": lambda: world.person("eve"),
        "other developer": lambda: world.person("eve", developer=True),
        "customer": lambda: world.person("customer"),
    }[who]()
    if who == "customer":
        world.buy(eve, shop.offer)  # buying it makes nobody a member of the team
    ids = {
        "project_id": shop.project,
        "release_id": shop.page["releases"][0]["release_id"],
        "offer_id": shop.offer,
        "order_id": order["order_id"],
        "invitation_id": invited["invitation_id"],
        "submission_id": shop.dev.get(f"/projects/{shop.project}/submissions")[0]["submission_id"],
    }
    before = shop.dev.get(f"/projects/{shop.project}"), shop.dev.get(f"/projects/{shop.project}/offers")
    tried = 0
    for route in router.routes:
        assert isinstance(route, APIRoute)
        path = route.path.removeprefix("/api/v1")
        if "{" not in path or path in OPEN or path.startswith(("/internal", "/admin")):
            continue
        method = next(iter(route.methods))
        body = BODIES.get(f"{method} {path}")
        if path.startswith("/submissions") and route.body_field:
            body = {"action": "approve", "reason_code": "ok"}
        real = re.sub(r"{(\w+)}", lambda m: str(ids.get(m[1], shop.dev.id)), route.path)
        reply = world.client.request(method, real, json=body, headers=eve.headers)
        # 422 would mean that the body was refused before anyone looked at the person: add one to BODIES.
        assert reply.status_code in (403, 404), (method, path, reply.status_code, reply.text)
        tried += 1
    assert tried > 30
    assert before == (shop.dev.get(f"/projects/{shop.project}"), shop.dev.get(f"/projects/{shop.project}/offers"))
    assert shop.status(order) == "paid"
