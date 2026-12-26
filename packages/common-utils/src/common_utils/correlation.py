"""The correlation ID that ties one request to every log line, event and job it causes."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID, uuid4

_current: ContextVar[UUID | None] = ContextVar("correlation_id", default=None)


def current_correlation_id() -> UUID | None:
    return _current.get()


@contextmanager
def correlation(value: UUID | None = None) -> Iterator[UUID]:
    correlation_id = value or uuid4()
    token = _current.set(correlation_id)
    try:
        yield correlation_id
    finally:
        _current.reset(token)
