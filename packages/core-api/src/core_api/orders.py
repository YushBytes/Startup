"""Orders and what the payment provider says about them.

An order copies the terms at the moment it is placed. It becomes paid only when the provider says so, in a signed
message or when we ask, and for exactly the right amount. What the buyer's browser says is never believed. Money that
does not fit is recorded for a person to look at; it is never ignored.
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import OfferKind, OrderItem, OrderPaid
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine, and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core_api import catalogue, entitlements, projects, refunds, releases
from core_api.accounts import Line, Request, require_verified_email
from core_api.models import (
    ArtifactReport,
    LedgerEntry,
    Offer,
    Order,
    OrderLine,
    PaymentEvent,
    Project,
    Refund,
    Release,
    User,
)
from core_api.offers import Billing
from core_api.payments import PaymentNotice, PaymentProvider, ProviderUnavailable
from core_api.settings import CoreSettings

log = logging.getLogger(__name__)

OrderStatus = Literal["pending", "paid", "expired", "cancelled", "refunded"]
Outcome = Literal[
    "applied",
    "repeated",
    "noted",
    "too_early",
    "unknown_order",
    "wrong_checkout",
    "amount_mismatch",
    "payment_reused",
    "paid_twice",
    "account_gone",
    "refund_too_large",
]
PROBLEMS = (
    "unknown_order", "wrong_checkout", "amount_mismatch", "payment_reused", "paid_twice", "account_gone",
    "refund_too_large",
)  # fmt: skip
LATE_MONEY = timedelta(days=3)  # how long closed orders are still compared with the provider
LATE_DISPUTES = timedelta(days=180)


class OrderRequest(Request):
    offer_ids: list[UUID] = Field(min_length=1, max_length=20)
    terms_accepted: Literal[True] = Field(description="The buyer has seen and accepts the licence and price of each")

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len(set(self.offer_ids)) != len(self.offer_ids):
            raise ValueError("list each offer once")
        return self


class OrderItemView(BaseModel):
    """The terms as they were when the order was placed."""

    model_config = ConfigDict(from_attributes=True)

    order_item_id: UUID
    offer_id: UUID
    project_id: UUID
    release_id: UUID | None
    project_title: str
    offer_name: str
    version_label: str | None
    sha256: str | None
    kind: OfferKind
    billing: Billing
    amount_minor: int
    licence_code: str
    licence_version: str
    licence_text: str
    max_users: int | None
    update_months: int | None
    support: str


class OrderView(BaseModel):
    order_id: UUID
    status: OrderStatus
    currency: str
    total_minor: int
    refunded_minor: int
    created_at: datetime
    expires_at: datetime
    paid_at: datetime | None
    payment_failed_at: datetime | None = Field(description="The last failed attempt. The buyer can still try again")
    items: list[OrderItemView]


class OrderPlaced(BaseModel):
    order: OrderView
    checkout_url: str | None = Field(description="Send the buyer here to pay. null when nothing is due")


class PaymentProblem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_event_id: UUID
    provider: str
    order_id: UUID | None
    outcome: Outcome
    payment_ref: str
    amount_minor: int
    currency: str
    occurred_at: datetime
    received_at: datetime


class ProblemSolved(Request):
    note: Line = Field(min_length=3, max_length=500, description="What was done, for example the refund's reference")


# --- placing an order -------------------------------------------------------------------------------------------------


def view(session: Session, order: Order) -> OrderView:
    return _views(session, [order])[0]


def _views(session: Session, orders: Sequence[Order]) -> list[OrderView]:
    items: dict[UUID, list[OrderItemView]] = {order.order_id: [] for order in orders}
    query = select(OrderLine).where(OrderLine.order_id.in_(items)).order_by(OrderLine.order_item_id)
    for line in session.scalars(query):
        items[line.order_id].append(OrderItemView.model_validate(line))
    names = set(OrderView.model_fields) - {"items"}
    return [OrderView(**{name: getattr(o, name) for name in names}, items=items[o.order_id]) for o in orders]


UNAVAILABLE = ProblemError(404, "offer_unavailable", "One of these offers is not available.")


def _line(session: Session, buyer: UUID, project: Project, offer: Offer, commission_bps: int) -> dict[str, Any]:
    if projects.on_team(session, buyer, project):
        raise ProblemError(409, "own_project", "You already have access to your own project.")
    release: Release | None = None
    if offer.kind == "source_code":
        newest = releases.deliverable().where(Release.project_id == project.project_id)
        release = session.scalars(newest.order_by(Release.published_at.desc()).limit(1)).first()
    if offer.status != "active" or offer.kind == "hosted" or release is None:
        raise UNAVAILABLE  # hosted access cannot be delivered yet, whatever the settings say
    file = session.get_one(ArtifactReport, release.artifact_id)
    same = (
        *("offer_id", "project_id", "kind", "billing", "amount_minor", "licence_code", "licence_version"),
        *("licence_text", "max_users", "update_months", "support"),
    )
    return {name: getattr(offer, name) for name in same} | {
        "release_id": release.release_id,
        "seller_id": project.owner_id,
        "project_title": project.title,
        "offer_name": offer.name,
        "version_label": release.version_label,
        "sha256": file.sha256,
        "commission_minor": offer.amount_minor * commission_bps // 10_000,  # rounded in the seller's favour
    }


def _locked(session: Session, offer_ids: Sequence[UUID]) -> list[tuple[Project, Offer]]:
    """Offers with their projects. Until this ends, no price, scan result or decision about them can change."""
    wanted = select(Offer.project_id).where(Offer.offer_id.in_(offer_ids))
    query = catalogue.visible().where(Project.project_id.in_(wanted)).order_by(Project.project_id)
    found = {p.project_id: p for p, _ in session.execute(query.with_for_update(read=True, of=Project))}
    pairs = []
    for offer in session.scalars(select(Offer).where(Offer.offer_id.in_(offer_ids)).order_by(Offer.offer_id)):
        if project := found.get(offer.project_id):
            pairs.append((project, offer))
    owners = sorted({project.owner_id for project, _ in pairs})
    if len(pairs) != len(offer_ids) or not all(projects.active(session, owner, lock=True) for owner in owners):
        raise UNAVAILABLE
    return pairs


def place(
    session: Session, settings: CoreSettings, user: Principal, r: OrderRequest, key: str, provider: str | None
) -> Order:
    """Create the order, or return the one this key already created."""
    # One order at a time for each buyer, so that two requests cannot buy the same thing.
    session.execute(select(func.pg_advisory_xact_lock(1002, func.hashtext(str(user.user_id)))))
    known = session.scalar(select(Order).where(Order.buyer_id == user.user_id, Order.idempotency_key == key))
    if known:
        if {line.offer_id for line in refunds.lines(session, known.order_id)} != set(r.offer_ids):
            raise ProblemError(409, "idempotency_conflict", "This Idempotency-Key belongs to a different order.")
        return known
    require_verified_email(session, user.user_id)
    pairs = _locked(session, r.offer_ids)
    if not projects.active(session, user.user_id, lock=True):
        raise ProblemError(403, "account_closed", "This account cannot buy.")
    _refuse_second(session, user.user_id, r.offer_ids)
    lines = [_line(session, user.user_id, p, o, settings.commission_bps or 0) for p, o in pairs]
    currencies = {offer.currency for _, offer in pairs}
    if len(currencies) > 1:
        raise ProblemError(422, "mixed_currencies", "Order offers in different currencies separately.")
    total = sum(line["amount_minor"] for line in lines)
    if total and (provider is None or settings.commission_bps is None):
        raise ProblemError(503, "payments_unavailable", "Paid offers cannot be ordered yet.")
    order = Order(
        buyer_id=user.user_id,
        currency=currencies.pop(),
        total_minor=total,
        idempotency_key=key,
        provider=provider if total else None,
        expires_at=datetime.now(UTC) + timedelta(minutes=settings.checkout_minutes),
    )
    session.add(order)
    session.flush()
    session.add_all(OrderLine(order_id=order.order_id, **line) for line in lines)
    session.flush()
    if total == 0:
        _paid(session, order, datetime.now(UTC))
    session.refresh(order)
    return order


def _refuse_second(session: Session, buyer: UUID, offer_ids: Sequence[UUID]) -> None:
    if bought := entitlements.owns(session, buyer, offer_ids):
        raise ProblemError(409, "already_bought", f"You already bought this with order {bought}.")
    query = (
        select(Order.order_id)
        .join(OrderLine, OrderLine.order_id == Order.order_id)
        .where(Order.buyer_id == buyer, OrderLine.offer_id.in_(offer_ids))
        .where(Order.status == "pending", Order.expires_at > func.now())
    )
    if waiting := session.scalar(query.limit(1)):
        raise ProblemError(409, "order_open", f"Order {waiting} waits for payment. Pay or cancel it first.")


def open_checkout(engine: Engine, provider: PaymentProvider, order_id: UUID) -> str | None:
    """Get the address to pay at. Repeating it after a failure is safe."""
    with Session(engine) as session:
        order = session.get_one(Order, order_id)
        if order.status != "pending" or order.expires_at <= datetime.now(UTC):
            return None
        if order.checkout_url:
            return order.checkout_url
    try:
        made = provider.checkout(order_id, order.total_minor, order.currency, order.expires_at)
    except ProviderUnavailable:
        log.exception("checkout failed", extra={"order_id": order_id})
        text = "The payment provider does not answer. Nothing was charged. Repeat the request with the same key."
        raise ProblemError(503, "provider_unavailable", text, {"Retry-After": "30"}) from None
    with Session(engine) as session, session.begin():
        order = session.get_one(Order, order_id, with_for_update=True)
        order.provider_ref = made.provider_ref
        if order.status == "pending":
            order.checkout_url = made.url
            return made.url
    close_checkout(provider, order_id, made.provider_ref)  # cancelled in the meantime
    return None


def close_checkout(provider: PaymentProvider, order_id: UUID, provider_ref: str | None) -> None:
    """If this fails, `reconcile` does it later, and money that still arrives counts."""
    try:
        provider.close(order_id, provider_ref)
    except ProviderUnavailable:
        log.warning("checkout not closed yet", extra={"order_id": order_id})


def _own(session: Session, user: Principal, order_id: UUID, *, lock: bool = False) -> Order:
    order = session.get(Order, order_id, with_for_update=lock)
    if order is None or order.buyer_id != user.user_id:
        raise ProblemError(404, "not_found", "The order was not found.")
    return order


def mine(session: Session, user: Principal, page: int, page_size: int) -> list[OrderView]:
    rows = session.scalars(
        select(Order)
        .where(Order.buyer_id == user.user_id)
        .order_by(Order.created_at.desc(), Order.order_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return _views(session, rows)


def get(session: Session, user: Principal, order_id: UUID) -> OrderView:
    return view(session, _own(session, user, order_id))


def cancel(session: Session, user: Principal, order_id: UUID) -> tuple[OrderView, str | None]:
    order = _own(session, user, order_id, lock=True)
    if order.status != "pending":
        raise ProblemError(409, "invalid_transition", f"An order that is {order.status} cannot be cancelled.")
    order.status, order.checkout_url = "cancelled", None
    session.flush()
    return view(session, order), order.provider_ref


# --- what the provider says -------------------------------------------------------------------------------------------


def _paid(session: Session, order: Order, at: datetime) -> None:
    lines = refunds.lines(session, order.order_id)
    order.status, order.paid_at, order.checkout_url = "paid", at, None
    for line in lines:
        if line.amount_minor:
            session.add(
                LedgerEntry(
                    seller_id=line.seller_id,
                    order_item_id=line.order_item_id,
                    entry="sale",
                    currency=order.currency,
                    gross_minor=line.amount_minor,
                    commission_minor=line.commission_minor,
                    net_minor=line.amount_minor - line.commission_minor,
                )
            )
    entitlements.grant(session, order, lines)
    items = tuple(
        OrderItem(project_id=i.project_id, offer_kind=i.kind, amount_minor=i.amount_minor)  # type: ignore[arg-type]
        for i in lines
    )
    outbox.publish(
        session,
        "order.paid",
        OrderPaid(order_id=order.order_id, buyer_id=order.buyer_id, currency=order.currency, items=items),
    )


def _judge(session: Session, provider: str, order: Order | None, notice: PaymentNotice) -> Outcome:
    if order is None:
        return "unknown_order"
    wrong_ref = order.provider_ref and notice.provider_ref and order.provider_ref != notice.provider_ref
    if order.provider != provider or wrong_ref:
        return "wrong_checkout"
    if notice.type == "payment.failed":
        return "applied"
    if (notice.amount_minor, notice.currency) != (order.total_minor, order.currency):
        return "amount_mismatch"
    if session.scalar(select(User.status).where(User.user_id == order.buyer_id)) in ("deactivated", "erased"):
        return "repeated" if order.payment_ref == notice.payment_ref else "account_gone"
    if order.payment_ref == notice.payment_ref:
        return "repeated"  # the same payment, once in a message and once because we asked
    used = select(Order.order_id).where(Order.provider == provider, Order.payment_ref == notice.payment_ref)
    if session.scalar(used):
        return "payment_reused"
    # Someone can pay an old order after buying the same thing with a new one. They must get that money back.
    session.execute(select(func.pg_advisory_xact_lock(1002, func.hashtext(str(order.buyer_id)))))
    offers = [line.offer_id for line in refunds.lines(session, order.order_id)]
    done = order.status in ("paid", "refunded")
    return "paid_twice" if done or entitlements.owns(session, order.buyer_id, offers) else "applied"


def _judge_later(session: Session, provider: str, order: Order | None, notice: PaymentNotice) -> Outcome:
    """Refunds and disputes. They only count for the payment that paid the order."""
    if order is None:
        return "unknown_order"
    if order.provider == provider and order.payment_ref == notice.payment_ref:
        return refunds.apply(session, order, notice)
    known = select(PaymentEvent.payment_event_id).where(
        PaymentEvent.provider == provider, PaymentEvent.payment_ref == notice.payment_ref
    )
    # Money that never paid an order went back. Otherwise the message about the payment itself is still on its way.
    return "noted" if session.scalar(known.limit(1)) else "too_early"


def _seen(session: Session, provider: str, notice: PaymentNotice) -> bool:
    query = select(PaymentEvent.payment_event_id).where(
        PaymentEvent.provider == provider, PaymentEvent.provider_event_id == notice.event_id
    )
    return session.scalar(query) is not None


def process(session: Session, provider: str, notice: PaymentNotice) -> Outcome:
    """Apply one message from the provider, once. The order of arrival does not matter."""
    order = session.get(Order, notice.order_id, with_for_update=True)
    # Two messages about one payment wait for each other here, also when they name different orders.
    session.execute(select(func.pg_advisory_xact_lock(1003, func.hashtext(notice.payment_ref))))
    if _seen(session, provider, notice):
        return "repeated"
    judge = _judge if notice.type.startswith("payment.") else _judge_later
    outcome = judge(session, provider, order, notice)
    if outcome == "too_early":
        return outcome  # not stored, so that it counts when it comes again
    if outcome in PROBLEMS:
        reported = select(PaymentEvent.payment_event_id).where(
            PaymentEvent.provider == provider,
            PaymentEvent.payment_ref == notice.payment_ref,
            PaymentEvent.outcome == outcome,
            PaymentEvent.event_type == notice.type,
            PaymentEvent.amount_minor == notice.amount_minor,
        )
        if session.scalar(reported.limit(1)):
            outcome = "repeated"
    is_new = session.scalar(
        insert(PaymentEvent)
        .values(
            provider=provider,
            provider_event_id=notice.event_id,
            event_type=notice.type,
            order_id=order.order_id if order else None,
            payment_ref=notice.payment_ref,
            amount_minor=notice.amount_minor,
            currency=notice.currency,
            occurred_at=notice.occurred_at,
            outcome=outcome,
        )
        .on_conflict_do_nothing(index_elements=["provider", "provider_event_id"])
        .returning(PaymentEvent.payment_event_id)
    )
    if is_new is None:
        return "repeated"
    if outcome in PROBLEMS:
        # Answering with an error would only make the provider repeat it. A person has to look at the money.
        log.error("payment needs attention", extra={"outcome": outcome, "payment_event_id": is_new})
    if outcome != "applied" or order is None or not notice.type.startswith("payment."):
        return outcome
    if notice.type == "payment.failed":
        if order.status == "pending":
            order.payment_failed_at = notice.occurred_at
        return outcome
    # Also when the order was cancelled or had expired: the money is here, and the terms were fixed when it was placed.
    order.payment_ref, order.provider_ref = notice.payment_ref, order.provider_ref or notice.provider_ref
    _paid(session, order, datetime.now(UTC))
    session.flush()
    return outcome


def reconcile(engine: Engine, provider: PaymentProvider, *, older_than: timedelta = timedelta(minutes=10)) -> int:
    """Ask the provider about orders whose message may have been lost, and end those that nobody paid.

    Returns how many could not be checked. Each order has its own short transaction, and none is open while we wait for
    the provider.
    """
    now, failures = datetime.now(UTC), 0
    late = and_(
        Order.status.in_(("cancelled", "expired")),
        Order.expires_at > now - LATE_MONEY,
        or_(Order.checked_at.is_(None), Order.checked_at < now - timedelta(hours=1)),
    )
    # Refunds and disputes can arrive for months, so paid orders are compared once a day.
    paid = and_(
        Order.status == "paid",
        Order.paid_at > now - LATE_DISPUTES,
        func.coalesce(Order.checked_at, Order.paid_at) < now - timedelta(days=1),
    )
    approved = select(Refund.order_id).where(Refund.status == "approved")
    query = (
        select(Order.order_id, Order.provider_ref, Order.status, Order.expires_at)
        .where(Order.provider == provider.name, Order.created_at < now - older_than)
        .where(or_(Order.status == "pending", late, paid, Order.order_id.in_(approved)))
        .order_by(func.coalesce(Order.checked_at, Order.created_at))
        .limit(200)
    )
    with Session(engine) as session:
        rows = session.execute(query).all()
    for order_id, ref, status, expires_at in rows:
        if failures == 5:
            break  # it is down: try again at the next run
        ends = status == "pending" and expires_at <= now
        try:
            if ends or status in ("cancelled", "expired"):
                provider.close(order_id, ref)  # first, so that nobody pays between the question and our answer
            with Session(engine) as session:
                unsent = session.scalars(
                    select(Refund.refund_id).where(Refund.order_id == order_id, Refund.status == "approved")
                ).all()
            for refund_id in unsent:
                refunds.send(engine, provider, refund_id)
            notices = provider.history(order_id, ref)
        except ProviderUnavailable:
            log.warning("order not checked", extra={"order_id": order_id})
            failures += 1
            notices, ends = [], False
        with Session(engine) as session, session.begin():
            for notice in sorted(notices, key=lambda n: n.occurred_at):
                process(session, provider.name, notice)
            order = session.get_one(Order, order_id, with_for_update=True)
            order.checked_at = now
            if ends and order.status == "pending":
                order.status, order.checkout_url = "expired", None
    return failures


# --- administration ---------------------------------------------------------------------------------------------------


def problems(session: Session, page: int, page_size: int) -> list[PaymentProblem]:
    rows = session.scalars(
        select(PaymentEvent)
        .where(PaymentEvent.outcome.in_(PROBLEMS), PaymentEvent.solved_at.is_(None))
        .order_by(PaymentEvent.received_at, PaymentEvent.payment_event_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return [PaymentProblem.model_validate(row) for row in rows]


def solve(session: Session, admin: Principal, payment_event_id: UUID, r: ProblemSolved) -> None:
    """Record what a person did about it at the provider. This moves no money and changes no order."""
    found = session.get(PaymentEvent, payment_event_id, with_for_update=True)
    if found is None or found.outcome not in PROBLEMS:
        raise ProblemError(404, "not_found", "The payment problem was not found.")
    if found.solved_at:
        raise ProblemError(409, "already_solved", "Someone has already dealt with this.")
    found.solved_at = datetime.now(UTC)
    audit.record(
        session,
        audit.Action.ADMIN_OVERRIDE,
        actor=admin.user_id,
        target_type="payment",
        target_id=payment_event_id,
        reason=r.note,
        details={"problem": found.outcome, "order_id": found.order_id},
    )
