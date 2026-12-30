"""The artifact service: uploads, results and downloads for people, and one route for the AI service.

It has no accounts of its own. Each request goes to Person 1's API with the person's own token before anything happens.
"""

import asyncio
import hmac
import logging
import re
from collections import Counter as Counts
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import IO, Annotated, Any
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx2
from common_utils.db import make_engine
from common_utils.logs import setup_logging
from common_utils.tracing import setup_tracing
from common_utils.web import ProblemError, install
from event_contracts.payloads import ArtifactDownloaded, ArtifactRef, CompatibilityChecked
from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from platform_ops import outbox
from platform_ops.periodic import Task
from prometheus_client import Counter
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from artifact_processing import compatibility, readiness, sbom
from artifact_processing.archive import Limits, detect, format_of_name
from artifact_processing.checks import Check, ScanState
from artifact_processing.core_client import CoreClient, CoreUnavailableError
from artifact_processing.dependencies import Dependencies
from artifact_processing.execution import Execution
from artifact_processing.facts import Facts, File
from artifact_processing.facts import load as load_facts
from artifact_processing.models import Artifact
from artifact_processing.pipeline import Pipeline, load_checks
from artifact_processing.sandbox import ACTIVE, ExecutionAdapter, RunView
from artifact_processing.scanners import ClamAV, MalwareScanner, Osv, ScannerError
from artifact_processing.settings import ArtifactSettings, get_settings
from artifact_processing.storage import CHUNK, Key, LocalStorage, Storage, checksum

log = logging.getLogger(__name__)

MAX_JSON = 64 * 1024

MISMATCHES = Counter("artifact_checksum_mismatches_total", "Stored files that are not what was uploaded")


@dataclass
class Artifacts:
    settings: ArtifactSettings
    engine: Engine
    storage: Storage
    core: CoreClient
    pipeline: Pipeline
    # Now running, for each person. Only the event loop changes it.
    uploaders: Counts[UUID] = field(default_factory=Counts)


def _artifacts(request: Request) -> Artifacts:
    artifacts: Artifacts = request.app.state.artifacts
    return artifacts


Service = Annotated[Artifacts, Depends(_artifacts)]


def _bearer(authorization: Annotated[str, Header()] = "") -> str:
    """Only its form. Whether it is valid, Person 1's API decides."""
    if not re.fullmatch(r"(?i:bearer) [\w.~+/=-]{1,500}", authorization, re.ASCII):
        raise ProblemError(401, "unauthenticated", "Sign in first.", {"WWW-Authenticate": "Bearer"})
    return authorization


Bearer = Annotated[str, Depends(_bearer)]


