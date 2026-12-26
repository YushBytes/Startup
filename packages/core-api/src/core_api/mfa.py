"""The second factor: codes from an authenticator app (RFC 6238, through pyotp) and recovery codes."""

import base64
import hashlib
import re
import secrets
from uuid import UUID

from common_utils.web import ProblemError
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from pyotp import TOTP, OTPVerificationError, random_base32
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from core_api.models import MfaFactor, RecoveryCode
from core_api.settings import CoreSettings

RECOVERY_CODES = 10


def _cipher(settings: CoreSettings) -> MultiFernet:
    """The first key encrypts and every key decrypts, so a key can be replaced without locking anyone out."""
    return MultiFernet([Fernet(key.get_secret_value()) for key in settings.mfa_encryption_keys])


def enabled(session: Session, user_id: UUID) -> bool:
    return session.get(MfaFactor, user_id) is not None


def recovery_codes_left(session: Session, user_id: UUID) -> int:
    return session.scalar(select(func.count()).where(RecoveryCode.user_id == user_id)) or 0


def new_secret(settings: CoreSettings, account: str) -> tuple[str, str, str]:
    """A secret, the address an authenticator app reads from a QR code, and the encrypted secret."""
    secret = random_base32()
    uri = TOTP(secret).provisioning_uri(account, issuer_name="Startup")
    return secret, uri, _cipher(settings).encrypt(secret.encode()).decode()


def _step(settings: CoreSettings, encrypted_secret: str, code: str) -> int | None:
    """The 30-second step this code belongs to. One step early or late is accepted, for clocks that are a bit off."""
    try:
        secret = _cipher(settings).decrypt(encrypted_secret.encode()).decode()
    except InvalidToken:
        raise ProblemError(
            503, "mfa_unavailable", "One-time codes cannot be checked now. Use a recovery code."
        ) from None
    try:
        return TOTP(secret).verify_and_get_timecode(code, valid_window=1)
    except OTPVerificationError:
        return None


def _clean(code: str) -> str:
    return re.sub(r"[\s-]", "", code).upper()


def is_one_time(code: str) -> bool:
    """Six digits come from the app. Anything else is taken for a recovery code."""
    return re.fullmatch(r"[0-9]{6}", _clean(code)) is not None


def enable(session: Session, settings: CoreSettings, user_id: UUID, encrypted_secret: str, code: str) -> list[str]:
    """Save the authenticator once it has shown a correct code, and return new recovery codes."""
    step = _step(settings, encrypted_secret, _clean(code))
    if step is None:
        raise wrong_code()
    disable(session, user_id)
    session.add(MfaFactor(user_id=user_id, encrypted_secret=encrypted_secret, last_timecode=step))
    session.flush()
    return new_recovery_codes(session, user_id)


def disable(session: Session, user_id: UUID) -> bool:
    """Remove the authenticator, and with it the recovery codes. False when there was none."""
    return bool(
        session.execute(delete(MfaFactor).where(MfaFactor.user_id == user_id).returning(MfaFactor.user_id)).all()
    )


def new_recovery_codes(session: Session, user_id: UUID) -> list[str]:
    session.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    # 120 random bits each, so a plain hash is enough: there is nothing to guess.
    codes = [base64.b32encode(secrets.token_bytes(15)).decode() for _ in range(RECOVERY_CODES)]
    session.add_all(RecoveryCode(user_id=user_id, code_hash=_hash(code)) for code in codes)
    return ["-".join(re.findall("....", code)) for code in codes]


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def wrong_code() -> ProblemError:
    return ProblemError(403, "wrong_code", "The code is wrong or was already used.")


def use(session: Session, settings: CoreSettings, user_id: UUID, code: str) -> bool:
    """Use up a code, or refuse it. True when it was a recovery code."""
    code = _clean(code)
    if is_one_time(code):
        # The lock makes two requests with the same code wait for each other, and the second one is refused.
        factor = session.get(MfaFactor, user_id, with_for_update=True, populate_existing=True)
        step = _step(settings, factor.encrypted_secret, code) if factor else None
        if factor is None or step is None or step <= factor.last_timecode:
            raise wrong_code()
        factor.last_timecode = step
        return False
    used = delete(RecoveryCode).where(RecoveryCode.user_id == user_id, RecoveryCode.code_hash == _hash(code))
    if not session.execute(used.returning(RecoveryCode.user_id)).all():
        raise wrong_code()
    return True
