"""HTTP conventions for every API: correlation IDs, request metrics, and problem+json errors (RFC 9457)."""

import logging
import time
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from common_utils.correlation import correlation, current_correlation_id
from common_utils.tracing import context_from, tracer

log = logging.getLogger(__name__)
CORRELATION_HEADER = "X-Correlation-ID"

REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)


class ProblemError(Exception):
    """Raise from a handler or service to return a documented error."""

    def __init__(self, status: int, code: str, detail: str, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(f"{status} {code}")
        self.status, self.code, self.detail, self.headers = status, code, detail, headers


def problem(
    status: int,
    code: str,
    detail: str,
    headers: Mapping[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    correlation_id = current_correlation_id()
    body = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
        "correlation_id": str(correlation_id) if correlation_id else None,
        **extra,
    }
    return JSONResponse(body, status, dict(headers or {}), media_type="application/problem+json")


def _on_problem(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, ProblemError)  # noqa: S101
    return problem(exc.status, exc.code, exc.detail, exc.headers)


def _on_http(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)  # noqa: S101
    code = HTTPStatus(exc.status_code).name.lower()
    return problem(exc.status_code, code, str(exc.detail), exc.headers)


def _on_validation(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    # The submitted value is left out: it may be personal data.
    errors = [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()]
    return problem(422, "validation_failed", "Some fields are invalid.", errors=errors)


def _correlation_from(headers: Headers) -> UUID | None:
    try:
        return UUID(headers.get(CORRELATION_HEADER, ""))
    except ValueError:
        return None


class ObservabilityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        method: str = scope["method"]
        status = 500
        started = False
        start = time.perf_counter()

        with (
            correlation(_correlation_from(headers)) as correlation_id,
            tracer.start_as_current_span(
                method, context=context_from(headers.get("traceparent")), kind=SpanKind.SERVER
            ) as span,
        ):

            async def send_with_id(message: Message) -> None:
                nonlocal status, started
                if message["type"] == "http.response.start":
                    status, started = message["status"], True
                    MutableHeaders(scope=message)[CORRELATION_HEADER] = str(correlation_id)
                await send(message)

            try:
                await self.app(scope, receive, send_with_id)
            except Exception:
                log.exception("unhandled error")
                if started:
                    raise
                response = problem(500, "internal_error", "Something went wrong on our side.")
                await response(scope, receive, send_with_id)
            finally:
                # The template, not the URL: IDs would explode metric cardinality and leak into logs.
                route = getattr(scope.get("route"), "path", "unmatched")
                seconds = time.perf_counter() - start
                REQUESTS.labels(method, route, status).inc()
                LATENCY.labels(method, route).observe(seconds)
                span.update_name(f"{method} {route}")
                span.set_attributes({"http.route": route, "http.response.status_code": status})
                if status >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                if route not in ("/healthz", "/readyz", "/metrics"):
                    log.info(
                        "request",
                        extra={
                            "method": method,
                            "route": route,
                            "status": status,
                            "duration_ms": round(seconds * 1000, 1),
                        },
                    )


def install(app: FastAPI) -> None:
    """Apply every HTTP convention to an app. The metrics route must not be reachable from the internet."""
    app.add_middleware(ObservabilityMiddleware)
    app.add_exception_handler(ProblemError, _on_problem)
    app.add_exception_handler(HTTPException, _on_http)
    app.add_exception_handler(RequestValidationError, _on_validation)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
