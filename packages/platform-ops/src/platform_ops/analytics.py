"""Product analytics: event intake, daily metrics and data quality checks.

People are identified by a keyed pseudonym, never by user ID. Behavioural events carry one only with consent. Orders
always do, because repeat purchases and refunds cannot be counted without it. Definitions: docs/contracts/metrics.md.
"""

import hashlib
import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid5

from common_utils.db import Base
from common_utils.web import ProblemError
from event_contracts import EventEnvelope, parse_payload
from event_contracts import payloads as p
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import BigInteger, CheckConstraint, Index, Numeric, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from platform_ops.periodic import Task
from platform_ops.ports import CorePlatform, Principal
from platform_ops.search import SearchDocument
from platform_ops.worker import Consumer

ClientEventName = Literal["impression", "project_view", "search_click", "demo_started", "install_reported"]
TRANSACTIONS = ("purchase", "refund", "dispute")
ACCEPTED_AGE = timedelta(days=7)
CLOCK_SKEW = timedelta(minutes=5)


class AnalyticsEvent(Base):
    __tablename__ = "analytics_events"

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str]
    source: Mapped[str]
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())
    actor: Mapped[str | None]
    project_id: Mapped[UUID | None]
    search_id: Mapped[UUID | None]
    order_id: Mapped[UUID | None]
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None]
    outcome: Mapped[str | None]

    __table_args__ = (
        CheckConstraint("source IN ('client', 'event')", name="source"),
        Index(None, "name", "occurred_at"),
        Index(None, "project_id", "occurred_at"),
        Index(None, "actor"),
        Index(None, "order_id"),
        Index(None, "search_id"),
    )


class Consent(Base):
    __tablename__ = "analytics_consents"

    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(unique=True)
    analytics: Mapped[bool]
    ml_training: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class DailyMetric(Base):
    __tablename__ = "daily_metrics"

    day: Mapped[date] = mapped_column(primary_key=True)
    metric: Mapped[str] = mapped_column(primary_key=True)
    dimension: Mapped[str] = mapped_column(primary_key=True, comment="Currency for money, otherwise empty")
    value: Mapped[Decimal] = mapped_column(Numeric)


class QualityResult(Base):
    __tablename__ = "data_quality_results"

    check: Mapped[str] = mapped_column(primary_key=True)
    violations: Mapped[int] = mapped_column(BigInteger)
    checked_at: Mapped[datetime] = mapped_column(server_default=func.now())


# --- people and consent -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pseudonymizer:
    key: bytes

    def __call__(self, user_id: UUID) -> str:
        return hmac.new(self.key, user_id.bytes, hashlib.sha256).hexdigest()[:32]


