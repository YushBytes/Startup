from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from event_contracts.catalogue import CATALOGUE, EventSpec, Producer
from event_contracts.payloads import Payload


class EventContractError(ValueError):
    """The event is not in the catalogue or does not match its schema."""


class EventEnvelope(BaseModel):
    # Unknown fields are ignored so an older consumer survives an additive change.
    model_config = ConfigDict(frozen=True, extra="ignore")

    event_id: UUID
    event_type: str = Field(pattern=r"^[a-z][a-z_]*\.[a-z][a-z_]*$")
    schema_version: int = Field(ge=1)
    producer: Producer
    occurred_at: AwareDatetime
    correlation_id: UUID
    trace_parent: str | None = Field(default=None, max_length=64, description="W3C traceparent")
    payload: dict[str, Any]


def _spec(event_type: str, version: int) -> EventSpec:
    try:
        return CATALOGUE[event_type, version]
    except KeyError:
        raise EventContractError(f"unknown event {event_type} v{version}") from None


def new_event(
    event_type: str,
    payload: Payload,
    *,
    correlation_id: UUID,
    version: int = 1,
    trace_parent: str | None = None,
    occurred_at: datetime | None = None,
    event_id: UUID | None = None,
) -> EventEnvelope:
    """Build an event. The producer comes from the catalogue, so a module cannot mislabel itself."""
    spec = _spec(event_type, version)
    if type(payload) is not spec.payload:
        raise EventContractError(
            f"{event_type} v{version} needs {spec.payload.__name__}, got {type(payload).__name__}"
        )
    return EventEnvelope(
        event_id=event_id or uuid4(),
        event_type=event_type,
        schema_version=version,
        producer=spec.producer,
        occurred_at=occurred_at or datetime.now(UTC),
        correlation_id=correlation_id,
        trace_parent=trace_parent,
        payload=payload.model_dump(mode="json"),
    )


def parse_payload[P: Payload](event: EventEnvelope, expected: type[P]) -> P:
    """Validate a received payload, ignoring fields added after this consumer was written."""
    spec = _spec(event.event_type, event.schema_version)
    if spec.payload is not expected:
        raise EventContractError(
            f"{event.event_type} carries {spec.payload.__name__}, not {expected.__name__}"
        )
    try:
        return expected.model_validate(event.payload, extra="ignore")
    except ValidationError as exc:
        # Input values are left out: this message reaches logs and the dead-letter table.
        fields = ", ".join(".".join(map(str, e["loc"])) for e in exc.errors(include_input=False))
        raise EventContractError(f"{event.event_type} payload is invalid at: {fields}") from None
