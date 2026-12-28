"""Refuses passwords that are known from data breaches, without telling anyone the password."""

import hashlib
import logging

import httpx2
from common_utils.web import ProblemError
from pydantic import SecretStr

from core_api.settings import CoreSettings

log = logging.getLogger(__name__)
# The client logs every address it calls, and this one contains the start of a password hash.
logging.getLogger("httpx2").setLevel(logging.WARNING)


def refuse_known(settings: CoreSettings, http: httpx2.Client, password: SecretStr) -> None:
    """Ask Have I Been Pwned (https://haveibeenpwned.com/API/v3#PwnedPasswords).

    It receives 5 of the 40 characters of the hash and returns every match, so it cannot tell which password was
    checked. When it does not answer, the password is accepted: an outage there must not stop sign-ups and resets.
    """
    if not settings.breached_password_check:
        return
    digest = hashlib.sha1(password.get_secret_value().encode(), usedforsecurity=False).hexdigest().upper()
    try:
        reply = http.get(
            f"https://api.pwnedpasswords.com/range/{digest[:5]}",
            headers={"Add-Padding": "true", "User-Agent": "software-marketplace-api"},
            timeout=3,
        ).raise_for_status()
    except httpx2.HTTPError as exc:
        log.warning("breached password check skipped", extra={"error": type(exc).__name__})
        return
    for line in reply.text.splitlines():
        suffix, _, count = line.partition(":")
        if suffix == digest[5:] and count.strip() != "0":  # padding rows have a count of 0
            raise ProblemError(
                422, "password_compromised", "This password is known from a data breach. Choose another."
            )
