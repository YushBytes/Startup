import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from common_utils.db import Base, make_engine
from common_utils.web import install
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_ops.analytics import Pseudonymizer
from platform_ops.api import Context, mount
from sqlalchemy import Engine, create_engine, make_url, text

from tests.core import World
from tests.fakes import FakeCore

ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql+psycopg://startup:startup-local-only@127.0.0.1:55432/startup"
)
# Tests own these databases (one per parallel worker) and drop them on every run. They never touch the
# development database.
TEST_DB = "startup_test_" + os.environ.get("PYTEST_XDIST_WORKER", "main")
TEST_URL = make_url(ADMIN_URL).set(database=TEST_DB).render_as_string(hide_password=False)

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = TEST_URL


@pytest.fixture(scope="session")
def alembic_config() -> Config:
    return Config("alembic.ini")


@pytest.fixture(scope="session")
def engine(alembic_config: Config) -> Iterator[Engine]:
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {TEST_DB}"))
    admin.dispose()
    command.upgrade(alembic_config, "head")
    engine = make_engine(TEST_URL, pool_size=20)
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    """An empty database. Tests commit for real, because workers use their own connections."""
    yield engine
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL app.audit_maintenance = 'on'"))
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def core() -> FakeCore:
    return FakeCore()


@pytest.fixture
def client(db: Engine, core: FakeCore) -> Iterator[TestClient]:
    app = FastAPI()
    install(app)
    mount(app, Context(db, core, Pseudonymizer(b"test")))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def world(db: Engine) -> Iterator[World]:
    """The real core API. Use `client` and `core` instead to test Person 4's module alone."""
    made = World(db)
    with made.client:
        yield made
