"""Accounts, roles, developer profiles, GitHub linking and account erasure."""

import base64
import hashlib
import logging
import re
import secrets
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self, cast
from urllib.parse import urlencode
from uuid import UUID

import httpx2
from common_utils.logs import describe_exception
from common_utils.web import ProblemError
from cryptography.fernet import Fernet, InvalidToken
from event_contracts.payloads import Code, UserRef, UserStatusChanged
from platform_ops import audit, outbox
from platform_ops.ports import Principal, Role
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core_api import mfa, security
from core_api.models import (
    Collaborator,
    DeveloperProfile,
    GithubLink,
    Invitation,
    Project,
    Suspension,
    User,
    VerificationRecord,
)
from core_api.settings import CoreSettings

log = logging.getLogger(__name__)

_GITHUB = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SecretRequest(Request):
    """A request with a password in it: spaces at the ends are part of the password."""

    model_config = ConfigDict(str_strip_whitespace=False)


Email = Annotated[EmailStr, AfterValidator(str.lower), Field(max_length=254)]
MfaCode = Annotated[SecretStr, Field(max_length=64, description="From the authenticator app, or a recovery code")]
Password = Annotated[SecretStr, Field(min_length=12, max_length=256)]


def _lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


def _not_reserved(name: str) -> str:
    if name in RESERVED:
        raise ValueError("is reserved")
    return name


# Names that visitors would take for the platform itself.
RESERVED = frozenset(
    {
        "admin", "administrator", "api", "help", "mod", "moderator", "official", "root", "security", "staff", "startup",
        "support", "system", "team",
    }
)  # fmt: skip
Username = Annotated[str, BeforeValidator(_lower), StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{1,37}[a-z0-9])$")]


def _plain(value: str) -> str:
    """Refuse invisible characters, which can reverse or hide text. The two joiners are part of some scripts."""
    if any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs") and c not in "\n\u200c\u200d" for c in value):
        raise ValueError("must not contain control or invisible characters")
    return value


def _one_line(value: str) -> str:
    if "\n" in value:
        raise ValueError("must be one line")
    return value


Text = Annotated[str, AfterValidator(_plain)]
Line = Annotated[Text, AfterValidator(_one_line)]


def _safe(url: HttpUrl) -> HttpUrl:
    """Links are shown to visitors. The API never opens them."""
    named = re.search(r"\.[a-z][a-z0-9-]*$", url.host or "")  # not an IP address or a local name
    if url.scheme != "https" or url.username or url.password or url.port != 443 or not named:
        raise ValueError("must be an https address of a public website, without a user name or port")
    return url


Link = Annotated[HttpUrl, Field(max_length=300), AfterValidator(_safe)]
SOCIAL_HOSTS = {
    "github": ("github.com",),
    "gitlab": ("gitlab.com",),
    "linkedin": ("linkedin.com",),
    "x": ("x.com", "twitter.com"),
    "youtube": ("youtube.com",),
}


class RegisterRequest(SecretRequest):
    email: Email
    password: Password


class LoginRequest(SecretRequest):
    email: Email
    password: SecretStr = Field(max_length=256)
    device_token: SecretStr | None = Field(
        default=None, description="From an earlier sign-in here. Strangers' failed attempts then cannot block this one"
    )


class SessionToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int = int(security.LIFETIME["session"].total_seconds())
    device_token: str | None = Field(
        description="Keep it after signing out and send it with the next sign-in. It gives no access. null: keep yours"
    )


class MfaChallenge(BaseModel):
    """The password was correct. Send the challenge with a code to /auth/mfa."""

    mfa_required: Literal[True] = True
    challenge: str
    expires_in: int = int(security.LIFETIME["mfa_challenge"].total_seconds())


class MfaLogin(SecretRequest):
    challenge: SecretStr
    code: MfaCode


class PasswordReset(BaseModel):
    device_token: str = Field(description="Send it with the next sign-in, as after a sign-in")


class TokenRequest(SecretRequest):
    token: SecretStr


class VerifyRequest(TokenRequest):
    password: SecretStr = Field(max_length=256)


class EmailRequest(Request):
    email: Email


class ResetRequest(TokenRequest):
    new_password: Password


class PasswordConfirmation(SecretRequest):
    current_password: SecretStr = Field(max_length=256)


class DeleteAccountRequest(PasswordConfirmation):
    close_shared_projects: bool = Field(
        default=False, description="Needed when others work on your projects: these close for good"
    )


class ChangePasswordRequest(PasswordConfirmation):
    new_password: Password


class ChangeEmailRequest(PasswordConfirmation):
    new_email: Email


class MfaStartRequest(PasswordConfirmation):
    code: MfaCode | None = Field(default=None, description="Needed to replace an authenticator that is already in use")


class MfaStart(BaseModel):
    token: str
    secret: str
    otpauth_uri: str = Field(description="Show it as a QR code. Make the QR code in the browser, not with a service")


class MfaConfirm(TokenRequest):
    code: MfaCode


class MfaChange(PasswordConfirmation):
    code: MfaCode


