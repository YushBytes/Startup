"""The platform's API process. It serves Person 4's routes; Person 1's routes are added here."""

from common_utils.db import make_engine
from common_utils.web import install
from fastapi import FastAPI
from platform_ops.api import Context, mount
from platform_ops.app import pseudonymizer, start_observability
from platform_ops.ports import CorePlatform, load_core
from sqlalchemy import Engine

from core_api.settings import CoreSettings, get_settings


def build(settings: CoreSettings, engine: Engine, core: CorePlatform) -> FastAPI:
    app = FastAPI(title="Startup", version="1")
    install(app)
    mount(app, Context(engine, core, pseudonymizer(settings), settings.search_ranking))
    return app


def create_app() -> FastAPI:
    settings = get_settings()
    start_observability(settings, "core-api")
    engine = make_engine(settings.database_url.get_secret_value())
    return build(settings, engine, load_core(settings.core_adapter))
