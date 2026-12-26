from datetime import datetime
from uuid import uuid4

import pytest
from event_contracts import CATALOGUE, EventContractError, EventEnvelope, new_event, parse_payload
from event_contracts.payloads import OrderItem, OrderPaid, ProjectRef, ProjectStatusChanged
from pydantic import ValidationError


def project_event() -> EventEnvelope:
    return new_event(
        "project.created", ProjectRef(project_id=uuid4(), owner_id=uuid4()), correlation_id=uuid4()
    )


def test_event_survives_a_json_round_trip() -> None:
    event = project_event()
    received = EventEnvelope.model_validate_json(event.model_dump_json())
    assert received == event
    assert received.producer == "core-api"
    assert parse_payload(received, ProjectRef).model_dump(mode="json") == event.payload


def test_unknown_event_and_version_are_refused() -> None:
    payload = ProjectRef(project_id=uuid4(), owner_id=uuid4())
    with pytest.raises(EventContractError, match="unknown event"):
        new_event("project.exploded", payload, correlation_id=uuid4())
    with pytest.raises(EventContractError, match="v2"):
        new_event("project.created", payload, correlation_id=uuid4(), version=2)


def test_subclass_payload_is_refused() -> None:
    # ProjectStatusChanged is a ProjectRef, but would leak extra fields into project.created.
    payload = ProjectStatusChanged(
        project_id=uuid4(), owner_id=uuid4(), from_status="draft", to_status="submitted"
    )
    with pytest.raises(EventContractError, match="needs ProjectRef"):
        new_event("project.created", payload, correlation_id=uuid4())


def test_producer_cannot_add_undeclared_fields() -> None:
    with pytest.raises(ValidationError):
        ProjectRef(project_id=uuid4(), owner_id=uuid4(), email="a@example.com")  # type: ignore[call-arg]


def test_consumer_tolerates_fields_added_later() -> None:
    event = project_event()
    newer = event.model_copy(update={"payload": {**event.payload, "added_later": 1}})
    assert parse_payload(newer, ProjectRef).project_id


def test_invalid_payload_error_does_not_leak_values() -> None:
    event = project_event().model_copy(update={"payload": {"project_id": "s3cret", "owner_id": str(uuid4())}})
    with pytest.raises(EventContractError) as caught:
        parse_payload(event, ProjectRef)
    assert "project_id" in str(caught.value)
    assert "s3cret" not in str(caught.value)


def test_naive_timestamps_are_refused() -> None:
    with pytest.raises(ValidationError):
        new_event(
            "project.created",
            ProjectRef(project_id=uuid4(), owner_id=uuid4()),
            correlation_id=uuid4(),
            occurred_at=datetime(2026, 1, 1),  # noqa: DTZ001
        )


def test_money_is_non_negative_minor_units() -> None:
    with pytest.raises(ValidationError):
        OrderItem(project_id=uuid4(), offer_kind="hosted", amount_minor=-1)
    with pytest.raises(ValidationError):
        OrderPaid(order_id=uuid4(), buyer_id=uuid4(), currency="inr", items=())


def test_catalogue_document_lists_every_event() -> None:
    with open("docs/contracts/events.md", encoding="utf-8") as f:
        doc = f.read()
    for spec in CATALOGUE.values():
        row = f"| `{spec.name}` | {spec.version} | {spec.producer} | `{spec.payload.__name__}` |"
        assert row in doc, f"docs/contracts/events.md is missing: {row}"
