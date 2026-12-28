"""JSON logs on stdout, with secrets and personal data scrubbed."""

import json
import logging
import re
import sys
import traceback
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

from opentelemetry import trace
from pydantic import ValidationError

from common_utils.correlation import current_correlation_id

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}
_SENSITIVE_KEY = re.compile(
    r"passw|secret|token|authorization|cookie|api_?key|credential|email|phone|card", re.IGNORECASE
)
_SCRUB = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]+"), r"\1 [redacted]"),
    (re.compile(r"(?i)\b([\w-]*(?:password|secret|token|api_?key))(\s*[=:]\s*)[^\s,;&]+"), r"\1\2[redacted]"),
    (re.compile(r"(\w+://[^:/\s]+):[^@\s]+@"), r"\1:[redacted]@"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    # PostgreSQL puts row values here.
    (re.compile(r"DETAIL:.*"), "DETAIL: [redacted]"),
]


def scrub(text: str) -> str:
    for pattern, replacement in _SCRUB:
        text = pattern.sub(replacement, text)
    return text


def redact(key: str, value: Any) -> Any:
    if _SENSITIVE_KEY.search(key):
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): redact(str(k), v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(key, v) for v in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    return scrub(str(value))


def describe_exception(exc: BaseException) -> str:
    """One safe line for logs and failure records. Validation errors quote the input, so only count them."""
    if isinstance(exc, ValidationError):
        return f"ValidationError: {exc.error_count()} invalid fields in {exc.title}"
    return scrub(f"{type(exc).__name__}: {exc}")[:1000]


def _frames(tb: TracebackType | None) -> list[str]:
    return [f"{f.filename}:{f.lineno} {f.name}" for f in traceback.extract_tb(tb)]


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "message": scrub(record.getMessage()),
        }
        if correlation_id := current_correlation_id():
            line["correlation_id"] = str(correlation_id)
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            line["trace_id"] = trace.format_trace_id(span.trace_id)
        for key, value in vars(record).items():
            if key not in _STANDARD and key not in line:
                line[key] = redact(key, value)
        if record.exc_info and record.exc_info[1]:
            line["error"] = describe_exception(record.exc_info[1])
            line["stack"] = _frames(record.exc_info[2])
        return json.dumps(line, ensure_ascii=False)


def setup_logging(service: str, level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    # web.py logs requests by route. Uvicorn's access log would add raw URLs with their query strings.
    logging.getLogger("uvicorn.access").disabled = True
