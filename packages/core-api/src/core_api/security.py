"""Passwords, hashed tokens and service keys."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from common_utils.web import ProblemError
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from core_api.models import RateLimit, Token

Purpose = Literal[
    "session",
    "device",
    "verify_email",
    "reset_password",
    "change_email",
    "mfa_challenge",
    "mfa_enroll",
    "github_link",
]
LIFETIME: dict[Purpose, timedelta] = {
    "session": timedelta(days=7),
    "device": timedelta(days=90),
    "verify_email": timedelta(days=1),
    "reset_password": timedelta(hours=1),
    "change_email": timedelta(hours=1),
    "mfa_challenge": timedelta(minutes=5),
    "mfa_enroll": timedelta(minutes=10),
    "github_link": timedelta(minutes=10),
}
STAFF_SESSION = timedelta(hours=12)

# One of the settings OWASP recommends for Argon2id: 19 MiB, 2 passes, 1 lane.
_ARGON2 = "$argon2id$v=19$m=19456,t=2,p=1$"


def hash_password(password: str) -> str:
    kdf = Argon2id(salt=secrets.token_bytes(16), length=32, iterations=2, lanes=1, memory_cost=19456)
    return kdf.derive_phc_encoded(password.encode())


def password_matches(password: str, stored: str) -> bool:
    if stored.startswith("scrypt$"):  # accounts made before Argon2id; signing in replaces the hash
        _, n, r, p, salt, digest = stored.split("$")
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
        return hmac.compare_digest(actual, bytes.fromhex(digest))
    try:
        Argon2id.verify_phc_encoded(password.encode(), stored)
    except InvalidKey:
        return False
    return True


def is_outdated(stored: str) -> bool:
    return not stored.startswith(_ARGON2)


# Checked when no account exists, so the response time does not reveal which emails are registered.
UNUSABLE_HASH = hash_password(secrets.token_urlsafe())


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(
    session: Session,
    user_id: UUID,
    purpose: Purpose,
    data: str | None = None,
    mfa_at: datetime | None = None,
) -> str:
    """Create a token and return it. This is the only moment its value exists outside the caller."""
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + LIFETIME[purpose]
    session.add(
        Token(
            token_hash=_digest(token),
            user_id=user_id,
            purpose=purpose,
            data=data,
            mfa_at=mfa_at,
            expires_at=expires_at,
        )
    )
    return token


def find(session: Session, token: str, purpose: Purpose) -> Token | None:
    return session.scalar(
        select(Token).where(
            Token.token_hash == _digest(token), Token.purpose == purpose, Token.expires_at > datetime.now(UTC)
        )
    )


def take(session: Session, token: str, purpose: Purpose) -> tuple[UUID, str | None]:
    """Use up a single-use token: its user and data. Deleting it stops a second use, even at once."""
    row = session.execute(
        delete(Token)
        .where(Token.token_hash == _digest(token), Token.purpose == purpose, Token.expires_at > datetime.now(UTC))
        .returning(Token.user_id, Token.data)
    ).one_or_none()
    if row is None:
        raise ProblemError(400, "invalid_token", "This link or code is invalid, already used or expired.")
    return row.user_id, row.data


def revoke(session: Session, user_id: UUID, *purposes: Purpose) -> None:
    """Delete a user's tokens of these purposes, or all of them."""
    query = delete(Token).where(Token.user_id == user_id)
    session.execute(query.where(Token.purpose.in_(purposes)) if purposes else query)


def revoke_token(session: Session, token: str) -> None:
    session.execute(delete(Token).where(Token.token_hash == _digest(token)))


def delete_expired(session: Session) -> None:
    # Rows another request is already removing are skipped, so two sign-ins cannot block each other.
    now = datetime.now(UTC)
    tokens = select(Token.token_hash).where(Token.expires_at < now).with_for_update(skip_locked=True)
    session.execute(delete(Token).where(Token.token_hash.in_(tokens)))
    limits = select(RateLimit.key).where(RateLimit.resets_at < now).with_for_update(skip_locked=True)
    session.execute(delete(RateLimit).where(RateLimit.key.in_(limits)))