class ConsentChoice(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    analytics: bool = Field(default=False, description="Link my activity to a pseudonym")
    ml_training: bool = Field(default=False, description="Allow my pseudonymous activity in training datasets")


def get_consent(session: Session, user_id: UUID) -> ConsentChoice:
    row = session.get(Consent, user_id)
    return ConsentChoice.model_validate(row) if row else ConsentChoice()


def unlink(session: Session, actor: str) -> None:
    """Remove the pseudonym from behavioural events. The events stay as anonymous counts."""
    session.execute(
        update(AnalyticsEvent)
        .where(AnalyticsEvent.actor == actor, AnalyticsEvent.name.not_in(TRANSACTIONS))
        .values(actor=None)
    )


def set_consent(session: Session, pseudonym: Pseudonymizer, user_id: UUID, choice: ConsentChoice) -> ConsentChoice:
    if choice.ml_training and not choice.analytics:
        raise ProblemError(422, "analytics_required", "Training use needs analytics consent as well.")
    values = {"actor": pseudonym(user_id), **choice.model_dump()}
    session.execute(
        insert(Consent)
        .values(user_id=user_id, **values)
        .on_conflict_do_update(index_elements=["user_id"], set_={**values, "updated_at": func.now()})
    )
    if not choice.analytics:
        unlink(session, pseudonym(user_id))
    return choice


def _consenting_actor(session: Session, user_id: UUID | None) -> str | None:
    if user_id is None:
        return None
    return session.scalar(select(Consent.actor).where(Consent.user_id == user_id, Consent.analytics))


# --- intake -----------------------------------------------------------------------------------------------------------


class ClientEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID = Field(description="Created by the client, so a retried request is not counted twice")
    name: ClientEventName
    occurred_at: AwareDatetime
    project_id: UUID
    search_id: UUID | None = None
    outcome: Literal["success", "failure"] | None = Field(default=None, description="For install_reported")


class ClientBatch(BaseModel):
    events: list[ClientEvent] = Field(min_length=1, max_length=50)


class Rejection(BaseModel):
    event_id: UUID
    reason: Literal["too_old", "in_the_future", "unknown_project", "sign_in_required", "outcome_required"]


class IntakeResult(BaseModel):
    accepted: int
    duplicates: int
    rejected: list[Rejection]


def _problem_with(event: ClientEvent, now: datetime, known: set[UUID], user: Principal | None) -> Any:
    if event.occurred_at < now - ACCEPTED_AGE:
        return "too_old"
    if event.occurred_at > now + CLOCK_SKEW:
        return "in_the_future"
    if event.project_id not in known:
        return "unknown_project"
    if event.name == "install_reported":
        if user is None:
            return "sign_in_required"
        if event.outcome is None:
            return "outcome_required"
    return None


def collect(session: Session, user: Principal | None, batch: ClientBatch) -> IntakeResult:
    now = datetime.now(UTC)
    wanted = {e.project_id for e in batch.events}
    known = set(session.scalars(select(SearchDocument.project_id).where(SearchDocument.project_id.in_(wanted))))
    actor = _consenting_actor(session, user.user_id if user else None)
    rows, rejected = [], []
    for event in batch.events:
        if reason := _problem_with(event, now, known, user):
            rejected.append(Rejection(event_id=event.event_id, reason=reason))
        else:
            rows.append({**event.model_dump(), "source": "client", "actor": actor})
    accepted = _insert(session, rows)
    return IntakeResult(accepted=accepted, duplicates=len(rows) - accepted, rejected=rejected)


def _insert(session: Session, rows: Sequence[dict[str, Any]]) -> int:
    if not rows:
        return 0
    statement = insert(AnalyticsEvent).values(rows).on_conflict_do_nothing()
    return len(session.scalars(statement.returning(AnalyticsEvent.event_id)).all())


def _order_rows(event: EventEnvelope, order: p.OrderPaid, name: str, actor: str) -> list[dict[str, Any]]:
    return [
        {
            "event_id": uuid5(event.event_id, str(i)),  # the same on every redelivery
            "name": name,
            "actor": actor,
            "project_id": item.project_id,
            "order_id": order.order_id,
            "amount_minor": item.amount_minor,
            "currency": order.currency,
        }
        for i, item in enumerate(order.items)
    ]


def _rows_for(session: Session, event: EventEnvelope, pseudonym: Pseudonymizer) -> list[dict[str, Any]]:
    one: dict[str, Any] = {"event_id": event.event_id}
    match event.event_type:
        case "order.paid":
            paid = parse_payload(event, p.OrderPaid)
            return _order_rows(event, paid, "purchase", pseudonym(paid.buyer_id))
        case "order.refunded":
            refund = parse_payload(event, p.OrderRefunded)
            return _order_rows(event, refund, "refund", pseudonym(refund.buyer_id))
        case "order.disputed":
            dispute = parse_payload(event, p.OrderDisputed)
            return _order_rows(event, dispute, "dispute", pseudonym(dispute.buyer_id))
        case "artifact.downloaded":
            download = parse_payload(event, p.ArtifactDownloaded)
            actor = _consenting_actor(session, download.user_id)
            return [{**one, "name": "download", "project_id": download.project_id, "actor": actor}]
        case "compatibility.checked":
            check = parse_payload(event, p.CompatibilityChecked)
            actor = _consenting_actor(session, check.user_id)
            return [
                {
                    **one,
                    "name": "compatibility_check",
                    "project_id": check.project_id,
                    "actor": actor,
                    "outcome": check.verdict,
                }
            ]
        case "release.published":
            # Publishing is a public act, so counting active developers does not wait for consent.
            release = parse_payload(event, p.ReleasePublished)
            actor = pseudonym(release.owner_id)
            return [{**one, "name": "release_published", "project_id": release.project_id, "actor": actor}]
        case "project.status_changed":
            status = parse_payload(event, p.ProjectStatusChanged)
            if status.to_status != "published":
                return []
            actor = pseudonym(status.owner_id)
            return [{**one, "name": "project_published", "project_id": status.project_id, "actor": actor}]
        case "user.registered":
            return [{**one, "name": "signup"}]
    return []


def consumer(pseudonym: Pseudonymizer) -> Consumer:
    def handle(session: Session, event: EventEnvelope) -> None:
        blank = dict.fromkeys(("actor", "project_id", "order_id", "amount_minor", "currency", "outcome"))
        rows = _rows_for(session, event, pseudonym)
        _insert(session, [{**blank, **r, "source": "event", "occurred_at": event.occurred_at} for r in rows])

    types = frozenset(
        {
            "order.paid",
            "order.refunded",
            "order.disputed",
            "artifact.downloaded",
            "compatibility.checked",
            "release.published",
            "project.status_changed",
            "user.registered",
        }
    )
    return Consumer("analytics", types, handle)


# --- metrics ----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    formula: str
    sql: str  # returns (dimension, value); a rate returns no row when its denominator is zero


_DAY = "occurred_at >= :day AND occurred_at < :day + interval '1 day'"
_MONTH = "occurred_at >= :day - interval '27 days' AND occurred_at < :day + interval '1 day'"


def _count(name: str) -> Metric:
    return Metric(
        f"Number of {name} events", f"SELECT '', count(*) FROM analytics_events WHERE name = '{name}' AND {_DAY}"
    )


def _money(name: str) -> Metric:
    return Metric(
        f"Sum of {name} amounts in minor units, per currency",
        f"SELECT currency, sum(amount_minor) FROM analytics_events WHERE name = '{name}' AND {_DAY} GROUP BY currency",
    )


METRICS: dict[str, Metric] = {
    "signups": _count("signup"),
    "impressions": _count("impression"),
    "project_views": _count("project_view"),
    "demos": _count("demo_started"),
    "downloads": _count("download"),
    "compatibility_checks": _count("compatibility_check"),
    "sales_minor": _money("purchase"),
    "refunds_minor": _money("refund"),
    "orders": Metric(
        "Distinct orders paid",
        f"SELECT '', count(DISTINCT order_id) FROM analytics_events WHERE name = 'purchase' AND {_DAY}",
    ),
    "disputes": Metric(
        "Distinct orders disputed",
        f"SELECT '', count(DISTINCT order_id) FROM analytics_events WHERE name = 'dispute' AND {_DAY}",
    ),
    "repeat_buyers": Metric(
        "Distinct buyers today who already had an earlier, different order",
        f"""SELECT '', count(DISTINCT t.actor) FROM analytics_events t
            WHERE t.name = 'purchase' AND t.{_DAY.replace("AND ", "AND t.")} AND EXISTS (
                SELECT 1 FROM analytics_events e WHERE e.name = 'purchase' AND e.actor = t.actor
                AND e.order_id <> t.order_id AND e.occurred_at < t.occurred_at)""",
    ),
    "active_developers_28d": Metric(
        "Distinct developers who published a project or release in the 28 days ending today",
        f"""SELECT '', count(DISTINCT actor) FROM analytics_events
            WHERE name IN ('project_published', 'release_published') AND {_MONTH}""",
    ),
    "view_to_order_rate": Metric(
        "Orders today / project views today",
        f"""SELECT '', count(DISTINCT order_id) FILTER (WHERE name = 'purchase')::numeric
                / count(*) FILTER (WHERE name = 'project_view')
            FROM analytics_events WHERE {_DAY} HAVING count(*) FILTER (WHERE name = 'project_view') > 0""",
    ),
    "install_success_rate": Metric(
        "Installs reported successful today / installs reported today",
        f"""SELECT '', avg((outcome = 'success')::int) FROM analytics_events
            WHERE name = 'install_reported' AND {_DAY} HAVING count(*) > 0""",
    ),
    "refund_rate_28d": Metric(
        "Of orders paid in the 28 days ending today, the share with any refund so far",
        f"""SELECT '', avg((EXISTS (SELECT 1 FROM analytics_events r
                WHERE r.name = 'refund' AND r.order_id = o.order_id))::int)
            FROM (SELECT DISTINCT order_id FROM analytics_events WHERE name = 'purchase' AND {_MONTH}) o
            HAVING count(*) > 0""",
    ),
    "search_click_rate": Metric(
        "Of today's searches, the share with at least one click",
        """SELECT '', avg((EXISTS (SELECT 1 FROM analytics_events c
                WHERE c.name = 'search_click' AND c.search_id = q.search_id))::int)
           FROM search_queries q WHERE q.created_at >= :day AND q.created_at < :day + interval '1 day'
           HAVING count(*) > 0""",
    ),
    "search_no_result_rate": Metric(
        "Of today's searches, the share that matched nothing exactly",
        """SELECT '', avg((result_count = 0)::int) FROM search_queries
           WHERE created_at >= :day AND created_at < :day + interval '1 day' HAVING count(*) > 0""",
    ),
}


def compute_day(session: Session, day: date) -> None:
    """Recalculate one UTC day from the raw events. Safe to repeat."""
    session.execute(text("SELECT pg_advisory_xact_lock(4004, :d)"), {"d": day.toordinal()})
    session.execute(text("DELETE FROM daily_metrics WHERE day = :day"), {"day": day})
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
    for name, metric in METRICS.items():
        rows = session.execute(text(metric.sql), {"day": midnight}).all()
        session.add_all(DailyMetric(day=day, metric=name, dimension=d, value=v) for d, v in rows)
    session.flush()


def compute_recent(session: Session) -> None:
    """Late events are accepted for a week, so every day they can still reach is recalculated."""
    today = datetime.now(UTC).date()
    for age in range(ACCEPTED_AGE.days + 1):
        compute_day(session, today - timedelta(days=age))


# --- quality ----------------------------------------------------------------------------------------------------------

# Each query counts violations. Anything above zero raises an alert.
QUALITY_CHECKS: dict[str, str] = {
    "order_missing_from_analytics": """
        SELECT count(*) FROM outbox_events o WHERE o.event_type = 'order.paid'
        AND o.created_at < now() - interval '1 hour' AND NOT EXISTS (
            SELECT 1 FROM analytics_events a
            WHERE a.name = 'purchase' AND a.order_id = (o.payload->>'order_id')::uuid)""",
    "refund_without_purchase": """
        SELECT count(DISTINCT r.order_id) FROM analytics_events r WHERE r.name = 'refund' AND NOT EXISTS (
            SELECT 1 FROM analytics_events p WHERE p.name = 'purchase' AND p.order_id = r.order_id)""",
    "refund_exceeds_purchase": """
        SELECT count(*) FROM (
            SELECT 1 FROM analytics_events WHERE name IN ('purchase', 'refund') GROUP BY order_id, currency
            HAVING bool_or(name = 'purchase') AND sum(amount_minor) FILTER (WHERE name = 'refund')
                > sum(amount_minor) FILTER (WHERE name = 'purchase')) x""",
    "order_paid_twice": """
        SELECT count(*) FROM (
            SELECT 1 FROM outbox_events WHERE event_type = 'order.paid'
            GROUP BY payload->>'order_id' HAVING count(*) > 1) x""",
    "event_in_the_future": """
        SELECT count(*) FROM analytics_events WHERE occurred_at > received_at + interval '10 minutes'""",
}


def check_quality(session: Session, checks: Mapping[str, str] = QUALITY_CHECKS) -> dict[str, int]:
    results = {name: int(session.scalar(text(sql)) or 0) for name, sql in checks.items()}
    for name, violations in results.items():
        values = {"violations": violations, "checked_at": func.now()}
        session.execute(
            insert(QualityResult)
            .values(check=name, **values)
            .on_conflict_do_update(index_elements=["check"], set_=values)
        )
    return results


def _check(session: Session) -> None:
    check_quality(session)


def tasks() -> list[Task]:
    return [
        Task("metrics", timedelta(hours=1), compute_recent),
        Task("data-quality", timedelta(minutes=15), _check),
    ]


# --- reading ----------------------------------------------------------------------------------------------------------


class MetricPoint(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    metric: str
    dimension: str
    value: Decimal


def read_metrics(session: Session, names: list[str], since: date, until: date) -> list[MetricPoint]:
    query = select(DailyMetric).where(DailyMetric.day.between(since, until))
    if names:
        query = query.where(DailyMetric.metric.in_(names))
    rows = session.scalars(query.order_by(DailyMetric.metric, DailyMetric.dimension, DailyMetric.day))
    return [MetricPoint.model_validate(r) for r in rows]


class ProjectStats(BaseModel):
    project_id: UUID
    days: int
    counts: dict[str, int]
    sales_minor: dict[str, int]
    refunds_minor: dict[str, int]


def project_stats(session: Session, core: CorePlatform, user: Principal, project_id: UUID, days: int) -> ProjectStats:
    """Totals for the project's owner. They contain no information about individual customers."""
    if core.owner_of(session, "project", project_id) != user.user_id and not user.is_administrator:
        raise ProblemError(404, "not_found", "The project was not found.")
    rows = session.execute(
        select(AnalyticsEvent.name, AnalyticsEvent.currency, func.count(), func.sum(AnalyticsEvent.amount_minor))
        .where(
            AnalyticsEvent.project_id == project_id,
            AnalyticsEvent.occurred_at > datetime.now(UTC) - timedelta(days=days),
        )
        .group_by(AnalyticsEvent.name, AnalyticsEvent.currency)
    ).all()
    counts: dict[str, int] = {}
    for name, _, count, _ in rows:
        counts[name] = counts.get(name, 0) + count
    return ProjectStats(
        project_id=project_id,
        days=days,
        counts=counts,
        sales_minor={c: int(total) for name, c, _, total in rows if name == "purchase" and c and total is not None},
        refunds_minor={c: int(total) for name, c, _, total in rows if name == "refund" and c and total is not None},
    )