class RecoveryCodes(BaseModel):
    recovery_codes: list[str] = Field(description="Shown only now. Each works once")


class MfaEnabled(SessionToken, RecoveryCodes):
    pass


class MfaStatus(BaseModel):
    enabled: bool
    recovery_codes_left: int


class MfaResetRequest(Request):
    reason: str = Field(min_length=3, max_length=500, description="How you made sure who is asking")


class SocialLinks(Request):
    github: Link | None = None
    gitlab: Link | None = None
    linkedin: Link | None = None
    x: Link | None = None
    youtube: Link | None = None

    @field_validator("*")
    @classmethod
    def _own_site(cls, value: HttpUrl | None, info: ValidationInfo) -> HttpUrl | None:
        """A link labelled GitHub leads to GitHub."""
        hosts = SOCIAL_HOSTS[info.field_name or ""]
        if value and (value.host or "").removeprefix("www.") not in hosts:
            raise ValueError(f"must be a link to {hosts[0]}")
        return value


class ProfileRequest(Request):
    username: Username
    display_name: Annotated[Line, Field(min_length=1, max_length=80)]
    headline: Annotated[Line, Field(max_length=120, description="Profession, for example Backend engineer")] = ""
    bio: Annotated[Text, Field(max_length=2000)] = ""
    portfolio_url: Link | None = None
    social_links: SocialLinks = SocialLinks()
    links: list[Link] = Field(default=[], max_length=10)
    is_public: bool = True

    @field_validator("username")
    @classmethod
    def _free_to_use(cls, value: str) -> str:
        return _not_reserved(value)


class Profile(BaseModel):
    """Written by the developer. Nobody has checked it."""

    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    username: str
    display_name: str
    headline: str
    bio: str
    portfolio_url: str | None
    social_links: dict[str, str]
    links: list[str]


class DeveloperView(Profile):
    """What the developer sees."""

    is_public: bool
    verification: Literal["unverified", "verified", "rejected"]


Method = Literal["domain", "code_host", "portfolio"]


class VerifiedClaim(BaseModel):
    """Staff checked that the developer controls this link. It says nothing about who they are."""

    model_config = ConfigDict(from_attributes=True)

    method: Method
    claim: str
    decided_at: datetime


class PublicDeveloper(Profile):
    verified: VerifiedClaim | None


class Me(BaseModel):
    user_id: UUID
    email: str
    email_verified: bool
    status: str
    roles: list[Role]
    developer: DeveloperView | None
    github_login: str | None
    mfa: MfaStatus


class RoleRequest(Request):
    role: Literal["moderator", "administrator"] | None = Field(description="null removes the staff role")
    reason: str = Field(min_length=3, max_length=500)


class StatusRequest(Request):
    status: Literal["active", "suspended"]
    reason_code: Code


class VerificationRequest(Request):
    result: Literal["unverified", "verified", "rejected"] = Field(description="unverified takes a verification back")
    method: Method = Field(description="What was checked: control of a domain, a code host account or another page")
    claim: Link | None = Field(default=None, description="The link on the profile that was checked")
    evidence: Annotated[Text, Field(min_length=3, max_length=2000)] = Field(
        description="Where the proof can be seen. Never identity documents or secrets"
    )

    @model_validator(mode="after")
    def _names_the_link(self) -> Self:
        if self.result == "verified" and self.claim is None:
            raise ValueError("a verification needs the claim that was checked")
        return self


class VerificationView(BaseModel):
    """For administrators only."""

    model_config = ConfigDict(from_attributes=True)

    result: Literal["unverified", "verified", "rejected"]
    method: str
    claim: str | None
    evidence: str
    decided_by: UUID
    decided_at: datetime


class GithubStart(BaseModel):
    authorize_url: str


class GithubCallback(Request):
    code: SecretStr
    state: SecretStr


class GithubToken(BaseModel):
    login: str
    token: str


# --- registration and sign-in -----------------------------------------------------------------------------------------


def register(session: Session, r: RegisterRequest) -> str | None:
    """Create the account and return its verification token. None: the address has an account already."""
    # Hashed in both cases, so the response time does not tell them apart.
    password_hash = security.hash_password(r.password.get_secret_value())
    user_id = session.scalar(
        insert(User)
        .values(email=r.email, password_hash=password_hash)
        .on_conflict_do_nothing(index_elements=[User.email])
        .returning(User.user_id)
    )
    if user_id is None:
        return None
    outbox.publish(session, "user.registered", UserRef(user_id=user_id))
    return security.issue(session, user_id, "verify_email")


def known_device(session: Session, r: LoginRequest) -> str | None:
    """An identifier of this device, if it has signed in to this account before."""
    found = security.find(session, r.device_token.get_secret_value(), "device") if r.device_token else None
    return found.token_hash if found and get_user(session, found.user_id).email == r.email else None


