import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.core import World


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
