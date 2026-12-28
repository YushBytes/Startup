"""Talks to Person 1's API about analyses, and to Person 3's about the text of a file."""

import logging
from typing import Any, Literal
from uuid import UUID

import httpx2
from common_utils.correlation import current_correlation_id
from common_utils.tracing import current_trace_parent
from common_utils.web import CORRELATION_HEADER
from event_contracts.payloads import Outcome
from pydantic import BaseModel, Field, ValidationError

from ai_intelligence.copilot import AskedQuestion, Line, ProposedValue
from ai_intelligence.schemas import SafeExtract, Strict

# The client logs every address it calls, and ours contain IDs.
logging.getLogger("httpx2").setLevel(logging.WARNING)

CORE_BYTES = 5_000_000
EXTRACT_BYTES = 25_000_000


class NotAllowedError(Exception):
    """The owner has not turned on AI help."""


class GoneError(Exception):
    """The project does not exist any more."""


class StaleError(Exception):
    """The project changed after it was read."""


class UnavailableError(Exception):
    """The other service did not answer as agreed. Trying again later may help."""


# Only the fields this module needs. The other service may add more.


class Scan(BaseModel):
    state: Literal["pending", "passed", "failed", "error", "unsupported"]


class CheckedFile(BaseModel):
    artifact_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scan: Scan


class KnownQuestion(BaseModel):
    text: str = Field(max_length=500)
    answer: str | None = Field(max_length=5000)


class Context(BaseModel):
    project_id: UUID
    revision: int
    content: dict[str, str | list[str] | None] = Field(max_length=50)
    files: list[CheckedFile] = Field(max_length=100, description="Newest first")
    questions: list[KnownQuestion] = Field(max_length=10_000)


class Analysis(Strict):
    run_id: UUID
    revision: int
    source: Line = Field(min_length=1, max_length=200)
    outcome: Outcome = "passed"
    proposals: list[ProposedValue] = Field(default=[], max_length=7)
    questions: list[AskedQuestion] = Field(default=[], max_length=20)


class _Run(BaseModel):
    run_id: UUID
    outcome: Outcome


class _Recorded(BaseModel):
    last_run: _Run


class _Problem(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")


def _call(http: httpx2.Client, method: str, url: str, key: str, limit: int, body: Any = None) -> tuple[int, bytes]:
    headers = {"X-Service-Key": key}
    if correlation_id := current_correlation_id():
        headers[CORRELATION_HEADER] = str(correlation_id)
    if trace_parent := current_trace_parent():
        headers["traceparent"] = trace_parent
    data = bytearray()
    try:
        # A redirect could carry the key to another host.
        with http.stream(method, url, json=body, headers=headers, follow_redirects=False) as reply:
            for part in reply.iter_bytes():
                data += part
                if len(data) > limit:
                    raise UnavailableError("the response is too large")
            return reply.status_code, bytes(data)
    except httpx2.HTTPError as exc:
        raise UnavailableError(type(exc).__name__) from None


def _parse[M: BaseModel](model: type[M], data: bytes) -> M:
    try:
        return model.model_validate_json(data)
    except ValidationError as exc:
        # Its message quotes the input, so it is not passed on.
        raise UnavailableError(f"the response has {exc.error_count()} invalid fields in {model.__name__}") from None


class CoreClient:
    def __init__(self, http: httpx2.Client, url: str, key: str) -> None:
        self._http, self._url, self._key = http, url.rstrip("/"), key

    def _analysis(self, method: str, project_id: UUID, body: Any = None) -> bytes:
        url = f"{self._url}/api/v1/internal/projects/{project_id}/analysis"
        status, data = _call(self._http, method, url, self._key, CORE_BYTES, body)
        if status == 200:
            return data
        try:
            code = _Problem.model_validate_json(data).code
        except ValidationError:
            code = "unknown"
        if status == 403:
            raise NotAllowedError(code)
        if status == 404:
            raise GoneError(code)
        if code == "stale_analysis":
            raise StaleError(code)
        raise UnavailableError(f"core API answered {status} {code}")

    def context(self, project_id: UUID) -> Context:
        found = _parse(Context, self._analysis("GET", project_id))
        if found.project_id != project_id:
            raise UnavailableError("the response is about another project")
        return found

    def record(self, project_id: UUID, analysis: Analysis) -> Outcome:
        """Returns the outcome that counts: when this run was stored before, the first result stays."""
        body = analysis.model_dump(mode="json")
        last = _parse(_Recorded, self._analysis("POST", project_id, body)).last_run
        return last.outcome if last.run_id == analysis.run_id else analysis.outcome


class ExtractSource:
    """PROPOSED contract, to be agreed with Person 3: GET /api/v1/internal/artifacts/{artifact_id}/extract returns a
    `SafeExtract` as JSON, or 404 when there is none. It takes the AI service's key.
    """

    def __init__(self, http: httpx2.Client, url: str | None, key: str) -> None:
        self._http, self._url, self._key = http, url.rstrip("/") if url else None, key

    def get(self, artifact_id: UUID) -> SafeExtract | None:
        """The caller makes sure that the file passed its scan. None: nothing is known about the file."""
        if self._url is None:
            return None
        url = f"{self._url}/api/v1/internal/artifacts/{artifact_id}/extract"
        status, data = _call(self._http, "GET", url, self._key, EXTRACT_BYTES)
        if status == 404:
            return None
        if status != 200:
            raise UnavailableError(f"artifact service answered {status}")
        extract = _parse(SafeExtract, data)
        if extract.artifact_id != artifact_id:
            raise UnavailableError("the response is about another file")
        return extract