def login(
    session: Session, r: LoginRequest, *, known: bool = False, reactivate: bool = False
) -> SessionToken | MfaChallenge | None:
    """None: refused. The caller has counted the attempt already."""
    user = session.scalar(select(User).where(User.email == r.email).with_for_update())
    stored = user.password_hash if user else None
    correct = security.password_matches(r.password.get_secret_value(), stored or security.UNUSABLE_HASH)
    # An unconfirmed address looks like a wrong password. Otherwise signing up and then signing in would reveal
    # whether the address already had an account.
    if user is None or stored is None or not correct or user.email_verified_at is None or user.deletion_requested_at:
        return None
    if user.status == "deactivated" and not reactivate:
        raise ProblemError(403, "account_deactivated", "You closed this account. You can open it again.")
    if security.is_outdated(stored):
        user.password_hash = security.hash_password(r.password.get_secret_value())
    security.delete_expired(session)
    if mfa.enabled(session, user.user_id):
        data = "reactivate" if reactivate else None
        return MfaChallenge(challenge=security.issue(session, user.user_id, "mfa_challenge", data=data))
    return _enter(session, user, None, known=known)


def _enter(session: Session, user: User, mfa_at: datetime | None, *, known: bool = False) -> SessionToken:
    """Start a session. Call this only after every factor of the account was checked."""
    if user.status == "deactivated":
        _move(session, user, "active", user.user_id, "user request")
    return SessionToken(
        access_token=security.issue(session, user.user_id, "session", mfa_at=mfa_at),
        device_token=None if known else security.issue(session, user.user_id, "device"),
    )


def challenged(session: Session, r: MfaLogin) -> UUID:
    found = security.find(session, r.challenge.get_secret_value(), "mfa_challenge")
    if found is None:
        raise ProblemError(400, "invalid_token", "This sign-in took too long. Start again.")
    return found.user_id


def finish_login(session: Session, settings: CoreSettings, r: MfaLogin) -> tuple[SessionToken, str | None]:
    """Return a session, and the address to tell when a recovery code was used."""
    user, data = _open_link(session, r.challenge, "mfa_challenge")  # a wrong code rolls this back, for another try
    recovered = _use_code(session, settings, user, r.code)
    if user.status == "deactivated" and data != "reactivate":
        raise ProblemError(403, "account_deactivated", "You closed this account. You can open it again.")
    return _enter(session, user, datetime.now(UTC)), user.email if recovered else None


def _use_code(session: Session, settings: CoreSettings, user: User, code: SecretStr) -> bool:
    recovered = mfa.use(session, settings, user.user_id, code.get_secret_value())
    if recovered:
        _record(session, audit.Action.ACCOUNT_MFA_CHANGED, user.user_id, "recovery code used")
    return recovered


def new_link(
    session: Session, email: str, purpose: Literal["verify_email", "reset_password"]
) -> tuple[str, str] | None:
    """An address and a token to send to it, or None. The caller answers the same way in both cases."""
    user = session.scalar(
        select(User).where(User.email == email, User.status != "erased", User.deletion_requested_at.is_(None))
    )
    if user is None or user.email is None or (purpose == "verify_email" and user.email_verified_at):
        return None
    # Earlier links stay valid until one is used. Otherwise a stranger could keep breaking the owner's link by asking
    # for new ones.
    return user.email, security.issue(session, user.user_id, purpose)


def _open_link(session: Session, token: SecretStr, purpose: security.Purpose) -> tuple[User, str | None]:
    """Use up a link and return its account, locked, and its data."""
    # The account is locked before the token goes, in the same order as everywhere else, so requests cannot deadlock.
    found = security.find(session, token.get_secret_value(), purpose)
    user = get_user(session, found.user_id, lock=True) if found else None
    # Refuses a link that is unknown or was just used.
    _, data = security.take(session, token.get_secret_value(), purpose)
    assert user is not None  # noqa: S101
    return user, data


def verify_email(session: Session, r: VerifyRequest) -> SessionToken:
    """Confirm the address and sign in.

    The password is needed because anyone can sign up with someone else's address. A click by its real owner must not
    open an account whose password a stranger chose. The owner can reset the password instead.
    """
    user, _ = _open_link(session, r.token, "verify_email")
    _check_password(user, r.password)
    # Only for the first confirmation, or an old link would sign someone in without their second factor.
    if user.email_verified_at:
        raise ProblemError(400, "invalid_token", "This address is confirmed already. Sign in.")
    user.email_verified_at = datetime.now(UTC)
    security.revoke(session, user.user_id)
    return _enter(session, user, None)


def _set_password(session: Session, user: User, password: SecretStr, how: str) -> None:
    user.password_hash = security.hash_password(password.get_secret_value())
    session.flush()  # waits for a sign-in in progress, so that its session is revoked too
    security.revoke(session, user.user_id)  # signs out every device and ends every open link and challenge
    _record(session, audit.Action.ACCOUNT_PASSWORD_CHANGED, user.user_id, how)


def _record(session: Session, action: audit.Action, user_id: UUID, reason: str) -> None:
    audit.record(session, action, actor=user_id, target_type="user", target_id=user_id, reason=reason)


