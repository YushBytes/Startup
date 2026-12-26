"""HTTP routes for this module. Person 1's API mounts them with `mount(app, context)`."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated

from common_utils.web import ProblemError
from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from platform_ops import search
from platform_ops.ports import CorePlatform, Principal


@dataclass(frozen=True)
class Context:
    engine: Engine
    core: CorePlatform
    search_ranking: str = search.DEFAULT_RANKING

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        # Opened inside handlers, not as a FastAPI dependency: those commit after the response is already sent.
        with Session(self.engine) as session, session.begin():
            yield session


def _context(request: Request) -> Context:
    context: Context = request.app.state.platform_ops
    return context


Ctx = Annotated[Context, Depends(_context)]


def _user(request: Request, ctx: Ctx) -> Principal:
    return ctx.core.authenticate(request)


User = Annotated[Principal, Depends(_user)]


def _moderator(user: User) -> Principal:
    if not user.is_moderator:
        raise ProblemError(403, "forbidden", "This needs the moderator role.")
    return user


Moderator = Annotated[Principal, Depends(_moderator)]


def _administrator(user: User) -> Principal:
    if not user.is_administrator:
        raise ProblemError(403, "forbidden", "This needs the administrator role.")
    return user


Administrator = Annotated[Principal, Depends(_administrator)]

router = APIRouter(prefix="/api/v1")


@router.get("/search", tags=["search"])
def search_projects(ctx: Ctx, params: Annotated[search.SearchRequest, Query()]) -> search.SearchResponse:
    with ctx.transaction() as session:
        return search.search(session, params, ctx.search_ranking)


def mount(app: FastAPI, context: Context) -> None:
    app.state.platform_ops = context
    app.include_router(router)

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        try:
            with context.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "database unavailable"}, 503)
        return JSONResponse({"status": "ready"})
