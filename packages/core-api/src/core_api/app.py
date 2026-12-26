"""The platform's API process: these routes and Person 4's, in one application."""

import httpx2
from common_utils.db import make_engine
from common_utils.web import install
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from platform_ops.api import Context, mount
from platform_ops.app import pseudonymizer, start_observability
from sqlalchemy import Engine

from core_api import mail, payments
from core_api.api import Core, router
from core_api.platform_adapter import CoreAdapter
from core_api.settings import CoreSettings, get_settings


def build(settings: CoreSettings, engine: Engine, core: Core) -> FastAPI:
    app = FastAPI(title="Startup", version="1")
    install(app)
    # Sessions are bearer tokens, never cookies. Without credentials here, no website can act with someone's sign-in.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Correlation-ID"],
        expose_headers=["Retry-After", "X-Correlation-ID"],
    )
    adapter = CoreAdapter(engine, settings.erasure_modules)
    mount(app, Context(engine, adapter, pseudonymizer(settings), settings.search_ranking))
    app.state.core = core
    app.include_router(router)
    return app


def create_app() -> FastAPI:
    settings = get_settings()
    start_observability(settings, "core-api")
    core = Core(settings, mail.make_sender(settings), httpx2.Client(timeout=10), payments.load(settings))
    return build(settings, make_engine(settings.database_url.get_secret_value()), core)
