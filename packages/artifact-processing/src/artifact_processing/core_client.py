"""Asks Person 1's API who may do what, and tells it what was found. Every question goes there anew: no answer is kept.

See "Person 3" in docs/contracts/core-http.md.
"""

import logging
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import httpx2
from common_utils.correlation import current_correlation_id
from common_utils.tracing import current_trace_parent
from common_utils.web import CORRELATION_HEADER, ProblemError
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

# The client logs every address it calls, and ours contain IDs.
logging.getLogger("httpx2").setLevel(logging.WARNING)

MAX_BYTES = 2_000_000


class CoreUnavailableError(ProblemError):
    """No clear answer. Then nothing is stored, shown or sent."""

    def __init__(self) -> None:
        super().__init__(503, "core_unavailable", "We cannot check this now. Try again later.", {"Retry-After": "30"})


class ReportRefusedError(Exception):
    """The report itself is wrong or its project is gone, so sending it again would not help."""


# Only the fields this module needs. The other service may add more.


class ProjectAccess(BaseModel):
    project_id: UUID
    can_edit: bool


class DownloadDecision(BaseModel):
    allowed: bool
    reason: str = Field(pattern=r"^[a-z_]{1,50}$")
    download_id: UUID | None = None
    project_id: UUID | None = None
    artifact_id: UUID | None = None
    sha256: str | None = None
    expires_at: AwareDatetime | None = None


class _Me(BaseModel):
    user_id: UUID


class _Problem(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")


class Check(BaseModel):
    state: Literal["pending", "passed", "failed", "error", "unsupported"]
    tool: str = Field(default="", max_length=200)
    checked_at: datetime | None = None
    findings: dict[str, int] = {}


class Compatibility(BaseModel):
    system: str = Field(min_length=1, max_length=200)
    verdict: Literal["compatible", "likely_compatible", "incompatible", "unknown"]
    basis: Literal["tested", "inferred"]
    checked_at: datetime | None = None


class Report(BaseModel):
    sha256: str
    reported_at: datetime
    scan: Check
    build: Check
    compatibility: list[Compatibility] = []


class CoreClient:
    def __init__(self, http: httpx2.Client, url: str, key: str) -> None:
        self._http, self._url, self._key = http, url.rstrip("/") + "/api/v1", key

    def _call(
        self, method: str, path: str, *, bearer: str = "", key: bool = True, body: Any = None
    ) -> tuple[int, bytes]:
        headers = {"X-Service-Key": self._key} if key else {}
        if bearer:
            headers["Authorization"] = bearer
        if correlation_id := current_correlation_id():
            headers[CORRELATION_HEADER] = str(correlation_id)
        if trace_parent := current_trace_parent():
            headers["traceparent"] = trace_parent
        data = bytearray()
        try:
            # A redirect could carry the key and the person's token to another host.
            with self._http.stream(
                method, self._url + path, json=body, headers=headers, follow_redirects=False
            ) as reply:
                for piece in reply.iter_bytes():
                    data += piece
                    if len(data) > MAX_BYTES:
                        raise CoreUnavailableError
                return reply.status_code, bytes(data)
        except httpx2.HTTPError:
            raise CoreUnavailableError from None

    def _person[M: BaseModel](
        self, model: type[M], method: str, path: str, bearer: str, *, key: bool = True, body: Any = None
    ) -> M:
        """Refusals about the person are passed on. A refusal of our own key is our problem, not theirs."""
        status, data = self._call(method, path, bearer=bearer, key=key, body=body)
        code = _code(data) if status != 200 else ""
        if status == 401 and code != "invalid_service_key":
            raise ProblemError(401, code, "Sign in again.", {"WWW-Authenticate": "Bearer"})
        if status == 403:
            raise ProblemError(403, code, "You are not allowed to do this.")
        if status == 404 and code == "not_found":
            raise ProblemError(404, "not_found", "It was not found.")
        if status == 429:
            raise ProblemError(429, code, "Too many requests. Try again later.", {"Retry-After": "60"})
        if status != 200:
            raise CoreUnavailableError
        try:
            return model.model_validate_json(data)
        except ValidationError:
            raise CoreUnavailableError from None

    def user_id(self, bearer: str) -> UUID:
        return self._person(_Me, "GET", "/me", bearer, key=False).user_id

    def access(self, project_id: UUID, bearer: str) -> ProjectAccess:
        found = self._person(ProjectAccess, "POST", f"/internal/projects/{project_id}/access", bearer)
        if found.project_id != project_id:
            raise CoreUnavailableError
        return found

    def download(self, release_id: UUID, bearer: str) -> DownloadDecision:
        body = {"release_id": str(release_id)}
        return self._person(DownloadDecision, "POST", "/internal/downloads", bearer, body=body)

    def report(self, project_id: UUID, artifact_id: UUID, report: Report) -> None:
        path = f"/internal/projects/{project_id}/files/{artifact_id}"
        status, data = self._call("PUT", path, body=report.model_dump(mode="json"))
        if status == 200:
            return
        if status in (404, 409, 422):
            raise ReportRefusedError(f"{status} {_code(data)}")
        raise CoreUnavailableError


def _code(data: bytes) -> str:
    try:
        return _Problem.model_validate_json(data).code
    except ValidationError:
        return "unknown"
