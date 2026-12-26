"""Account emails. They carry tokens, so they are sent directly and never travel as events."""

import logging
import sys
from email.message import EmailMessage
from typing import Literal

from common_utils.logs import describe_exception
from platform_ops.notifications import EmailSender, SmtpSender

from core_api.settings import CoreSettings

log = logging.getLogger(__name__)

Purpose = Literal[
    "verify_email",
    "reset_password",
    "change_email",
    "account_exists",
    "password_changed",
    "email_changed",
    "mfa_changed",
    "recovery_code_used",
    "code_guessing",
]
_TEXT: dict[Purpose, tuple[str, str]] = {
    "verify_email": (
        "Confirm your email address",
        "Open this link within 24 hours and enter the password you chose. If you did not sign up, ignore this email:",
    ),
    "reset_password": ("Reset your password", "Open this link within 1 hour to choose a new password:"),
    "change_email": (
        "Confirm your new email address",
        "Open this link within 1 hour, while signed in, to use this address:",
    ),
    "account_exists": (
        "You already have an account",
        "Someone tried to use this address for an account, but it already has one. If it was you, sign in, or choose a "
        "new password here. If it was not, you can ignore this email:",
    ),
    "password_changed": (
        "Your password was changed",
        "Every device was signed out. If this was not you, choose a new password now:",
    ),
    "email_changed": (
        "Your email address was changed",
        "Your account no longer uses this address. If this was not you, contact support:",
    ),
    "mfa_changed": (
        "Your two-factor sign-in was changed",
        "The authenticator app or the recovery codes of your account were changed. If this was not you, choose a new "
        "password now and contact support:",
    ),
    "recovery_code_used": (
        "A recovery code was used",
        "Someone signed in or changed your security settings with a recovery code. If this was not you, choose a new "
        "password now:",
    ),
    "code_guessing": (
        "Someone may know your password",
        "Your password was entered correctly, but the one-time code was wrong many times. If this was not you, choose "
        "a new password now:",
    ),
}
_PATH: dict[Purpose, str] = {
    "verify_email": "/verify-email",
    "reset_password": "/reset-password",
    "change_email": "/change-email",
    "account_exists": "/forgot-password",
    "password_changed": "/forgot-password",
    "email_changed": "",
    "mfa_changed": "/forgot-password",
    "recovery_code_used": "/forgot-password",
    "code_guessing": "/forgot-password",
}


class ConsoleSender:
    """Local development only: settings refuse to start a shared environment without SMTP."""

    def send(self, message: EmailMessage) -> None:
        sys.stderr.write(f"\n--- email to {message['To']}: {message['Subject']}\n{message.get_content()}\n")


def make_sender(settings: CoreSettings) -> EmailSender:
    if not settings.smtp_host:
        return ConsoleSender()
    password = settings.smtp_password.get_secret_value() if settings.smtp_password else None
    return SmtpSender(
        settings.smtp_host, settings.smtp_port, settings.smtp_username, password, starttls=settings.smtp_starttls
    )


def send(sender: EmailSender, settings: CoreSettings, to: str, purpose: Purpose, token: str | None = None) -> None:
    """Runs after the response. A failure is logged, and the person can ask for another email."""
    subject, text = _TEXT[purpose]
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = settings.email_from, to, subject
    # The token is in the fragment, which browsers do not send to servers or in the Referer header.
    link = f"{settings.public_base_url.rstrip('/')}{_PATH[purpose]}" + (f"#token={token}" if token else "")
    message.set_content(f"{text}\n\n{link}\n")
    try:
        sender.send(message)
    except Exception as exc:
        log.error("account email failed", extra={"purpose": purpose, "error": describe_exception(exc)})