def reset_password(session: Session, r: ResetRequest) -> tuple[PasswordReset, str]:
    """Set the password and return the address, to tell its owner. A second factor stays, and nobody is signed in."""
    user, _ = _open_link(session, r.token, "reset_password")
    _set_password(session, user, r.new_password, "reset by email")
    # The link arrived by email, so the address is proven too.
    user.email_verified_at = user.email_verified_at or datetime.now(UTC)
    # Whoever owns the mailbox can now sign in, even while a stranger keeps using up the attempts.
    return PasswordReset(device_token=security.issue(session, user.user_id, "device")), user.email or ""


def _check_password(user: User, password: SecretStr) -> None:
    if not security.password_matches(password.get_secret_value(), user.password_hash or security.UNUSABLE_HASH):
        raise ProblemError(403, "wrong_password", "The password is not correct.")


def change_password(
    session: Session, user_id: UUID, r: ChangePasswordRequest, mfa_at: datetime | None
) -> tuple[SessionToken, str]:
    """Return a new session and the address, to tell its owner."""
    user = get_user(session, user_id, lock=True)
    _check_password(user, r.current_password)
    _set_password(session, user, r.new_password, "changed while signed in")
    return _enter(session, user, mfa_at), user.email or ""


def request_email_change(session: Session, user_id: UUID, r: ChangeEmailRequest) -> str | None:
    """Return a token for the new address, or None when it has an account already. The caller answers the same way."""
    _check_password(get_user(session, user_id, lock=True), r.current_password)
    security.revoke(session, user_id, "change_email")
    if session.scalar(select(User.user_id).where(User.email == r.new_email)):
        return None
    return security.issue(session, user_id, "change_email", data=r.new_email)


def confirm_email_change(
    session: Session, user_id: UUID, r: TokenRequest, mfa_at: datetime | None
) -> tuple[SessionToken, str]:
    """Return a new session and the old address, to tell its owner."""
    user = get_user(session, user_id, lock=True)
    owner, address = security.take(session, r.token.get_secret_value(), "change_email")
    # Only the person who asked may use the link, or a click could move an address into a stranger's account.
    if owner != user_id:
        raise ProblemError(400, "invalid_token", "Sign in to the account that asked for this change.")
    old, user.email, user.email_verified_at = user.email or "", address, datetime.now(UTC)
    try:
        session.flush()
    except IntegrityError:
        raise ProblemError(409, "email_taken", "This address is no longer available.") from None
    security.revoke(session, user_id)
    _record(session, audit.Action.ACCOUNT_EMAIL_CHANGED, user_id, "confirmed by link")
    return _enter(session, user, mfa_at), old


def mfa_time(session: Session, token: str) -> datetime | None:
    """When this session passed the second factor. Its replacement keeps this time, so it does not live longer."""
    found = security.find(session, token, "session")
    return found.mfa_at if found else None


# --- second factor ----------------------------------------------------------------------------------------------------


def start_mfa(session: Session, settings: CoreSettings, user_id: UUID, r: MfaStartRequest) -> MfaStart:
    """Offer a new authenticator. The current one, if any, stays in use until the new one is confirmed."""
    user = get_user(session, user_id, lock=True)
    _check_password(user, r.current_password)
    if mfa.enabled(session, user_id):
        if r.code is None:
            raise ProblemError(403, "code_required", "Enter a code from your current authenticator or a recovery code.")
        _use_code(session, settings, user, r.code)
    elif user.staff_role:
        # Otherwise a stolen password would be enough to become staff: the thief would add their own authenticator.
        raise ProblemError(409, "role_blocks_mfa", "Ask an administrator to remove your role first and grant it after.")
    security.revoke(session, user_id, "mfa_enroll")
    secret, uri, encrypted = mfa.new_secret(settings, user.email or "")
    return MfaStart(
        token=security.issue(session, user_id, "mfa_enroll", data=encrypted), secret=secret, otpauth_uri=uri
    )


def confirm_mfa(session: Session, settings: CoreSettings, user_id: UUID, r: MfaConfirm) -> tuple[MfaEnabled, str]:
    """Return a new session with the recovery codes, and the address, to tell its owner."""
    user = get_user(session, user_id, lock=True)
    owner, encrypted = security.take(session, r.token.get_secret_value(), "mfa_enroll")
    if owner != user_id or encrypted is None:
        raise ProblemError(400, "invalid_token", "Start again.")
    how = "authenticator replaced" if mfa.enabled(session, user_id) else "turned on"
    codes = mfa.enable(session, settings, user_id, encrypted, r.code.get_secret_value())
    security.revoke(session, user_id)  # sessions from before had one factor only
    _record(session, audit.Action.ACCOUNT_MFA_CHANGED, user_id, how)
    entered = _enter(session, user, datetime.now(UTC))
    return MfaEnabled(**entered.model_dump(), recovery_codes=codes), user.email or ""


