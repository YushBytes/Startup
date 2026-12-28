"""Transactional outbox and per-consumer deliveries.

`publish` writes the event in the caller's transaction, so a business change and its event commit or roll back
together. A relay then creates one delivery per subscribed consumer. A delivery is the platform's async job: its
ID, correlation ID, status, timeout, attempts and failure reason are all recorded.
"""

from collections.abc import Collection
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from common_utils.correlation import current_correlation_id
from common_utils.db import Base
from common_utils.tracing import current_trace_parent
from event_contracts import EventEnvelope, new_event
from event_contracts.payloads import Payload
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    UniqueConstraint,
    delete,
    func,
    insert,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    event_type: Mapped[str]
    schema_version: Mapped[int]
    producer: Mapped[str]
    occurred_at: Mapped[datetime]
    correlation_id: Mapped[UUID]
    trace_parent: Mapped[str | None]
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    dispatched_at: Mapped[datetime | None]

    __table_args__ = (
        Index("ix_outbox_events_undispatched", "seq", postgresql_where=text("dispatched_at IS NULL")),
        Index(None, "event_type", "occurred_at"),
        Index(None, "correlation_id"),
    )


class EventSubscription(Base):
    __tablename__ = "event_subscriptions"

    consumer: Mapped[str] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(primary_key=True)


class EventDelivery(Base):
    __tablename__ = "event_deliveries"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey(OutboxEvent.event_id, ondelete="CASCADE"))
    consumer: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="pending")
    attempts: Mapped[int] = mapped_column(server_default="0")
    # While running, this is the moment the lease expires and another worker may take over.
    next_attempt_at: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_token: Mapped[UUID | None]
    failure_reason: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("event_id", "consumer"),
        CheckConstraint("status IN ('pending', 'running', 'done', 'dead')", name="status"),
        Index(
            "ix_event_deliveries_due",
            "consumer",
            "next_attempt_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        Index("ix_event_deliveries_dead", "consumer", postgresql_where=text("status = 'dead'")),
    )


def publish(
    session: Session,
    event_type: str,
    payload: Payload,
    *,
    version: int = 1,
    occurred_at: datetime | None = None,
) -> EventEnvelope:
    """Record an event in the caller's transaction. Nothing is sent unless that transaction commits."""
    event = new_event(
        event_type,
        payload,
        version=version,
        correlation_id=current_correlation_id() or uuid4(),
        trace_parent=current_trace_parent(),
        occurred_at=occurred_at,
    )
    session.execute(insert(OutboxEvent).values(**event.model_dump()))
    return event


def set_subscriptions(session: Session, consumer: str, event_types: Collection[str]) -> None:
    """Make the stored subscriptions of one consumer match its code."""
    session.execute(
        delete(EventSubscription).where(
            EventSubscription.consumer == consumer, EventSubscription.event_type.not_in(event_types)
        )
    )
    if event_types:
        rows = [{"consumer": consumer, "event_type": t} for t in sorted(event_types)]
        session.execute(pg_insert(EventSubscription).values(rows).on_conflict_do_nothing())


_RELAY = text("""
    WITH batch AS (
        SELECT event_id, event_type FROM outbox_events
        WHERE dispatched_at IS NULL ORDER BY seq LIMIT :size FOR UPDATE SKIP LOCKED
    ), delivered AS (
        INSERT INTO event_deliveries (event_id, consumer)
        SELECT b.event_id, s.consumer FROM batch b JOIN event_subscriptions s USING (event_type)
        ON CONFLICT DO NOTHING
    )
    UPDATE outbox_events o SET dispatched_at = now() FROM batch b WHERE o.event_id = b.event_id
    RETURNING o.event_id
""")


def relay(session: Session, size: int = 500) -> int:
    """Turn committed events into deliveries. Safe to run in several workers at once."""
    return len(session.execute(_RELAY, {"size": size}).all())


def replay(session: Session, consumer: str, since: datetime, until: datetime) -> int:
    """Deliver past events to a consumer again, including events from before it subscribed."""
    return len(
        session.execute(
            text("""
                INSERT INTO event_deliveries (event_id, consumer)
                SELECT o.event_id, s.consumer FROM outbox_events o JOIN event_subscriptions s USING (event_type)
                WHERE s.consumer = :consumer AND o.occurred_at >= :since AND o.occurred_at < :until
                ON CONFLICT (event_id, consumer) DO UPDATE
                SET status = 'pending', attempts = 0, next_attempt_at = now(), failure_reason = NULL,
                    finished_at = NULL
                WHERE event_deliveries.status IN ('done', 'dead')
                RETURNING id
            """),
            {"consumer": consumer, "since": since, "until": until},
        ).all()
    )


def requeue_dead(session: Session, consumer: str, delivery_id: int | None = None) -> int:
    """Give dead deliveries a fresh set of attempts, once their cause is fixed."""
    return len(
        session.execute(
            text("""
                UPDATE event_deliveries
                SET status = 'pending', attempts = 0, next_attempt_at = now(), finished_at = NULL
                WHERE status = 'dead' AND consumer = :consumer
                  AND (CAST(:id AS bigint) IS NULL OR id = :id)
                RETURNING id
            """),
            {"consumer": consumer, "id": delivery_id},
        ).all()
    )
