"""Money that goes back or on: refunds, disputes, and what sellers are owed.

We ask the provider to refund and record it only once the provider confirms. Every change adds ledger entries; none is
ever rewritten.
"""

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from common_utils.logs import describe_exception
from common_utils.web import ProblemError
from event_contracts.payloads import OrderDisputed, OrderItem, OrderRefunded
from platform_ops import audit, outbox
from platform_ops.ports import Principal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from core_api import entitlements
from core_api.accounts import Line, Request
from core_api.models import (
    Dispute,
    Download,
    Entitlement,
    LedgerEntry,
    Order,
    OrderLine,
    Payout,
    Refund,
    RefundItem,
)
from core_api.payments import PaymentNotice, PaymentProvider, ProviderRefused, ProviderUnavailable

log = logging.getLogger(__name__)

RefundStatus = Literal["requested", "approved", "rejected", "failed", "completed"]
Applied = Literal["applied", "repeated", "amount_mismatch", "refund_too_large", "noted"]


class RefundRequest(Request):
    reason: str = Field(min_length=3, max_length=2000)
    order_item_ids: list[UUID] = Field(default=[], max_length=20, description="Empty: everything that is left")


class ItemAmount(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_item_id: UUID
    amount_minor: int = Field(gt=0, le=100_000_000)


class _Amounts(Request):
    items: list[ItemAmount] = Field(default=[], max_length=20, description="Empty: everything asked for or left")

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len({item.order_item_id for item in self.items}) != len(self.items):
            raise ValueError("list each item once")
        return self


class RefundDecision(_Amounts):
    approve: bool
    answer: str = Field(min_length=3, max_length=2000, description="The buyer reads this")


class DirectRefund(_Amounts):
    answer: str = Field(min_length=3, max_length=2000, description="The buyer reads this")
    refunded_minor: int = Field(ge=0, description="What the order shows as refunded now, so that nothing goes twice")


class RefundView(BaseModel):
    refund_id: UUID
    order_id: UUID
    kind: Literal["refund", "chargeback"]
    status: RefundStatus
    reason: str
    answer: str
    currency: str
    amount_minor: int
    items: list[ItemAmount]
    created_at: datetime
    completed_at: datetime | None


class AdminRefundView(RefundView):
    buyer_id: UUID
    downloads: int = Field(description="How often the buyer got a file of this order. A refund does not take it back")


class DisputeView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    dispute_id: UUID
    order_id: UUID
    provider_ref: str
    amount_minor: int
    status: Literal["open", "won", "lost"]
    opened_at: datetime


class Earnings(BaseModel):
    currency: str
    sales_minor: int = Field(description="What buyers paid")
    refunds_minor: int = Field(description="What went back to buyers")
    commission_minor: int = Field(description="Our share of what is left")
    paid_out_minor: int
    owed_minor: int = Field(description="Below 0 after a refund of something already paid out. Promises no payout date")


class Balance(BaseModel):
    seller_id: UUID
    currency: str
    owed_minor: int


class PayoutRequest(Request):
    seller_id: UUID
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    amount_minor: int = Field(gt=0, description="Must be exactly what is owed now")
    reference: Line = Field(min_length=3, max_length=200, description="The provider's ID for the transfer")
    paid_at: AwareDatetime


class PayoutView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payout_id: UUID
    currency: str
    amount_minor: int
    reference: str
    paid_at: datetime


# --- amounts ----------------------------------------------------------------------------------------------------------


def lines(session: Session, order_id: UUID) -> Sequence[OrderLine]:
    query = select(OrderLine).where(OrderLine.order_id == order_id).order_by(OrderLine.order_item_id)
    return session.scalars(query).all()


def _left(session: Session, order_id: UUID) -> dict[UUID, int]:
    """What was paid for each item and has not gone back."""
    gone = {
        item: int(total)
        for item, total in session.execute(
            select(RefundItem.order_item_id, func.sum(RefundItem.amount_minor))
            .join(Refund, Refund.refund_id == RefundItem.refund_id)
            .where(Refund.order_id == order_id, Refund.status == "completed")
            .group_by(RefundItem.order_item_id)
        )
    }
    return {
        line.order_item_id: line.amount_minor - gone.get(line.order_item_id, 0) for line in lines(session, order_id)
    }


def _share(left: Mapping[UUID, int], amount: int) -> dict[UUID, int]:
    """Spread an amount that names no item over what is left, by size. `amount` must not be more than that."""
    total, shares, spread = sum(left.values()), {}, 0
    for item, rest in left.items():
        # Rounding each running total down hands out exactly `amount`, and never more than an item has left.
        before, spread = spread, spread + rest
        shares[item] = amount * spread // total - amount * before // total if total else 0
    return {item: share for item, share in shares.items() if share}


def _event_items(session: Session, order: Order, amounts: Mapping[UUID, int]) -> tuple[OrderItem, ...]:
    return tuple(
        OrderItem(project_id=i.project_id, offer_kind=i.kind, amount_minor=amounts.get(i.order_item_id, 0))  # type: ignore[arg-type]
        for i in lines(session, order.order_id)
        if i.order_item_id in amounts or not amounts
    )


# --- asking for a refund and deciding ---------------------------------------------------------------------------------


def _refundable(session: Session, order_id: UUID) -> Order:
    order = session.get(Order, order_id, with_for_update=True)
    if order is None:
        raise ProblemError(404, "not_found", "The order was not found.")
    if order.status != "paid" or order.total_minor == 0:
        raise ProblemError(409, "nothing_to_refund", "There is nothing to refund on this order.")
    if session.scalar(select(Dispute.dispute_id).where(Dispute.order_id == order_id, Dispute.status == "open")):
        raise ProblemError(409, "disputed", "The buyer's bank is deciding about this order. Wait for the result.")
    return order


def _open(session: Session, order_id: UUID) -> None:
    waiting = select(Refund.refund_id).where(Refund.order_id == order_id, Refund.status.in_(("requested", "approved")))
    if session.scalar(waiting):
        raise ProblemError(409, "refund_open", "This order already has a refund that is not finished.")


def _amounts(session: Session, order: Order, wanted: Mapping[UUID, int]) -> dict[UUID, int]:
    left = _left(session, order.order_id)
    if any(amount > left.get(item, 0) for item, amount in wanted.items()):
        raise ProblemError(422, "refund_too_large", "This is more than is left of one of the items.")
    return dict(wanted) or {item: rest for item, rest in left.items() if rest}


def _set_items(session: Session, refund: Refund, amounts: Mapping[UUID, int]) -> None:
    for old in session.scalars(select(RefundItem).where(RefundItem.refund_id == refund.refund_id)):
        session.delete(old)
    session.flush()
    session.add_all(RefundItem(refund_id=refund.refund_id, order_item_id=i, amount_minor=a) for i, a in amounts.items())
    refund.amount_minor = sum(amounts.values())
    session.flush()


def request(session: Session, user: Principal, order_id: UUID, r: RefundRequest) -> RefundView:
    owner = session.scalar(select(Order.buyer_id).where(Order.order_id == order_id))
    if owner != user.user_id:
        raise ProblemError(404, "not_found", "The order was not found.")
    order = _refundable(session, order_id)
    _open(session, order_id)
    left = _left(session, order_id)
    items = r.order_item_ids or [item for item, rest in left.items() if rest]
    amounts = {item: left.get(item, 0) for item in items}
    if not all(amounts.values()):
        raise ProblemError(409, "nothing_to_refund", "One of these items is free, refunded or not part of the order.")
    refund = Refund(order_id=order_id, requested_by=user.user_id, reason=r.reason, amount_minor=1)
    session.add(refund)
    session.flush()
    _set_items(session, refund, amounts)
    return view(session, refund, order.currency)


def decide(session: Session, admin: Principal, refund_id: UUID, r: RefundDecision, provider: str | None) -> RefundView:
    order_id = session.scalar(select(Refund.order_id).where(Refund.refund_id == refund_id))
    if order_id is None:
        raise ProblemError(404, "not_found", "The refund was not found.")
    # The order first, like every other change to it.
    order = session.get_one(Order, order_id, with_for_update=True)
    refund = session.get_one(Refund, refund_id, with_for_update=True)
    if refund.status != "requested":
        raise ProblemError(409, "invalid_transition", f"This refund is already {refund.status}.")
    _not_own(session, admin, order)
    if r.approve:
        _refundable(session, order_id)
        _can_send(order, provider)
        asked = {
            i.order_item_id: i.amount_minor
            for i in session.scalars(select(RefundItem).where(RefundItem.refund_id == refund_id))
        }
        _set_items(session, refund, _amounts(session, order, _wanted(r) or asked))
    refund.status, refund.answer = "approved" if r.approve else "rejected", r.answer
    _decided(session, admin, refund)
    return view(session, refund, order.currency)


def start(session: Session, admin: Principal, order_id: UUID, r: DirectRefund, provider: str | None) -> RefundView:
    """A refund that no buyer asked for."""
    order = _refundable(session, order_id)
    _not_own(session, admin, order)
    _can_send(order, provider)
    if order.refunded_minor != r.refunded_minor:
        raise ProblemError(409, "amount_changed", "Something was refunded in the meantime. Look at the order again.")
    _open(session, order_id)
    refund = Refund(order_id=order_id, status="approved", answer=r.answer, amount_minor=1)
    session.add(refund)
    session.flush()
    _set_items(session, refund, _amounts(session, order, _wanted(r)))
    _decided(session, admin, refund)
    return view(session, refund, order.currency)


def _wanted(r: _Amounts) -> dict[UUID, int]:
    return {item.order_item_id: item.amount_minor for item in r.items}


def _not_own(session: Session, admin: Principal, order: Order) -> None:
    sellers = {line.seller_id for line in lines(session, order.order_id)}
    if admin.user_id in {order.buyer_id, *sellers}:
        raise ProblemError(403, "own_order", "Someone else has to decide about your own purchases and sales.")


def _can_send(order: Order, provider: str | None) -> None:
    if provider is None or order.provider != provider:
        raise ProblemError(503, "payments_unavailable", "The provider of this payment is not connected.")


def _decided(session: Session, admin: Principal, refund: Refund) -> None:
    refund.decided_by, refund.decided_at = admin.user_id, datetime.now(UTC)
    audit.record(
        session,
        audit.Action.ADMIN_OVERRIDE,
        actor=admin.user_id,
        target_type="refund",
        target_id=refund.refund_id,
        reason=refund.answer,
        details={"status": refund.status, "amount_minor": refund.amount_minor, "order_id": refund.order_id},
    )


def send(engine: Engine, provider: PaymentProvider, refund_id: UUID) -> None:
    """Ask the provider to pay an approved refund. Repeating it is safe; `orders.reconcile` does so until it is done."""
    with Session(engine) as session:
        refund = session.get_one(Refund, refund_id)
        order = session.get_one(Order, refund.order_id)
        if refund.status != "approved" or order.payment_ref is None:
            return
    try:
        provider.refund(refund_id, order.payment_ref, refund.amount_minor, order.currency)
    except ProviderUnavailable:
        log.warning("refund not sent yet", extra={"refund_id": refund_id})
    except ProviderRefused as error:
        log.error("refund needs attention", extra={"refund_id": refund_id, "refused": describe_exception(error)})
        with Session(engine) as session, session.begin():
            session.get_one(Order, order.order_id, with_for_update=True)
            refund = session.get_one(Refund, refund_id)
            if refund.status == "approved":
                refund.status = "failed"


# --- what the provider says -------------------------------------------------------------------------------------------


def apply(session: Session, order: Order, notice: PaymentNotice) -> Applied:
    """The order is locked, and the message is about the payment that paid it."""
    if notice.currency != order.currency:
        return "amount_mismatch"
    if notice.type.startswith("dispute."):
        return _dispute(session, order, notice)
    refund = _find(session, order, notice)
    if notice.type == "refund.failed":
        if refund is None or refund.status != "approved":
            return "noted"
        refund.status, refund.provider_ref = "failed", notice.reference
        log.error("refund needs attention", extra={"refund_id": refund.refund_id})
        return "applied"
    if refund is None:  # made at the provider, for example in its dashboard
        return _take_back(session, order, notice, "refund")
    if refund.status == "completed":
        return "repeated"
    if refund.amount_minor != notice.amount_minor:
        return "amount_mismatch"
    items = session.scalars(select(RefundItem).where(RefundItem.refund_id == refund.refund_id))
    amounts, left = {i.order_item_id: i.amount_minor for i in items}, _left(session, order.order_id)
    if any(amount > left[item] for item, amount in amounts.items()):
        return "refund_too_large"
    refund.provider_ref = notice.reference
    _complete(session, order, refund, amounts)
    return "applied"


def _find(session: Session, order: Order, notice: PaymentNotice) -> Refund | None:
    of_order = select(Refund).where(Refund.order_id == order.order_id)
    found = session.scalar(of_order.where(Refund.provider_ref == notice.reference, Refund.kind == "refund"))
    if found is None and notice.refund_id:
        found = session.scalar(of_order.where(Refund.refund_id == notice.refund_id))
    return found


def _take_back(session: Session, order: Order, notice: PaymentNotice, kind: Literal["refund", "chargeback"]) -> Applied:
    left = _left(session, order.order_id)
    if notice.amount_minor > sum(left.values()) or notice.amount_minor == 0:
        return "refund_too_large"
    refund = Refund(
        order_id=order.order_id,
        kind=kind,
        status="completed",
        amount_minor=notice.amount_minor,
        provider_ref=notice.reference,
    )
    # An open request of the buyer stays for a person to answer. It cannot take back more than is left.
    amounts = _share(left, notice.amount_minor)
    session.add(refund)
    session.flush()
    _set_items(session, refund, amounts)
    _complete(session, order, refund, amounts)
    return "applied"


def _complete(session: Session, order: Order, refund: Refund, amounts: Mapping[UUID, int]) -> None:
    refund.status, refund.completed_at = "completed", datetime.now(UTC)
    session.flush()
    left = _left(session, order.order_id)
    for line in lines(session, order.order_id):
        amount = amounts.get(line.order_item_id, 0)
        if not amount:
            continue
        # From running totals, so that parts which add up to the whole give back the whole commission.
        now = line.amount_minor - left[line.order_item_id]
        commission = (
            line.commission_minor * now // line.amount_minor
            - line.commission_minor * (now - amount) // line.amount_minor
        )
        session.add(
            LedgerEntry(
                seller_id=line.seller_id,
                order_item_id=line.order_item_id,
                refund_id=refund.refund_id,
                entry="refund",
                currency=order.currency,
                gross_minor=-amount,
                commission_minor=-commission,
                net_minor=commission - amount,
            )
        )
        if left[line.order_item_id] == 0:
            entitlements.revoke(session, line.order_item_id, refund.decided_by or "system", refund.kind)
    order.refunded_minor += sum(amounts.values())
    if order.refunded_minor == order.total_minor:
        order.status = "refunded"
    outbox.publish(
        session,
        "order.refunded",
        OrderRefunded(
            order_id=order.order_id,
            buyer_id=order.buyer_id,
            currency=order.currency,
            items=_event_items(session, order, amounts),
            refund_id=refund.refund_id,
        ),
    )


def _dispute(session: Session, order: Order, notice: PaymentNotice) -> Applied:
    status = notice.type.removeprefix("dispute.").replace("opened", "open")
    query = select(Dispute).where(Dispute.order_id == order.order_id, Dispute.provider_ref == notice.reference)
    dispute = session.scalar(query)
    if dispute and (dispute.status == status or dispute.status == "lost" or status == "open"):
        return "repeated"  # or an old message that arrived late
    if dispute is None:
        dispute = Dispute(
            order_id=order.order_id, provider_ref=notice.reference, amount_minor=notice.amount_minor, status=status
        )
        dispute.opened_at = notice.occurred_at
        session.add(dispute)
        session.flush()
        left = _left(session, order.order_id)
        payload = OrderDisputed(
            order_id=order.order_id,
            buyer_id=order.buyer_id,
            currency=order.currency,
            items=_event_items(session, order, _share(left, min(notice.amount_minor, sum(left.values())))),
            dispute_id=dispute.dispute_id,
        )
        outbox.publish(session, "order.disputed", payload)
    dispute.status = status
    if status != "open":
        dispute.closed_at = notice.occurred_at
    session.flush()
    return _take_back(session, order, notice, "chargeback") if status == "lost" else "applied"


# --- reading ----------------------------------------------------------------------------------------------------------


def view(session: Session, refund: Refund, currency: str) -> RefundView:
    session.flush()
    session.refresh(refund)
    return _views(session, [(refund, currency)])[0]


def _views(session: Session, refunds: Sequence[tuple[Refund, str]]) -> list[RefundView]:
    items: dict[UUID, list[ItemAmount]] = {refund.refund_id: [] for refund, _ in refunds}
    for item in session.scalars(select(RefundItem).where(RefundItem.refund_id.in_(items))):
        items[item.refund_id].append(ItemAmount.model_validate(item))
    names = set(RefundView.model_fields) - {"items", "currency"}
    return [
        RefundView(**{name: getattr(r, name) for name in names}, currency=currency, items=items[r.refund_id])
        for r, currency in refunds
    ]


def of_order(session: Session, user: Principal, order_id: UUID) -> list[RefundView]:
    order = session.get(Order, order_id)
    if order is None or order.buyer_id != user.user_id:
        raise ProblemError(404, "not_found", "The order was not found.")
    query = select(Refund).where(Refund.order_id == order_id).order_by(Refund.created_at)
    return _views(session, [(refund, order.currency) for refund in session.scalars(query)])


def listed(session: Session, status: RefundStatus, page: int, page_size: int) -> list[AdminRefundView]:
    downloads = (
        select(func.count())
        .select_from(Download)
        .join(Entitlement, Entitlement.entitlement_id == Download.entitlement_id)
        .join(OrderLine, OrderLine.order_item_id == Entitlement.order_item_id)
        .where(OrderLine.order_id == Order.order_id)
        .correlate(Order)
        .scalar_subquery()
    )
    rows = session.execute(
        select(Refund, Order, downloads)
        .join(Order, Order.order_id == Refund.order_id)
        .where(Refund.status == status)
        .order_by(Refund.created_at, Refund.refund_id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    views = _views(session, [(refund, order.currency) for refund, order, _ in rows])
    return [
        AdminRefundView(**shown.model_dump(), buyer_id=order.buyer_id, downloads=count)
        for shown, (_, order, count) in zip(views, rows, strict=True)
    ]


def disputes(session: Session, page: int, page_size: int) -> list[DisputeView]:
    query = select(Dispute).where(Dispute.status == "open").order_by(Dispute.opened_at, Dispute.dispute_id)
    rows = session.scalars(query.limit(page_size).offset((page - 1) * page_size))
    return [DisputeView.model_validate(row) for row in rows]


# --- sellers ----------------------------------------------------------------------------------------------------------


def earnings(session: Session, seller_id: UUID) -> list[Earnings]:
    def total(column: str, *entries: str) -> int:
        return sum(row[column] for (_, entry), row in found.items() if _ == currency and entry in entries)

    query = (
        select(
            LedgerEntry.currency,
            LedgerEntry.entry,
            func.sum(LedgerEntry.gross_minor),
            func.sum(LedgerEntry.commission_minor),
            func.sum(LedgerEntry.net_minor),
        )
        .where(LedgerEntry.seller_id == seller_id)
        .group_by(LedgerEntry.currency, LedgerEntry.entry)
    )
    found = {
        (c, entry): {"gross": int(g), "commission": int(k), "net": int(n)}
        for c, entry, g, k, n in session.execute(query)
    }
    result = []
    for currency in sorted({c for c, _ in found}):
        result.append(
            Earnings(
                currency=currency,
                sales_minor=total("gross", "sale"),
                refunds_minor=-total("gross", "refund"),
                commission_minor=total("commission", "sale", "refund"),
                paid_out_minor=-total("net", "payout"),
                owed_minor=total("net", "sale", "refund", "payout"),
            )
        )
    return result


def balances(session: Session, page: int, page_size: int) -> list[Balance]:
    owed = func.sum(LedgerEntry.net_minor)
    query = (
        select(LedgerEntry.seller_id, LedgerEntry.currency, owed)
        .group_by(LedgerEntry.seller_id, LedgerEntry.currency)
        .having(owed != 0)
        .order_by(LedgerEntry.seller_id, LedgerEntry.currency)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return [Balance(seller_id=s, currency=c, owed_minor=int(n)) for s, c, n in session.execute(query)]


def record_payout(session: Session, admin: Principal, r: PayoutRequest) -> PayoutView:
    """Note a transfer that was made at the provider. This moves no money."""
    if r.seller_id == admin.user_id:
        raise ProblemError(403, "own_payout", "Someone else has to record payments to you.")
    session.execute(select(func.pg_advisory_xact_lock(1004, func.hashtext(str(r.seller_id)))))
    if session.scalar(select(Payout.payout_id).where(Payout.reference == r.reference)):
        raise ProblemError(409, "already_recorded", "A payout with this reference is already recorded.")
    query = select(func.sum(LedgerEntry.net_minor)).where(
        LedgerEntry.seller_id == r.seller_id, LedgerEntry.currency == r.currency
    )
    owed = int(session.scalar(query) or 0)
    if owed != r.amount_minor:
        raise ProblemError(409, "balance_changed", f"{owed} is owed now, not {r.amount_minor}.")
    payout = Payout(**r.model_dump(), recorded_by=admin.user_id)
    session.add(payout)
    session.flush()
    session.add(
        LedgerEntry(
            seller_id=r.seller_id,
            payout_id=payout.payout_id,
            entry="payout",
            currency=r.currency,
            gross_minor=0,
            commission_minor=0,
            net_minor=-r.amount_minor,
        )
    )
    audit.record(
        session,
        audit.Action.PAYOUT_CHANGED,
        actor=admin.user_id,
        target_type="user",
        target_id=r.seller_id,
        details={"payout_id": payout.payout_id, "amount_minor": r.amount_minor, "currency": r.currency},
    )
    return PayoutView.model_validate(payout)


def payouts(session: Session, seller_id: UUID, page: int, page_size: int) -> list[PayoutView]:
    query = select(Payout).where(Payout.seller_id == seller_id).order_by(Payout.paid_at.desc(), Payout.payout_id)
    rows = session.scalars(query.limit(page_size).offset((page - 1) * page_size))
    return [PayoutView.model_validate(row) for row in rows]