def replace_recovery_codes(
    session: Session, settings: CoreSettings, user_id: UUID, r: MfaChange
) -> tuple[RecoveryCodes, str]:
    user = _confirm_mfa_change(session, settings, user_id, r)
    codes = mfa.new_recovery_codes(session, user_id)
    _record(session, audit.Action.ACCOUNT_MFA_CHANGED, user_id, "recovery codes replaced")
    return RecoveryCodes(recovery_codes=codes), user.email or ""


def disable_mfa(session: Session, settings: CoreSettings, user_id: UUID, r: MfaChange) -> tuple[SessionToken, str]:
    user = _confirm_mfa_change(session, settings, user_id, r)
    if user.staff_role:
        raise ProblemError(409, "mfa_required", "Moderators and administrators need a second factor.")
    mfa.disable(session, user_id)
    security.revoke(session, user_id)
    _record(session, audit.Action.ACCOUNT_MFA_CHANGED, user_id, "turned off")
    return _enter(session, user, None), user.email or ""


def _confirm_mfa_change(session: Session, settings: CoreSettings, user_id: UUID, r: MfaChange) -> User:
    user = get_user(session, user_id, lock=True)
    _check_password(user, r.current_password)
    _use_code(session, settings, user, r.code)
    return user


def reset_mfa(session: Session, actor: UUID | str, user_id: UUID, r: MfaResetRequest) -> str:
    """For someone who lost both the authenticator and the recovery codes. Return the address, to tell its owner.

    A staff role goes too: it is granted again after the person has set up a new authenticator.
    """
    if actor == user_id:
        raise ProblemError(403, "conflict_of_interest", "Someone else must reset your second factor.")
    user = get_user(session, user_id, lock=True)
    if not mfa.disable(session, user_id):
        raise ProblemError(409, "mfa_not_enabled", "This account has no second factor.")
    if user.staff_role:
        set_role(session, actor, user_id, RoleRequest(role=None, reason=r.reason))
    security.revoke(session, user_id)
    audit.record(
        session,
        audit.Action.ACCOUNT_MFA_CHANGED,
        actor=actor,
        target_type="user",
        target_id=user_id,
        reason=r.reason,
        details={"to": "reset"},
    )
    return user.email or ""


# --- identity ---------------------------------------------------------------------------------------------------------


def get_user(session: Session, user_id: UUID, *, lock: bool = False) -> User:
    user = session.get(User, user_id, with_for_update=lock)
    if user is None:
        raise ProblemError(404, "not_found", "The account was not found.")
    return user


def principal(session: Session, token: str) -> tuple[Principal, str] | None:
    """The caller and their account status, read fresh each time so that a role or status change applies at once."""
    found = security.find(session, token, "session")
    user = session.get(User, found.user_id) if found else None
    if found is None or user is None or user.status not in ("active", "suspended") or user.email_verified_at is None:
        return None
    if found.mfa_at is None and mfa.enabled(session, user.user_id):
        return None
    if user.staff_role and found.mfa_at and found.mfa_at < datetime.now(UTC) - security.STAFF_SESSION:
        return None  # staff can do more harm, so they sign in again more often
    roles: set[Role] = {"customer"}
    if user.status == "active":
        if session.get(DeveloperProfile, user.user_id):
            roles.add("developer")
        if user.staff_role and found.mfa_at:  # one factor is never enough for staff rights
            roles.add(cast(Role, user.staff_role))
    return Principal(user.user_id, frozenset(roles)), user.status


def require_verified_email(session: Session, user_id: UUID) -> None:
    if get_user(session, user_id).email_verified_at is None:
        raise ProblemError(403, "email_not_verified", "Confirm your email address first.")


def me(session: Session, user: Principal) -> Me:
    row = get_user(session, user.user_id)
    profile = session.get(DeveloperProfile, user.user_id)
    github = session.get(GithubLink, user.user_id)
    return Me(
        user_id=row.user_id,
        email=row.email or "",
        email_verified=row.email_verified_at is not None,
        status=row.status,
        roles=sorted(user.roles),
        developer=DeveloperView.model_validate(profile) if profile else None,
        github_login=github.login if github else None,
        mfa=MfaStatus(
            enabled=mfa.enabled(session, user.user_id),
            recovery_codes_left=mfa.recovery_codes_left(session, user.user_id),
        ),
    )


# --- developers -------------------------------------------------------------------------------------------------------


def _shown_links(profile: DeveloperProfile) -> set[str]:
    return {*profile.links, *profile.social_links.values(), *filter(None, [profile.portfolio_url])}


def _last_check(session: Session, user_id: UUID) -> VerificationRecord | None:
    query = select(VerificationRecord).where(VerificationRecord.user_id == user_id)
    return session.scalars(query.order_by(VerificationRecord.decided_at.desc()).limit(1)).first()


