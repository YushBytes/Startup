import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.core import Shop, World


def test_there_is_exactly_one_head(alembic_config: Config) -> None:
    assert len(ScriptDirectory.from_config(alembic_config).get_heads()) == 1


def test_migrations_reverse_and_match_the_models(engine: Engine, alembic_config: Config) -> None:
    command.downgrade(alembic_config, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)  # fails if a model changed without a migration


def test_existing_projects_survive_the_move_to_kept_projects(world: World, db: Engine, alembic_config: Config) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    project_id = asha.post("/projects", {"title": "Invoice Kit"}, 201)["project_id"]
    invited = asha.post(f"/projects/{project_id}/invitations", {"username": "ravi", "role": "editor"}, 201)
    ravi.post(f"/invitations/{invited['invitation_id']}/accept", expect=204)
    try:
        command.downgrade(alembic_config, "0009_projects")
    finally:
        command.upgrade(alembic_config, "head")
    db.dispose()  # connections remember the old columns
    found = ravi.get(f"/projects/{project_id}")
    assert (found["title"], found["your_role"], found["closed_at"]) == ("Invoice Kit", "editor", None)
    with pytest.raises(IntegrityError), db.begin() as conn:
        conn.execute(text("DELETE FROM projects"))


def test_existing_projects_become_drafts_with_an_address(world: World, db: Engine, alembic_config: Config) -> None:
    asha, ravi = world.person("asha", developer=True), world.person("ravi", developer=True)
    kept, closed = (p.post("/projects", {"title": "Invoice Kit"}, 201)["project_id"] for p in (asha, ravi))
    try:
        command.downgrade(alembic_config, "0010_keep_projects")
        with db.begin() as conn:
            conn.execute(text("UPDATE projects SET closed_at = now() WHERE project_id = :p"), {"p": closed})
    finally:
        command.upgrade(alembic_config, "head")
    db.dispose()
    with db.connect() as conn:
        rows = conn.execute(text("SELECT project_id, slug, status FROM projects")).all()
    assert {str(r[0]): (r[1], r[2]) for r in rows} == {
        kept: (f"p-{kept}", "draft"),
        closed: (f"deleted-{closed}", "archived"),
    }
    asha.call("PATCH", f"/projects/{kept}", {"slug": "invoice-kit"})


def test_projects_published_before_there_were_versions(world: World, db: Engine, alembic_config: Config) -> None:
    asha, mod = world.person("asha", developer=True), world.person("mod", "moderator")
    project_id = world.live(asha, mod)
    try:
        command.downgrade(alembic_config, "0011_publishing")
    finally:
        command.upgrade(alembic_config, "head")
    db.dispose()
    page = world.client.get("/api/v1/catalogue/invoice-kit").json()
    assert (page["releases"], page["offers"], page["file"]["scan"]["state"]) == ([], [], "passed")
    asha.call("PATCH", f"/projects/{project_id}", {"summary": "New text"})
    world.submit(asha, project_id, None)  # its file is still known


def test_orders_paid_before_there_was_access(world: World, db: Engine, alembic_config: Config) -> None:
    shop = Shop(world, update_months=12)
    order = world.buy(shop.buyer, shop.offer)
    world.order(world.person("undecided"), shop.offer)
    try:
        command.downgrade(alembic_config, "0013_orders")
    finally:
        command.upgrade(alembic_config, "head")
    db.dispose()
    found = shop.buyer.get("/me/entitlements")
    assert [(e["order_id"], len(e["versions"])) for e in found] == [(order["order_id"], 1)]
    assert found[0]["updates_until"]
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM entitlements")) == 1

    world.webhook(world.later(order, "refund.succeeded", 1900))
    with pytest.raises(IntegrityError):  # going back would lose what the refund means
        command.downgrade(alembic_config, "0013_orders")
    assert shop.status(order) == "refunded"
