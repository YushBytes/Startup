"""Limits on attempts, counted in PostgreSQL so that every API process shares them."""

import hashlib
import hmac
import math
from datetime import UTC, datetime, timedelta
from ipaddress import IPv6Address, ip_address
from typing import Literal

from common_utils.web import ProblemError
from pydantic import SecretStr
from sqlalchemy import case, delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core_api.models import RateLimit

Rule = Literal[
    "sign_in", "register", "email", "link", "address", "password", "account", "account_network", "device", "code",
    "project", "invitation", "submission", "offer", "order",
    "download", "analysis",
]  # fmt: skip
RULES: dict[Rule, tuple[int, timedelta]] = {
    # Per network address
    "sign_in": (30, timedelta(minutes=5)),
    "register": (20, timedelta(hours=1)),
    "email": (20, timedelta(hours=1)),
    "link": (30, timedelta(minutes=5)),
    # Emails sent to one address, whoever asks
    "address": (5, timedelta(hours=1)),
    # Password checks of one signed-in person
    "password": (10, timedelta(minutes=15)),
    # Sign-ins to one account: from one network, from everywhere, and from a device that signed in before. A stranger
    # can use up the first two, but never the third, so they cannot keep the owner out.
    "account_network": (10, timedelta(hours=1)),
    "account": (40, timedelta(hours=1)),
    "device": (10, timedelta(minutes=15)),
    # One-time codes of one person. Guessing one takes about 300,000 attempts.
    "code": (10, timedelta(days=1)),
    # What one developer can create, so that invitations cannot be used to pester people
    "project": (30, timedelta(days=1)),
    "invitation": (50, timedelta(days=1)),
    "submission": (30, timedelta(days=1)),
    "offer": (100, timedelta(days=1)),
    # Orders one buyer can place
    "order": (60, timedelta(hours=1)),
    # Files one person can get
    "download": (120, timedelta(hours=1)),
    # AI runs for one project, because each one costs money
    "analysis": (20, timedelta(days=1)),
}


def network(host: str | None) -> str:
    """One IPv6 customer usually holds a whole /64, so that is what counts as one address."""
    try:
        address = ip_address(host or "")
    except ValueError:
        return host or "unknown"
    if isinstance(address, IPv6Address):
        return str(address.ipv4_mapped or int(address) >> 64)
    return str(address)


def _key(key: SecretStr, rule: Rule, subject: str) -> str:
    return hmac.new(
        key.get_secret_value().encode(), f"rate-limit:{rule}:{subject}".encode(), hashlib.sha256
    ).hexdigest()


def clear(session: Session, key: SecretStr, rule: Rule, subject: str) -> None:
    session.execute(delete(RateLimit).where(RateLimit.key == _key(key, rule, subject)))


def spend(session: Session, key: SecretStr, rule: Rule, subject: str) -> int:
    """Count one attempt and return the count, or refuse it.

    Use a transaction of its own, so that a failed request still counts.
    """
    limit, window = RULES[rule]
    now = datetime.now(UTC)
    fresh = insert(RateLimit).values(key=_key(key, rule, subject), hits=1, resets_at=now + window)
    ended = RateLimit.resets_at <= now
    hits, resets_at = session.execute(
        fresh.on_conflict_do_update(
            index_elements=[RateLimit.key],
            set_={
                "hits": case((ended, 1), else_=RateLimit.hits + 1),
                "resets_at": case((ended, fresh.excluded.resets_at), else_=RateLimit.resets_at),
            },
        ).returning(RateLimit.hits, RateLimit.resets_at)
    ).one()
    if hits > limit:
        wait = max(1, math.ceil((resets_at - now).total_seconds()))
        raise ProblemError(429, "too_many_attempts", "Too many attempts. Try again later.", {"Retry-After": str(wait)})
    return hits
