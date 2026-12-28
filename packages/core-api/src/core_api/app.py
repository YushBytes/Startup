"""The platform's API process: these routes and Person 4's, in one application."""

from typing import Any

import httpx2
from common_utils.db import make_engine
from common_utils.web import install
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from platform_ops.api import Context, mount
from platform_ops.api import router as platform_router
from platform_ops.app import pseudonymizer, start_observability
from sqlalchemy import Engine

from core_api import mail, payments
from core_api.api import Core, router
from core_api.platform_adapter import CoreAdapter
from core_api.settings import CoreSettings, get_settings

PROBLEM = {
    "type": "object",
    "description": "Every error looks like this. Decide by `code`, which stays the same; `detail` is for people.",
    "required": ["type", "title", "status", "code", "detail"],
    "properties": {
        "type": {"type": "string"},
        "title": {"type": "string"},
        "status": {"type": "integer"},
        "code": {"type": "string", "example": "not_found"},
        "detail": {"type": "string"},
        "correlation_id": {"type": ["string", "null"], "description": "Quote it when you report a problem"},
        "errors": {"type": "array", "items": {"type": "object"}, "description": "Which fields are wrong, for 422"},
    },
}


def _uses(dependant: Dependant, name: str) -> bool:
    return any(getattr(d.call, "__name__", "") == name or _uses(d, name) for d in dependant.dependencies)


def _describe(app: FastAPI) -> None:
    """Add to the OpenAPI document what FastAPI cannot know: the shape of our errors, and who has to sign in."""
    plain = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = plain()
        parts = schema["components"]
        parts["schemas"]["Problem"] = PROBLEM
        for unused in ("HTTPValidationError", "ValidationError"):
            parts["schemas"].pop(unused, None)
        parts["securitySchemes"] = {"session": {"type": "http", "scheme": "bearer"}}
        content = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}
        for route in [*router.routes, *platform_router.routes]:
            if not isinstance(route, APIRoute) or route.path not in schema["paths"]:
                continue
            for method in route.methods or ():
                operation = schema["paths"][route.path][method.lower()]
                operation["responses"].pop("422", None)
                operation["responses"]["4XX"] = {"description": "Refused", "content": content}
                if _uses(route.dependant, "_user"):
                    operation["security"] = [{"session": []}]
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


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
    _describe(app)
    return app


def create_app() -> FastAPI:
    settings = get_settings()
    start_observability(settings, "core-api")
    core = Core(settings, mail.make_sender(settings), httpx2.Client(timeout=10), payments.load(settings))
    # Nobody waits longer than this for an answer, and one stuck query must not hold on to a connection.
    return build(settings, make_engine(settings.database_url.get_secret_value(), statement_seconds=20), core)