def save_profile(session: Session, user_id: UUID, r: ProfileRequest) -> DeveloperView:
    require_verified_email(session, user_id)
    values = r.model_dump(mode="json") | {"social_links": r.social_links.model_dump(mode="json", exclude_none=True)}
    profile = session.get(DeveloperProfile, user_id, with_for_update=True)
    if profile is None:
        profile = DeveloperProfile(user_id=user_id, **values)
        session.add(profile)
    else:
        renamed = (profile.username, profile.display_name) != (r.username, r.display_name)
        for name, value in values.items():
            setattr(profile, name, value)
        if profile.verification == "verified":
            checked = _last_check(session, user_id)
            if renamed or checked is None or checked.claim not in _shown_links(profile):
                # Otherwise someone could be checked under one name and link, and then show others.
                profile.verification = "unverified"
                _verification_changed(session, user_id, user_id, "verified", "unverified", "checked details changed")
    try:
        session.flush()
    except IntegrityError:
        raise ProblemError(409, "username_taken", "This username is taken.") from None
    return DeveloperView.model_validate(profile)


def developer(session: Session, username: str) -> PublicDeveloper:
    """What anyone may see. A rejected or withdrawn verification is not shown: it looks like none."""
    profile = session.scalar(
        select(DeveloperProfile)
        .join(User, User.user_id == DeveloperProfile.user_id)
        .where(DeveloperProfile.username == _lower(username), DeveloperProfile.is_public, User.status == "active")
    )
    if profile is None:
        raise ProblemError(404, "not_found", "The developer was not found.")
    checked = _last_check(session, profile.user_id) if profile.verification == "verified" else None
    return PublicDeveloper(
        **Profile.model_validate(profile).model_dump(),
        verified=VerifiedClaim.model_validate(checked) if checked and checked.claim else None,
    )


def _verification_changed(session: Session, actor: UUID, user_id: UUID, old: str, new: str, reason: str) -> None:
    audit.record(
        session,
        audit.Action.DEVELOPER_VERIFICATION_CHANGED,
        actor=actor,
        target_type="user",
        target_id=user_id,
        reason=reason,
        details={"from": old, "to": new},
    )


def verify_developer(session: Session, admin: Principal, user_id: UUID, r: VerificationRequest) -> DeveloperView:
    if not admin.is_administrator:
        raise ProblemError(403, "forbidden", "Only administrators verify developers.")
    if admin.user_id == user_id:
        raise ProblemError(403, "conflict_of_interest", "Someone else must verify you.")
    profile = session.get(DeveloperProfile, user_id, with_for_update=True)
    if profile is None:
        raise ProblemError(404, "not_found", "The developer was not found.")
    if r.result == "verified":
        if get_user(session, user_id).status != "active":
            raise ProblemError(409, "account_not_active", "Only active accounts can be verified.")
        if str(r.claim) not in _shown_links(profile):
            raise ProblemError(409, "claim_not_shown", "The profile does not show this link now. Check it again.")
    session.add(VerificationRecord(user_id=user_id, decided_by=admin.user_id, **r.model_dump(mode="json")))
    _verification_changed(session, admin.user_id, user_id, profile.verification, r.result, r.method)
    profile.verification = r.result
    session.flush()
    return DeveloperView.model_validate(profile)


def verifications(session: Session, admin: Principal, user_id: UUID) -> list[VerificationView]:
    if not admin.is_administrator:
        raise ProblemError(403, "forbidden", "Only administrators see the evidence.")
    query = select(VerificationRecord).where(VerificationRecord.user_id == user_id)
    rows = session.scalars(query.order_by(VerificationRecord.decided_at.desc()))
    return [VerificationView.model_validate(row) for row in rows]


# --- administration ---------------------------------------------------------------------------------------------------


def set_role(session: Session, actor: UUID | str, user_id: UUID, r: RoleRequest) -> None:
    if actor == user_id:
        raise ProblemError(403, "conflict_of_interest", "Someone else must change your role.")
    user = get_user(session, user_id, lock=True)
    ready = user.status == "active" and user.email_verified_at is not None and mfa.enabled(session, user_id)
    if r.role and not ready:
        raise ProblemError(
            409, "account_not_ready", "Staff need an active account, a confirmed email and two-factor sign-in."
        )
    audit.record(
        session,
        audit.Action.ACCOUNT_ROLES_CHANGED,
        actor=actor,
        target_type="user",
        target_id=user_id,
        reason=r.reason,
        details={"from": user.staff_role, "to": r.role},
    )
    user.staff_role = r.role
    if r.role:
        security.revoke(session, user_id)  # new rights start with a new sign-in, never in a session someone may hold


def set_status(session: Session, actor: UUID | str, user_id: UUID, status: str, reason: str) -> bool:
    """Suspend or reactivate someone's account. Returns False when there was nothing to change."""
    if actor == user_id:
        raise ProblemError(403, "conflict_of_interest", "Someone else must change your status.")
    user = get_user(session, user_id, lock=True)
    if user.status == status:
        return False
    # A closed account can be suspended, so that closing it is no way around a suspension. Only its owner opens it.
    closed = user.status == "deactivated" and status == "suspended" and user.deletion_requested_at is None
    if user.status not in ("active", "suspended") and not closed:
        raise ProblemError(409, "account_closed", "This account is closed.")
    _move(session, user, status, actor, reason)
    if status == "suspended":
        # They can sign in again, but only to read, appeal, secure or leave the account.
        security.revoke(session, user_id, "session", "mfa_challenge", "github_link")
    else:
        session.execute(update(Suspension).where(Suspension.user_id == user_id).values(holds=False))
    return True


