"""The boundary to the payment provider. **No real provider is connected.**

The founders have not chosen one. An adapter is one class with these methods, returned by `load`. The provider holds
card details and moves money; we keep only its references. See docs/p1/orders.md for what an adapter must prove.
"""

import hashlib
import hmac
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, Protocol, Self
from uuid import UUID, uuid4

from common_utils.web import ProblemError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from core_api.settings import CoreSettings


class ProviderUnavailable(Exception):
    """The provider did not answer, or not clearly. Nothing is known about the payment, so ask again later."""


class ProviderRefused(Exception):
    """The provider will not make this refund. Asking again does not help."""


NoticeType = Literal[
    "payment.succeeded", "payment.failed", "refund.succeeded", "refund.failed",
    "dispute.opened", "dispute.won", "dispute.lost",
]  # fmt: skip


class Checkout(BaseModel):
    provider_ref: str = Field(min_length=1, max_length=200)
    url: str


class PaymentNotice(BaseModel):
    """What the provider says about a payment, in our terms."""

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(min_length=1, max_length=200, description="The same whenever this message is repeated")
    type: NoticeType
    order_id: UUID = Field(description="Our order ID, which we gave the provider at the checkout")
    provider_ref: str | None = Field(default=None, max_length=200)
    payment_ref: str = Field(min_length=1, max_length=200, description="The one charge this is about")
    reference: str | None = Field(default=None, max_length=200, description="The provider's ID of a refund or dispute")
    refund_id: UUID | None = Field(default=None, description="Our refund, unless it was made at the provider")
    amount_minor: int = Field(ge=0, description="Of the payment, the refund or the dispute")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def _names_its_subject(self) -> Self:
        if not self.type.startswith("payment.") and not self.reference:
            raise ValueError("refunds and disputes need a reference")
        return self


class PaymentProvider(Protocol):
    """Every method is called without a database transaction and may raise ProviderUnavailable."""

    name: str

    def checkout(self, order_id: UUID, amount_minor: int, currency: str, expires_at: datetime) -> Checkout:
        """Start a payment. Repeating it for the same order must give the same checkout, never a second one."""

    def history(self, order_id: UUID, provider_ref: str | None) -> list[PaymentNotice]:
        """Successful payments, refunds and disputes of this order, whatever the webhooks said.

        Each keeps its event_id when asked again. Failed payment attempts can be left out.
        """

    def refund(self, refund_id: UUID, payment_ref: str, amount_minor: int, currency: str) -> None:
        """Ask for a refund. Repeating it with the same refund_id must never pay twice. May raise ProviderRefused.

        The result comes as a message or in `history`, never from this call.
        """

    def close(self, order_id: UUID, provider_ref: str | None) -> None:
        """Make sure that nobody can pay this checkout any more. Safe to repeat."""

    def read_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentNotice | None:
        """Check the signature of the raw body, then translate. None: a message we do not need."""


SIGNATURE_HEADER = "X-Payment-Signature"
_LOCAL_SECRET = b"local-only-webhook-secret"  # public on purpose: the test double cannot run where it would matter


class LocalProvider:
    """A TEST DOUBLE for development and tests. It moves no money, and shared environments refuse to start with it."""

    name = "local"

    def __init__(self) -> None:
        self.known: dict[UUID, list[PaymentNotice]] = {}
        self.refunds: dict[UUID, int] = {}
        self.refuses_refunds = False
        self.closed: list[UUID] = []
        self.is_down = False

    def _answer(self) -> None:
        if self.is_down:
            raise ProviderUnavailable("the test double is switched off")

    def checkout(self, order_id: UUID, amount_minor: int, currency: str, expires_at: datetime) -> Checkout:
        self._answer()
        return Checkout(provider_ref=f"local_{order_id.hex}", url=f"http://localhost:3000/local-checkout/{order_id}")

    def history(self, order_id: UUID, provider_ref: str | None) -> list[PaymentNotice]:
        self._answer()
        return self.known.get(order_id, [])

    def refund(self, refund_id: UUID, payment_ref: str, amount_minor: int, currency: str) -> None:
        self._answer()
        if self.refuses_refunds:
            raise ProviderRefused("the test double refuses refunds")
        self.refunds[refund_id] = amount_minor

    def close(self, order_id: UUID, provider_ref: str | None) -> None:
        self._answer()
        self.closed.append(order_id)

    def read_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentNotice | None:
        if not hmac.compare_digest(self.sign(body).encode(), headers.get(SIGNATURE_HEADER, "").encode()):
            raise ProblemError(400, "invalid_signature", "The webhook signature is not valid.")
        try:
            return PaymentNotice.model_validate_json(body)
        except ValidationError:
            raise ProblemError(400, "invalid_webhook", "The webhook body is not valid.") from None

    def sign(self, body: bytes) -> str:
        return hmac.new(_LOCAL_SECRET, body, hashlib.sha256).hexdigest()

    def notice(
        self, type_: str, order_id: UUID, amount_minor: int, currency: str, at: datetime, **more: Any
    ) -> PaymentNotice:
        """A new message. For tests and `core-api local-payment`."""
        return PaymentNotice.model_validate(
            {
                "event_id": uuid4().hex,
                "type": type_,
                "order_id": order_id,
                "provider_ref": f"local_{order_id.hex}",
                "payment_ref": f"charge_{uuid4().hex}",
                "amount_minor": amount_minor,
                "currency": currency,
                "occurred_at": at,
            }
            | more
        )


def load(settings: CoreSettings) -> PaymentProvider | None:
    if settings.payment_provider == "local":
        return LocalProvider()
    return None