def _ai_service(service: Service, x_service_key: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(x_service_key.encode(), service.settings.ai_service_key.get_secret_value().encode()):
        raise ProblemError(401, "invalid_service_key", "The service key is not valid.")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1", dependencies=[Depends(_no_store)])


def _not_found() -> ProblemError:
    return ProblemError(404, "not_found", "The file was not found.")


# --- what people see --------------------------------------------------------------------------------------------------


class ArtifactView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    artifact_id: UUID
    project_id: UUID
    filename: str
    size_bytes: int
    sha256: str
    status: str = Field(description="queued, processing, completed, or failed when we gave up")
    scan_state: ScanState = Field(description="Only `passed` allows a publication")
    problem: str | None
    created_at: datetime
    scanned_at: datetime | None


class ArtifactDetail(ArtifactView):
    checks: list[Check] = Field(description="The checks behind `scan_state`, or those of the last attempt")


class Inventory(BaseModel):
    root: str
    files: list[File]
    total_files: int
    links: list[str]
    expanded_bytes: int
    languages: dict[str, int]
    manifests: list[str]
    lockfiles: list[str]
    documentation: list[str]
    licences: list[str]
    needs: compatibility.Needs


class CompatibilityAnswer(BaseModel):
    result: compatibility.Compatibility


def _load(service: Artifacts, artifact_id: UUID, bearer: str) -> Artifact:
    """An unknown file and a file of a project the person cannot see give the same answer."""
    with Session(service.engine) as session:
        found = session.get(Artifact, artifact_id)
    if found is None:
        service.core.user_id(bearer)  # so that a wrong token gives 401 for every ID
        raise _not_found()
    try:
        service.core.access(found.project_id, bearer)
    except ProblemError as exc:
        if exc.status == 404:
            raise _not_found() from None
        raise
    return found


def _facts(service: Artifacts, artifact: Artifact) -> Facts | None:
    return load_facts(service.storage.read_facts(artifact.key), artifact.sha256)


def _known_facts(service: Artifacts, artifact: Artifact) -> Facts:
    if (facts := _facts(service, artifact)) is None:
        raise ProblemError(409, "not_inspected", "The archive has not been read yet, or it could not be read.")
    return facts


def _checks(service: Artifacts, artifact: Artifact) -> list[Check]:
    with Session(service.engine) as session:
        return load_checks(session, artifact.artifact_id, artifact.result_run or artifact.run)


# --- upload -----------------------------------------------------------------------------------------------------------


_NAME = re.compile(
    r"[^/\\:*?\"<>|\x00-\x1f\x7f-\x9f"
    r"\u200b\u200e\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff]{1,200}"  # not seen, or changes the direction
)


def _clean_name(filename: str) -> str:
    """Only for showing it and as a proposal for the download. No path is ever made from it."""
    if not _NAME.fullmatch(filename):
        raise ProblemError(422, "invalid_filename", "The name of the file contains characters that are not allowed.")
    return filename.strip()


def _too_large(limit: int) -> ProblemError:
    return ProblemError(413, "file_too_large", f"A file can have at most {limit // (1024 * 1024)} MB.")


@router.post("/artifacts", status_code=201, tags=["artifacts"])
async def upload(
    service: Service,
    request: Request,
    response: Response,
    bearer: Bearer,
    project_id: UUID,
    filename: Annotated[str, Query(min_length=1, max_length=200)],
    x_content_sha256: Annotated[str | None, Header(pattern=r"^[0-9a-f]{64}$")] = None,
) -> ArtifactView:
    """The body is the file itself. The same file again gives the same artifact, with status 200."""
    settings = service.settings
    name = _clean_name(filename)
    form = format_of_name(name)
    if form is None:
        raise ProblemError(415, "unsupported_type", "Upload a .zip, .tar.gz, .tgz or .tar file.")
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > settings.max_upload_bytes:
        raise _too_large(settings.max_upload_bytes)
    # Before the first byte is stored.
    user_id = await run_in_threadpool(service.core.user_id, bearer)
    access = await run_in_threadpool(service.core.access, project_id, bearer)
    if not access.can_edit:
        raise ProblemError(403, "not_allowed", "You cannot add files to this project.")
    if service.uploaders[user_id] >= settings.max_uploads_per_person:
        raise ProblemError(429, "too_many_uploads", "Wait until your other uploads are done.", {"Retry-After": "30"})
    if service.uploaders.total() >= settings.max_uploads:
        raise ProblemError(503, "busy", "Too many uploads at the moment. Try again soon.", {"Retry-After": "30"})
    free = service.storage.free_bytes()
    if free is not None and free < settings.min_free_bytes + settings.max_upload_bytes:
        log.error("storage is full")
        raise ProblemError(507, "storage_full", "We cannot take files at the moment. Try again later.")
    service.uploaders[user_id] += 1
    try:
        incoming = service.storage.incoming()
        try:
            try:
                async with asyncio.timeout(settings.upload_seconds):
                    async for piece in request.stream():
                        if incoming.size + len(piece) > settings.max_upload_bytes:
                            raise _too_large(settings.max_upload_bytes)
                        incoming.write(piece)
            except ClientDisconnect:
                raise ProblemError(400, "upload_cut_off", "The connection ended before the file did.") from None
            except TimeoutError:
                raise ProblemError(408, "upload_too_slow", "The upload took too long.") from None
            if not incoming.size:
                raise ProblemError(422, "empty_file", "The file is empty.")
            if x_content_sha256 and x_content_sha256 != incoming.sha256:
                raise ProblemError(422, "checksum_mismatch", "The file arrived damaged. Upload it again.")
            if detect(incoming.head(512)) != form:
                raise ProblemError(415, "unsupported_type", "The content of the file does not match its name.")
            # An upload can take many minutes, and the person may have left the team meanwhile.
            if not (await run_in_threadpool(service.core.access, project_id, bearer)).can_edit:
                raise ProblemError(403, "not_allowed", "You cannot add files to this project.")
            made, artifact = await run_in_threadpool(_store, service, project_id, name, form, incoming)
        finally:
            incoming.discard()
    finally:
        service.uploaders[user_id] -= 1
        service.uploaders += Counts()  # forgets those with none
    if made:
        log.info(
            "artifact uploaded",
            extra={"artifact_id": artifact.artifact_id, "project_id": project_id, "user_id": user_id},
        )
        # The team sees the file at once. When this fails, the worker does it.
        await run_in_threadpool(service.pipeline.report, artifact.artifact_id)
    else:
        response.status_code = 200
    return ArtifactView.model_validate(artifact)


def _store(service: Artifacts, project_id: UUID, name: str, form: str, incoming: Any) -> tuple[bool, Artifact]:
    """The file is in its place before the row that names it is visible to anyone."""
    same = select(Artifact).where(Artifact.project_id == project_id, Artifact.sha256 == incoming.sha256)
    artifact_id = uuid4()
    key = Key(artifact_id, incoming.sha256)
    kept = False
    try:
        with Session(service.engine, expire_on_commit=False) as session, session.begin():
            # One upload per project at a time gets past here, so that two together cannot exceed the limit.
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:p, 3))"), {"p": str(project_id)})
            if known := session.scalar(same.with_for_update()):
                if not service.storage.exists(known.key):
                    log.error("a lost file was uploaded again", extra={"artifact_id": known.artifact_id})
                    incoming.keep(known.key)
                if known.status == "failed" or (known.status, known.scan_state) == ("completed", "error"):
                    # The only way for a person to ask for another try. A result about the file itself stays.
                    known.status, known.attempts, known.next_run_at = "queued", 0, func.now()
                    session.flush()
                    session.refresh(known)
                return False, known
            used = session.scalar(select(func.sum(Artifact.size_bytes)).where(Artifact.project_id == project_id)) or 0
            if used + incoming.size > service.settings.max_project_bytes:
                raise ProblemError(409, "project_full", "The files of this project have reached their size limit.")
            incoming.keep(key)
            kept = True
            made = Artifact(
                artifact_id=artifact_id,
                project_id=project_id,
                filename=name,
                archive_format=form,
                size_bytes=incoming.size,
                sha256=incoming.sha256,
            )
            session.add(made)
            session.flush()
            session.refresh(made)
            outbox.publish(session, "artifact.uploaded", ArtifactRef(artifact_id=artifact_id, project_id=project_id))
        return True, made
    except Exception:
        if kept and not _recorded(service, artifact_id):
            service.storage.remove(key)
        raise