def _move(session: Session, user: User, status: str, actor: UUID | str, reason: str) -> None:
    previous, user.status = user.status, status
    audit.record(
        session,
        audit.Action.ACCOUNT_STATUS_CHANGED,
        actor=actor,
        target_type="user",
        target_id=user.user_id,
        reason=reason,
        details={"from": previous, "to": status},
    )
    outbox.publish(
        session, "user.status_changed", UserStatusChanged(user_id=user.user_id, from_status=previous, to_status=status)
    )


# --- closing an account -----------------------------------------------------------------------------------------------


def deactivate(session: Session, user_id: UUID, r: PasswordConfirmation) -> None:
    """Close the account until its owner opens it again. Nothing is deleted."""
    user = get_user(session, user_id, lock=True)
    _check_password(user, r.current_password)
    if user.status != "active":
        raise ProblemError(409, "account_suspended", "A suspended account cannot be deactivated.")
    _move(session, user, "deactivated", user_id, "user request")
    security.revoke(session, user_id)


# --- erasure ----------------------------------------------------------------------------------------------------------


def request_erasure(session: Session, user_id: UUID, r: DeleteAccountRequest) -> None:
    """Close the account for good. Its data goes once every module has erased its own part (see `erase`)."""
    user = get_user(session, user_id, lock=True)
    _check_password(user, r.current_password)
    shared = select(Collaborator.project_id).join(Project).where(Project.owner_id == user_id).limit(1)
    if session.scalar(shared) and not r.close_shared_projects:
        raise ProblemError(
            409, "shared_projects", "Others work on your projects. Confirm that these close for good, or remove them."
        )
    user.deletion_requested_at = datetime.now(UTC)
    _move(session, user, "deactivated", user_id, "deletion requested")
    security.revoke(session, user_id)
    outbox.publish(session, "user.deletion_requested", UserRef(user_id=user_id))


def empty_if_unshared(session: Session, project: Project) -> None:
    """A closed project keeps its title only while someone still works with it."""
    if project.closed_at and not session.scalar(
        select(Collaborator.user_id).where(Collaborator.project_id == project.project_id).limit(1)
    ):
        project.title = "Deleted project"


def _leave_projects(session: Session, user_id: UUID, projects: Sequence[Project]) -> None:
    """End the person's memberships and close what they own. No project is deleted."""
    owned = [project.project_id for project in projects if project.owner_id == user_id]
    session.execute(delete(Collaborator).where(Collaborator.user_id == user_id))
    session.execute(delete(Invitation).where((Invitation.user_id == user_id) | Invitation.project_id.in_(owned)))
    for project in projects:
        if project.owner_id == user_id:
            project.closed_at = datetime.now(UTC)
            audit.record(
                session,
                audit.Action.PROJECT_TEAM_CHANGED,
                actor="system",
                target_type="project",
                target_id=project.project_id,
                reason="the owner's account was deleted",
                details={"change": "closed"},
            )
        empty_if_unshared(session, project)


def erase(session: Session, user_id: UUID, module: str, required: frozenset[str]) -> None:
    """Note that a module has finished. After the last one, remove the personal data here.

    The row itself stays, without personal data, because the audit log refers to it.
    """
    # Projects before the account, the order in which every project change locks them.
    member = select(Collaborator.project_id).where(Collaborator.user_id == user_id)
    projects = session.scalars(
        select(Project)
        .where((Project.owner_id == user_id) | Project.project_id.in_(member))
        .order_by(Project.project_id)
        .with_for_update()
    ).all()
    user = get_user(session, user_id, lock=True)
    if user.status != "deactivated" or user.deletion_requested_at is None:
        return
    user.erased_modules = sorted({*user.erased_modules, module})
    if not required <= set(user.erased_modules):
        return
    _leave_projects(session, user_id, projects)
    session.execute(delete(GithubLink).where(GithubLink.user_id == user_id))
    mfa.disable(session, user_id)
    security.revoke(session, user_id)
    session.execute(
        update(DeveloperProfile)
        .where(DeveloperProfile.user_id == user_id)
        .values(username=f"deleted-{user_id}", display_name="Deleted developer", is_public=False)
        .values(headline="", bio="", portfolio_url=None, social_links={}, links=[], verification="unverified")
    )
    session.execute(
        update(VerificationRecord).where(VerificationRecord.user_id == user_id).values(evidence="", claim=None)
    )
    user.status, user.email, user.password_hash = "erased", None, None
    user.staff_role, user.email_verified_at = None, None
    audit.record(
        session, audit.Action.DATA_ERASED, actor="system", target_type="user", target_id=user_id, reason="user request"
    )


# --- GitHub -----------------------------------------------------------------------------------------------------------


