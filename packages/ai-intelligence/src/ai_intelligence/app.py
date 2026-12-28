"""The AI service: routes for the platform's own services, and the worker that analyses and indexes projects.

It is never reachable from the internet. Callers send the service key they share with it.
"""

import hmac
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated
from uuid import UUID

import httpx2
from common_utils.db import make_engine
from common_utils.logs import setup_logging
from common_utils.tracing import setup_tracing
from common_utils.web import ProblemError, install, problem
from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from platform_ops.periodic import Task
from platform_ops.ports import CorePlatform, load_core
from platform_ops.settings import PlatformSettings
from platform_ops.worker import Consumer, Worker
from pydantic import Field
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from ai_intelligence import analysis, compatibility, profile, rag, ranking
from ai_intelligence.core_client import CoreClient, ExtractSource, GoneError, NotAllowedError, UnavailableError
from ai_intelligence.gateway import build_gateway
from ai_intelligence.ports import AiUnavailableError, Gateway, InvalidOutputError
from ai_intelligence.schemas import Answer, Compatibility, Strict, SystemProfile, TestedOn
from ai_intelligence.settings import AiSettings, get_settings

CALLS_KEPT_DAYS = 90


@dataclass(frozen=True)
class Ai:
    settings: AiSettings
    engine: Engine
    gateway: Gateway
    core: CoreClient
    extracts: ExtractSource


def _ai(request: Request) -> Ai:
    ai: Ai = request.app.state.ai
    return ai


Service = Annotated[Ai, Depends(_ai)]


def _service(ai: Service, x_service_key: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(x_service_key.encode(), ai.settings.ai_service_key.get_secret_value().encode()):
        raise ProblemError(401, "invalid_service_key", "The service key is not valid.")


def _session(ai: Service) -> Iterator[Session]:
    with Session(ai.engine) as session, session.begin():
        yield session


Db = Annotated[Session, Depends(_session)]
router = APIRouter(prefix="/api/v1/internal/ai", dependencies=[Depends(_service)])


class CompatibilityRequest(Strict):
    """`system` is what the customer agreed to share. It is used for this answer and not stored."""

    project_id: UUID
    artifact_id: UUID
    system: SystemProfile
    tests: list[TestedOn] = Field(default=[], max_length=100, description="Test runs by Person 3")


class CompatibilityAnswer(Strict):
    result: Compatibility
    explanation: str


@router.post("/compatibility")
def check_compatibility(ai: Service, body: CompatibilityRequest) -> CompatibilityAnswer:
    """The verdict comes from rules and tests. The model only words the explanation."""
    try:
        files = ai.core.context(body.project_id).files
    except NotAllowedError:
        raise ProblemError(403, "ai_not_allowed", "The developer has not turned on AI help for this project.") from None
    except GoneError:
        raise ProblemError(404, "not_found", "The project was not found.") from None
    file = next((f for f in files if f.artifact_id == body.artifact_id and f.scan.state == "passed"), None)
    extract = ai.extracts.get(file.artifact_id) if file else None
    if file is None or extract is None or extract.sha256 != file.sha256:
        raise ProblemError(404, "not_found", "Nothing is known about this file, or it has not passed its scan.")
    needed = compatibility.requirements(profile.observed(extract), extract)
    result = compatibility.evaluate(needed, body.system, body.tests)
    return CompatibilityAnswer(result=result, explanation=compatibility.explain(ai.gateway, result))


class Question(Strict):
    question: str = Field(min_length=3, max_length=500)
    project_id: UUID
    release_id: UUID | None = None
    os: str | None = Field(default=None, max_length=50)
    runtime: str | None = Field(default=None, max_length=50)


@router.post("/answers")
def answer_question(ai: Service, session: Db, body: Question) -> Answer:
    """Answers from the project's published text only, with the passages used. Otherwise `supported` is false."""
    return rag.answer(
        session,
        ai.gateway,
        body.question,
        project_ids=[body.project_id],
        release_id=body.release_id,
        os=body.os,
        runtime=body.runtime,
    )


@router.get("/projects/{project_id}/similar")
def similar(session: Db, project_id: UUID, limit: Annotated[int, Query(ge=1, le=20)] = 6) -> list[UUID]:
    return ranking.similar_projects(session, project_id, limit)


def _unavailable(_: Request, __: Exception) -> Response:
    return problem(503, "ai_unavailable", "The AI service cannot answer now. Try again later.", {"Retry-After": "60"})


def forget_calls(session: Session) -> None:
    session.execute(
        text("DELETE FROM ai_calls WHERE created_at < now() - make_interval(days => :days)"), {"days": CALLS_KEPT_DAYS}
    )


def build(ai: Ai, worker: Worker | None = None) -> FastAPI:
    @asynccontextmanager
    async def life(_: FastAPI) -> AsyncIterator[None]:
        if worker is None:
            yield
            return
        thread = threading.Thread(target=worker.run, name="ai-worker")
        thread.start()
        try:
            yield
        finally:
            worker.stop()
            thread.join()

    app = FastAPI(title="Startup AI", version="1", lifespan=life)
    install(app)
    app.add_exception_handler(AiUnavailableError, _unavailable)
    app.add_exception_handler(InvalidOutputError, _unavailable)
    app.add_exception_handler(UnavailableError, _unavailable)
    app.state.ai = ai
    app.include_router(router)

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> dict[str, str]:
        with ai.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app


def consumers(ai: Ai, core: CorePlatform) -> list[Consumer]:
    return [
        analysis.consumer(ai.gateway, ai.core, ai.extracts),
        rag.consumer(core, ai.gateway, ai.settings.embedding_model),
    ]


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging("ai-intelligence", settings.log_level)
    setup_tracing("ai-intelligence", settings.app_env, settings.otlp_endpoint)
    url = settings.database_url.get_secret_value()
    engine = make_engine(url)
    # A pool of its own: callers hold a connection while the gateway needs another one, and would wait for each other.
    gateway = build_gateway(settings, make_engine(url, pool_size=5))
    http = httpx2.Client(timeout=20)
    key = settings.ai_service_key.get_secret_value()
    client = CoreClient(http, settings.core_api_url, key)
    ai = Ai(settings, engine, gateway, client, ExtractSource(http, settings.artifacts_api_url, key))
    core = load_core(PlatformSettings().core_adapter)  # type: ignore[call-arg]  # values come from the environment
    worker = Worker(
        engine,
        consumers(ai, core),
        [Task("ai-calls-retention", timedelta(days=1), forget_calls)],
        threads=settings.ai_worker_threads,
    )
    return build(ai, worker)