def _recorded(service: Artifacts, artifact_id: UUID) -> bool:
    """A commit can succeed although its answer is lost. In doubt the file stays."""
    try:
        with Session(service.engine) as session:
            return session.get(Artifact, artifact_id) is not None
    except SQLAlchemyError:
        return True


# --- results ----------------------------------------------------------------------------------------------------------


@router.get("/artifacts", tags=["artifacts"])
def list_artifacts(service: Service, bearer: Bearer, project_id: UUID) -> list[ArtifactView]:
    """The newest 100."""
    service.core.access(project_id, bearer)
    query = select(Artifact).where(Artifact.project_id == project_id)
    with Session(service.engine) as session:
        rows = session.scalars(query.order_by(Artifact.created_at.desc(), Artifact.artifact_id).limit(100))
        return [ArtifactView.model_validate(row) for row in rows]


@router.get("/artifacts/{artifact_id}", tags=["artifacts"])
def get_artifact(service: Service, bearer: Bearer, artifact_id: UUID) -> ArtifactDetail:
    artifact = _load(service, artifact_id, bearer)
    view = ArtifactView.model_validate(artifact)
    return ArtifactDetail(**view.model_dump(), checks=_checks(service, artifact))


@router.get("/artifacts/{artifact_id}/inventory", tags=["artifacts"])
def get_inventory(
    service: Service,
    bearer: Bearer,
    artifact_id: UUID,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> Inventory:
    facts = _known_facts(service, _load(service, artifact_id, bearer))
    shown = facts.model_dump(include=set(Inventory.model_fields) - {"files", "total_files"})
    start = (page - 1) * page_size
    return Inventory(**shown, files=facts.files[start : start + page_size], total_files=len(facts.files))


@router.get("/artifacts/{artifact_id}/dependencies", tags=["artifacts"])
def get_dependencies(service: Service, bearer: Bearer, artifact_id: UUID) -> Dependencies:
    return _known_facts(service, _load(service, artifact_id, bearer)).dependencies


@router.get("/artifacts/{artifact_id}/sbom", tags=["artifacts"])
def get_sbom(service: Service, bearer: Bearer, artifact_id: UUID) -> dict[str, Any]:
    """CycloneDX 1.6. It lists what the files name, not what a build would really install."""
    return sbom.cyclonedx(_known_facts(service, _load(service, artifact_id, bearer)))


@router.get("/artifacts/{artifact_id}/readiness", tags=["artifacts"])
def get_readiness(service: Service, bearer: Bearer, artifact_id: UUID) -> readiness.Readiness:
    artifact = _load(service, artifact_id, bearer)
    with Session(service.engine) as session:
        latest = next(iter(Execution.runs(session, artifact_id)), None)
    build = RunView.model_validate(latest) if latest else None
    return readiness.evaluate(artifact.scan_state, _checks(service, artifact), _facts(service, artifact), build)  # type: ignore[arg-type]


@router.post("/artifacts/{artifact_id}/compatibility", tags=["artifacts"])
def check_compatibility(
    service: Service, bearer: Bearer, artifact_id: UUID, body: compatibility.SystemProfile
) -> CompatibilityAnswer:
    """Compares what the files say with a system. It says `compatible` only after a run on exactly that system."""
    artifact = _load(service, artifact_id, bearer)
    facts = _known_facts(service, artifact)
    execution = service.pipeline.execution
    with Session(service.engine) as session, session.begin():
        proofs = execution.proofs(session, artifact_id) if execution else []
        result = compatibility.evaluate(facts.needs, body, facts.dependencies, proofs)
        event = CompatibilityChecked(project_id=artifact.project_id, verdict=result.verdict)
        outbox.publish(session, "compatibility.checked", event)
    return CompatibilityAnswer(result=result)


class BuildView(BaseModel):
    available: bool = Field(description="false: there is no sandbox here, so nothing is run")
    supported: bool | None = Field(description="Whether we have a way to try this kind of project. null: not known yet")
    runs: list[RunView] = Field(description="The newest first, at most 20")


def _build_view(service: Artifacts, artifact: Artifact) -> BuildView:
    execution, facts = service.pipeline.execution, _facts(service, artifact)
    with Session(service.engine) as session:
        runs = [RunView.model_validate(run) for run in Execution.runs(session, artifact.artifact_id)]
    supported = execution.plan(facts) is not None if execution and execution.available and facts else None
    return BuildView(available=bool(execution and execution.available), supported=supported, runs=runs)


def _editable(service: Artifacts, artifact_id: UUID, bearer: str) -> Artifact:
    artifact = _load(service, artifact_id, bearer)
    if not service.core.access(artifact.project_id, bearer).can_edit:
        raise ProblemError(403, "not_allowed", "You cannot change this project.")
    return artifact


@router.get("/artifacts/{artifact_id}/build", tags=["artifacts"])
def get_build(service: Service, bearer: Bearer, artifact_id: UUID) -> BuildView:
    return _build_view(service, _load(service, artifact_id, bearer))


@router.post("/artifacts/{artifact_id}/build", status_code=202, tags=["artifacts"])
def start_build(service: Service, bearer: Bearer, artifact_id: UUID) -> BuildView:
    """Tries the file again. The first time happens by itself after a passed scan."""
    artifact = _editable(service, artifact_id, bearer)
    execution = service.pipeline.execution
    if execution is None or not execution.available:
        raise ProblemError(503, "execution_unavailable", "There is no isolated machine for this, so nothing is run.")
    facts = _known_facts(service, artifact)
    with Session(service.engine) as session, session.begin():
        locked = session.get_one(Artifact, artifact_id, with_for_update=True)
        if locked.scan_state != "passed":
            raise ProblemError(409, "not_scanned", "Only a file whose security scan passed can be tried.")
        yesterday = datetime.now(UTC) - timedelta(days=1)
        recent = [r for r in execution.runs(session, artifact_id) if r.created_at > yesterday]
        if len(recent) >= service.settings.max_runs_per_day and all(r.state not in ACTIVE for r in recent):
            raise ProblemError(429, "too_many_runs", "Try again tomorrow.", {"Retry-After": "3600"})
        if execution.request(session, locked, facts, again=True) is None:
            raise ProblemError(409, "unsupported_project", "We have no way to try this kind of project.")
    return _build_view(service, artifact)


@router.post("/artifacts/{artifact_id}/build/cancel", status_code=202, tags=["artifacts"])
def cancel_build(service: Service, bearer: Bearer, artifact_id: UUID) -> BuildView:
    artifact = _editable(service, artifact_id, bearer)
    execution = service.pipeline.execution
    with Session(service.engine) as session, session.begin():
        if execution is None or execution.cancel(session, artifact_id) is None:
            raise ProblemError(409, "nothing_to_cancel", "Nothing is waiting or running.")
    return _build_view(service, artifact)


# --- download ---------------------------------------------------------------------------------------------------------


@router.get("/artifacts/releases/{release_id}/download", tags=["artifacts"], response_class=StreamingResponse)
def download(service: Service, bearer: Bearer, release_id: UUID) -> StreamingResponse:
    """Person 1's API decides each time. There are no links to share: the token goes with the request."""
    user_id = service.core.user_id(bearer)
    decision = service.core.download(release_id, bearer)
    if not decision.allowed:
        raise ProblemError(403, decision.reason, "You cannot download this version.")
    with Session(service.engine) as session:
        artifact = session.get(Artifact, decision.artifact_id) if decision.artifact_id else None
    if artifact is None or decision.expires_at is None or artifact.project_id != decision.project_id:
        log.error("download without a file", extra={"download_id": decision.download_id, "release_id": release_id})
        raise _not_found()
    if artifact.scan_state == "failed":
        # We can know it before they do, when our report could not be sent yet.
        raise ProblemError(403, "not_scanned", "You cannot download this version.")
    file = _verified(service, artifact, decision.sha256, decision.download_id)
    if datetime.now(UTC) >= decision.expires_at:
        file.close()
        raise CoreUnavailableError
    sent = ArtifactDownloaded(
        artifact_id=artifact.artifact_id, project_id=artifact.project_id, release_id=release_id, user_id=user_id
    )
    headers = {
        "Content-Length": str(artifact.size_bytes),
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(artifact.filename, safe='')}",
        "X-Content-SHA256": artifact.sha256,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(_send(service, file, sent), media_type="application/octet-stream", headers=headers)


def _verified(service: Artifacts, artifact: Artifact, expected: str | None, download_id: UUID | None) -> IO[bytes]:
    """The open file whose bytes were just compared, so that nobody can swap it before it is sent."""
    file: IO[bytes] | None = None
    actual = ""
    try:
        file = service.storage.open(artifact.key)
        actual = checksum(file)
    except OSError as exc:
        log.error("file not readable", extra={"artifact_id": artifact.artifact_id, "failure": type(exc).__name__})
    if file is None or not actual == expected == artifact.sha256:
        if file:
            file.close()
        MISMATCHES.inc()
        log.error("checksum mismatch", extra={"artifact_id": artifact.artifact_id, "download_id": download_id})
        raise ProblemError(500, "file_damaged", "The file is damaged, so it was not sent. We have been told.")
    return file


def _send(service: Artifacts, file: IO[bytes], sent: ArtifactDownloaded) -> Iterator[bytes]:
    """The event says that the whole file was handed over, so a broken connection does not count."""
    with file:
        while piece := file.read(CHUNK):
            yield piece
    with Session(service.engine) as session, session.begin():
        outbox.publish(session, "artifact.downloaded", sent)


# --- for the AI service -----------------------------------------------------------------------------------------------


@router.get("/internal/artifacts/{artifact_id}/extract", tags=["internal"], dependencies=[Depends(_ai_service)])
def get_extract(service: Service, artifact_id: UUID) -> dict[str, Any]:
    """`SafeExtract` as Person 2 proposed it. Only for files that passed, so that no known secret gets out this way."""
    with Session(service.engine) as session:
        artifact = session.get(Artifact, artifact_id)
    if artifact is None or artifact.scan_state != "passed" or (facts := _facts(service, artifact)) is None:
        raise _not_found()
    packages = [
        {"name": p.name, "version": p.version, "ecosystem": p.ecosystem} for p in facts.dependencies.packages[:5000]
    ]
    paths = [f.path for f in facts.files if len(f.path) <= 300 and f.path == f.path.strip()]
    return {
        "artifact_id": artifact.artifact_id,
        "sha256": artifact.sha256,
        "files": [e.model_dump() for e in facts.excerpts],
        "paths": paths[:5000],
        "packages": packages,
    }


# --- putting it together ----------------------------------------------------------------------------------------------


class SignatureCollector(Collector):
    """Asks ClamAV when Prometheus does, so the age is right also when nobody uploads anything."""

    def __init__(self, malware: MalwareScanner) -> None:
        self._malware = malware

    def describe(self) -> Iterable[GaugeMetricFamily]:
        return []

    def collect(self) -> Iterable[GaugeMetricFamily]:
        gauge = GaugeMetricFamily("scanner_database_updated_seconds", "When its rules were made", labels=["scanner"])
        try:
            gauge.add_metric(["malware"], self._malware.signatures()[1].timestamp())
        except ScannerError:
            # As old as can be, so that ScannerStale fires.
            gauge.add_metric(["malware"], 0)
        return [gauge]


def open_storage(settings: ArtifactSettings) -> Storage:
    """The only place that names an adapter."""
    return LocalStorage(settings.artifacts_storage_dir)


def build_pipeline(settings: ArtifactSettings, engine: Engine, adapter: ExecutionAdapter | None = None) -> Pipeline:
    """`adapter`: the sandbox. Nobody passes one yet, so nothing is run."""
    storage = open_storage(settings)
    http = httpx2.Client(timeout=20)
    osv = settings.osv_api_url
    age = timedelta(days=settings.signatures_max_age_days)
    return Pipeline(
        engine=engine,
        storage=storage,
        core=CoreClient(http, settings.core_api_url, settings.artifacts_service_key.get_secret_value()),
        limits=Limits(
            settings.max_expanded_bytes, settings.max_entries, settings.max_ratio, float(settings.inspection_seconds)
        ),
        malware=ClamAV(settings.clamav_host, settings.clamav_port, age) if settings.clamav_host else None,
        vulnerabilities=Osv(http, osv, settings.vulnerabilities_block_from) if osv else None,
        optional=frozenset(settings.optional_checks),
        rescan_after=timedelta(days=settings.rescan_days) if settings.rescan_days else None,
        execution=Execution(engine, storage, adapter, settings.sandbox_images, settings.sandbox_limits),
        systems=tuple(settings.compatibility_systems),
    )


def clean_up(storage: Storage) -> Task:
    def run(_: Session) -> None:
        storage.clear_incoming()

    return Task("artifact-incoming", timedelta(hours=1), run)


class SmallBodies:
    """FastAPI reads a JSON body into memory before it looks at the sign-in. Only the upload may be large, and it is a
    stream."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (scope["method"], scope["path"]) == ("POST", "/api/v1/artifacts"):
            await self.app(scope, receive, send)
            return
        size = 0

        async def counted() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > MAX_JSON:
                raise HTTPException(413, "The request is too large.")
            return message

        await self.app(scope, counted, send)


def build(service: Artifacts) -> FastAPI:
    app = FastAPI(title="Startup artifacts", version="1")
    app.add_middleware(SmallBodies)
    install(app)
    # As in the core API: tokens and never cookies, so no website can act with someone's sign-in.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=service.settings.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-Content-SHA256", "X-Correlation-ID"],
        expose_headers=["Content-Disposition", "Retry-After", "X-Content-SHA256", "X-Correlation-ID"],
    )
    app.state.artifacts = service
    app.include_router(router)

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> dict[str, str]:
        with service.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging("artifacts", settings.log_level)
    setup_tracing("artifacts", settings.app_env, settings.otlp_endpoint)
    engine = make_engine(settings.database_url.get_secret_value())
    pipeline = build_pipeline(settings, engine)
    return build(Artifacts(settings, engine, pipeline.storage, pipeline.core, pipeline))
