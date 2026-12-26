"""What customers can get, for which price and under which licence. Nothing is sold here yet.

An offer is reviewed with a submission. From then on its terms never change, so an order can point to them. A new price
is a new offer with the same reviewed terms.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal, Self
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import OfferKind
from platform_ops.ports import Principal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from core_api import lifecycle, projects, releases
from core_api.accounts import Line, Link, Request, Text
from core_api.licences import CUSTOM, LICENCES
from core_api.models import Offer, Release, Submission
from core_api.settings import CoreSettings

OfferStatus = Literal["draft", "active", "retired"]
Billing = Literal["once", "monthly", "yearly"]
MAX_OFFERS = 20  # drafts and active ones, for each project
SMALLEST_PRICE = 50  # payment providers refuse smaller amounts


class Price(Request):
    amount_minor: int = Field(ge=0, le=100_000_000, description="In paise, cents and so on. 0: free")
    currency: str = Field(pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def _payable(self) -> Self:
        if 0 < self.amount_minor < SMALLEST_PRICE:
            raise ValueError(f"amount_minor must be 0 or at least {SMALLEST_PRICE}")
        return self


class OfferRequest(Price):
    kind: OfferKind
    name: Line = Field(min_length=3, max_length=100)
    billing: Billing = "once"
    licence_code: str = Field(description='One of GET /licences, or "custom" for your own terms')
    licence_version: Line = Field(default="", max_length=50, description="Only for custom terms")
    licence_text: Text = Field(default="", max_length=50_000, description="Only for custom terms")
    max_users: int | None = Field(default=None, ge=1, le=100_000, description="null: no limit. Only for custom terms")
    update_months: int | None = Field(
        default=0, ge=0, le=120, description="Later versions the buyer also gets. 0: none, null: all"
    )
    support: Text = Field(default="", max_length=2000, description="What help the buyer can expect. Empty: none")
    hosted_url: Link | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.licence_code == CUSTOM:
            if not self.licence_version or len(self.licence_text) < 50:
                raise ValueError("custom terms need licence_version and the full licence_text")
        elif self.licence_code not in LICENCES:
            raise ValueError("licence_code is not one of GET /licences")
        elif self.licence_version or self.licence_text or self.max_users:
            raise ValueError("a standard licence has fixed terms, so leave its version, text and max_users out")
        if self.kind == "source_code" and (self.billing != "once" or self.hosted_url):
            raise ValueError("source code is paid once and has no hosted_url")
        if self.kind == "hosted" and self.hosted_url is None:
            raise ValueError("a hosted offer needs hosted_url")
        return self


class PublicOffer(BaseModel):
    """The terms a customer agrees to."""

    model_config = ConfigDict(from_attributes=True)

    offer_id: UUID
    kind: OfferKind
    name: str
    amount_minor: int
    currency: str
    billing: Billing
    licence_code: str
    licence_version: str
    licence_text: str
    max_users: int | None
    update_months: int | None
    support: str


class OfferView(PublicOffer):
    project_id: UUID
    status: OfferStatus
    hosted_url: str | None
    created_at: datetime
    activated_at: datetime | None
    retired_at: datetime | None


def _check_currency(settings: CoreSettings, currency: str) -> None:
    if currency not in settings.offer_currencies:
        known = ", ".join(sorted(settings.offer_currencies))
        raise ProblemError(422, "currency_not_supported", f"Prices can be in {known}.")


def _check_room(session: Session, project_id: UUID) -> None:
    query = select(func.count()).where(Offer.project_id == project_id, Offer.status != "retired")
    if (session.scalar(query) or 0) >= MAX_OFFERS:
        raise ProblemError(409, "too_many_offers", f"A project has at most {MAX_OFFERS} offers. Retire one first.")


def _get(session: Session, project_id: UUID, offer_id: UUID) -> Offer:
    offer = session.get(Offer, offer_id, populate_existing=True)
    if offer is None or offer.project_id != project_id:
        raise ProblemError(404, "not_found", "The offer was not found.")
    return offer


def _refuse_in_review(session: Session, offer: Offer) -> None:
    submission = lifecycle.open_submission(session, offer.project_id)
    if submission and str(offer.offer_id) in {o["offer_id"] for o in submission.offers}:
        raise ProblemError(409, "in_review", "This is with a reviewer. Withdraw the submission to change it.")


def _terms(r: OfferRequest) -> dict[str, Any]:
    return r.model_dump() | {"hosted_url": str(r.hosted_url) if r.hosted_url else None}


def _saved(session: Session, offer: Offer) -> OfferView:
    session.add(offer)
    session.flush()
    session.refresh(offer)
    return OfferView.model_validate(offer)


def create(session: Session, settings: CoreSettings, user: Principal, project_id: UUID, r: OfferRequest) -> OfferView:
    projects.load(session, user.user_id, project_id, "own", lock=True)
    _check_currency(settings, r.currency)
    _check_room(session, project_id)
    return _saved(session, Offer(project_id=project_id, **_terms(r)))


def replace(
    session: Session, settings: CoreSettings, user: Principal, project_id: UUID, offer_id: UUID, r: OfferRequest
) -> OfferView:
    projects.load(session, user.user_id, project_id, "own", lock=True)
    offer = _get(session, project_id, offer_id)
    if offer.status != "draft":
        raise ProblemError(409, "offer_fixed", "The terms of a reviewed offer do not change. Make a new one.")
    _refuse_in_review(session, offer)
    _check_currency(settings, r.currency)
    for name, value in _terms(r).items():
        setattr(offer, name, value)
    return _saved(session, offer)


def reprice(
    session: Session, settings: CoreSettings, user: Principal, project_id: UUID, offer_id: UUID, r: Price
) -> OfferView:
    """The same reviewed terms for another price. The old offer ends."""
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    offer = _get(session, project_id, offer_id)
    if offer.status != "active":
        raise ProblemError(409, "invalid_transition", f"This offer is {offer.status}.")
    _check_currency(settings, r.currency)
    same = {name: getattr(offer, name) for name in OfferRequest.model_fields}
    now = datetime.now(UTC)
    offer.status, offer.retired_at = "retired", now
    values = same | r.model_dump()
    new = Offer(project_id=project_id, status="active", activated_at=now, replaces_offer_id=offer_id, **values)
    lifecycle.changed(session, project)
    return _saved(session, new)


def retire(session: Session, user: Principal, project_id: UUID, offer_id: UUID) -> OfferView:
    """End an offer. Customers keep what they have."""
    project, _ = projects.load(session, user.user_id, project_id, "own", lock=True)
    offer = _get(session, project_id, offer_id)
    if offer.status == "retired":
        raise ProblemError(409, "invalid_transition", "This offer has ended.")
    _refuse_in_review(session, offer)
    offer.status, offer.retired_at = "retired", datetime.now(UTC)
    lifecycle.changed(session, project)
    return _saved(session, offer)


def of_project(session: Session, user: Principal, project_id: UUID) -> list[OfferView]:
    projects.load(session, user.user_id, project_id, "view")
    query = select(Offer).where(Offer.project_id == project_id).order_by(Offer.created_at.desc(), Offer.offer_id)
    return [OfferView.model_validate(o) for o in session.scalars(query.limit(200))]


# --- with a submission ------------------------------------------------------------------------------------------------


def for_review(session: Session, settings: CoreSettings, project_id: UUID, ids: Iterable[UUID]) -> list[Offer]:
    found = [_get(session, project_id, offer_id) for offer_id in dict.fromkeys(ids)]
    for offer in found:
        if offer.status != "draft":
            raise ProblemError(409, "offer_fixed", f"The offer {offer.name} is already {offer.status}.")
        if offer.kind == "hosted" and not settings.hosted_offers:
            raise ProblemError(409, "hosted_not_available", "Hosted offers cannot be published yet.")
    return found


def snapshot(offer: Offer) -> dict[str, Any]:
    return OfferView.model_validate(offer).model_dump(mode="json", exclude={"status", "activated_at", "retired_at"})


def activate(session: Session, submission: Submission) -> None:
    for found in submission.offers:
        offer = session.get_one(Offer, UUID(found["offer_id"]))
        offer.status, offer.activated_at = "active", datetime.now(UTC)


# --- for everyone -----------------------------------------------------------------------------------------------------


def available() -> ColumnElement[bool]:
    """Offers a customer could take now. Source code needs a version whose file still passes its scan."""
    file = releases.deliverable().where(Release.project_id == Offer.project_id).exists()
    return (Offer.status == "active") & ((Offer.kind == "hosted") | file)


def public(session: Session, project_id: UUID) -> list[PublicOffer]:
    return public_by_project(session, [project_id]).get(project_id, [])


def public_by_project(session: Session, project_ids: Iterable[UUID]) -> dict[UUID, list[PublicOffer]]:
    query = select(Offer).where(Offer.project_id.in_(project_ids), available())
    found: dict[UUID, list[PublicOffer]] = {}
    for offer in session.scalars(query.order_by(Offer.amount_minor, Offer.offer_id)):
        found.setdefault(offer.project_id, []).append(PublicOffer.model_validate(offer))
    return found