def _cipher(settings: CoreSettings) -> Fernet:
    if not settings.github_enabled or settings.token_encryption_key is None:
        raise ProblemError(503, "github_unavailable", "GitHub linking is not set up.")
    return Fernet(settings.token_encryption_key.get_secret_value())


def _callback(settings: CoreSettings) -> str:
    return f"{settings.public_base_url.rstrip('/')}/github/callback"


def github_start(session: Session, settings: CoreSettings, user_id: UUID) -> GithubStart:
    _cipher(settings)
    security.revoke(session, user_id, "github_link")
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    # No scope: GitHub then grants read access to public information only.
    query = {
        "client_id": settings.github_client_id,
        "redirect_uri": _callback(settings),
        "state": security.issue(session, user_id, "github_link", data=verifier),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return GithubStart(authorize_url=f"https://github.com/login/oauth/authorize?{urlencode(query)}")


def github_check_state(session: Session, user_id: UUID, state: str) -> str:
    """Use up the state and return the PKCE verifier."""
    # The state must belong to the caller, or an attacker could attach their GitHub account to someone else.
    owner, verifier = security.take(session, state, "github_link")
    if owner != user_id or verifier is None:
        raise ProblemError(400, "invalid_token", "Start linking GitHub again.")
    return verifier


def github_fetch(settings: CoreSettings, code: str, verifier: str, http: httpx2.Client) -> tuple[str, str, str]:
    """Exchange the code for a token and read whose it is: (GitHub ID, login, token)."""
    assert settings.github_client_secret is not None  # noqa: S101  # settings require the three values together
    try:
        reply: dict[str, Any] = (
            http.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": settings.github_client_id,
                    "client_secret": settings.github_client_secret.get_secret_value(),
                    "code": code,
                    "redirect_uri": _callback(settings),
                    "code_verifier": verifier,
                },
                headers={"Accept": "application/json"},
            )
            .raise_for_status()
            .json()
        )
        if "access_token" not in reply:  # GitHub reports a bad code with status 200
            raise ProblemError(400, "github_refused", "GitHub did not accept the code. Start again.")
        token = reply["access_token"]
        profile = (
            http.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}"} | _GITHUB)
            .raise_for_status()
            .json()
        )
        return str(profile["id"]), profile["login"], token
    except (httpx2.HTTPError, KeyError, ValueError):
        raise ProblemError(502, "github_unreachable", "GitHub did not answer as expected. Try again.") from None


def github_save(session: Session, settings: CoreSettings, user_id: UUID, found: tuple[str, str, str]) -> None:
    github_id, login_name, token = found
    session.execute(delete(GithubLink).where(GithubLink.user_id == user_id))
    encrypted = _cipher(settings).encrypt(token.encode()).decode()
    session.add(GithubLink(user_id=user_id, github_id=github_id, login=login_name, encrypted_token=encrypted))
    try:
        session.flush()
    except IntegrityError:
        raise ProblemError(409, "github_taken", "This GitHub account is linked to another user.") from None
    _record(session, audit.Action.ACCOUNT_GITHUB_CHANGED, user_id, "linked")


def _decrypt(settings: CoreSettings, link: GithubLink) -> str | None:
    """None when the key was replaced since. The person then links GitHub again."""
    try:
        return _cipher(settings).decrypt(link.encrypted_token.encode()).decode()
    except InvalidToken:
        return None


def github_stored_token(session: Session, settings: CoreSettings, user_id: UUID) -> str | None:
    link = session.get(GithubLink, user_id)
    return _decrypt(settings, link) if link and settings.github_enabled else None


def github_unlink(session: Session, user_id: UUID) -> None:
    if session.execute(delete(GithubLink).where(GithubLink.user_id == user_id).returning(GithubLink.user_id)).all():
        _record(session, audit.Action.ACCOUNT_GITHUB_CHANGED, user_id, "unlinked")


def github_revoke(settings: CoreSettings, token: str, http: httpx2.Client) -> None:
    """Withdraw our access at GitHub too. Runs after the response; a failure is logged."""
    client_id, secret = settings.github_client_id or "", settings.github_client_secret
    assert secret is not None  # noqa: S101
    url = f"https://api.github.com/applications/{client_id}/grant"
    try:
        http.request(
            "DELETE", url, auth=(client_id, secret.get_secret_value()), json={"access_token": token}, headers=_GITHUB
        ).raise_for_status()
    except httpx2.HTTPError as exc:
        log.warning("github access was not withdrawn", extra={"error": describe_exception(exc)})


def github_token(session: Session, settings: CoreSettings, user_id: UUID) -> GithubToken:
    """For Person 3's import. Closed and suspended accounts import nothing."""
    link = session.scalar(
        select(GithubLink)
        .join(User, User.user_id == GithubLink.user_id)
        .where(User.user_id == user_id, User.status == "active")
    )
    if link is None:
        raise ProblemError(404, "not_found", "This user has not linked GitHub.")
    token = _decrypt(settings, link)
    if token is None:
        raise ProblemError(409, "github_relink_needed", "This user has to link GitHub again.")
    return GithubToken(login=link.login, token=token)
