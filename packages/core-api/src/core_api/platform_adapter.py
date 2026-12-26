"""What Person 4's module needs from the core platform. CORE_ADAPTER points at `create`."""

from collections.abc import Iterable
from datetime import timedelta
from uuid import UUID

from common_utils.db import make_engine
from common_utils.web import ProblemError
from event_contracts import EventEnvelope, parse_payload
from event_contracts.payloads import AppealDecided, ErasureCompleted, ModerationDecided, TargetType
from fastapi import Request
from platform_ops import notifications
from platform_ops.periodic import Task
from platform_ops.ports import NoCore, Principal, PublishedProject
from platform_ops.worker import Consumer
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from core_api import accounts, catalogue, checks, enforcement, entitlements, orders, payments
from core_api.models import Project, Release, User
from core_api.settings import get_settings

# A suspended person can still read about the decision, appeal it, secure or leave the account, and use privacy rights.
_OPEN_TO_SUSPENDED = (
    "/api/v1/auth/",
    "/api/v1/moderation/decisions/",
    "/api/v1/notifications",
    "/api/v1/privacy/",
)
_OPEN_ACCOUNT_CHANGES = {
    ("POST", "/api/v1/me/password"),
    ("POST", "/api/v1/me/email"),
    ("POST", "/api/v1/me/email/confirm"),
    ("POST", "/api/v1/me/mfa/start"),
    ("POST", "/api/v1/me/mfa/confirm"),
    ("POST", "/api/v1/me/mfa/recovery-codes"),
    ("POST", "/api/v1/me/mfa/disable"),
    ("POST", "/api/v1/me/delete"),
    ("DELETE", "/api/v1/me/github"),
}


def _open_to_suspended(method: str, path: str) -> bool:
    reads_own = method == "GET" and f"{path}/".startswith(("/api/v1/me/", "/api/v1/orders/"))
    return reads_own or (method, path) in _OPEN_ACCOUNT_CHANGES or path.startswith(_OPEN_TO_SUSPENDED)


def bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise ProblemError(401, "unauthenticated", "Sign in first.", {"WWW-Authenticate": "Bearer"})
    return token


class CoreAdapter(NoCore):
    def __init__(
        self, engine: Engine, erasure_modules: frozenset[str], provider: payments.PaymentProvider | None = None
    ) -> None:
        self._engine = engine
        self._erasure_modules = erasure_modules
        self._provider = provider

    def tasks(self) -> list[Task]:
        """What Person 4's worker repeats for us."""
        books = Task("payment-checks", timedelta(minutes=15), checks.run)
        provider = self._provider
        if provider is None:
            return [books]

        def reconcile(_: Session) -> None:  # it uses short transactions of its own
            orders.reconcile(self._engine, provider)

        return [Task("payments", timedelta(minutes=5), reconcile), books]

    def authenticate(self, request: Request) -> Principal:
        token = bearer(request)
        with Session(self._engine) as session:
            found = accounts.principal(session, token)
        if found is None:
            raise ProblemError(
                401, "unauthenticated", "Your session has ended. Sign in again.", {"WWW-Authenticate": "Bearer"}
            )
        user, status = found
        if status == "suspended" and not _open_to_suspended(request.method, request.url.path):
            raise ProblemError(403, "account_suspended", "Your account is suspended.")
        return user

    def release_audience(self, session: Session, project_id: UUID) -> Iterable[UUID]:
        return entitlements.audience(session, project_id)

    def owner_of(self, session: Session, target_type: TargetType, target_id: UUID) -> UUID | None:
        if target_type == "user":
            return session.scalar(select(User.user_id).where(User.user_id == target_id))
        if target_type == "project":  # only what customers have seen, so nobody can test which drafts exist
            seen = (Project.project_id == target_id) & Project.published_at.is_not(None)
            return session.scalar(select(Project.owner_id).where(seen))
        if target_type == "release":
            shown = (Release.release_id == target_id) & Release.published_at.is_not(None)
            return session.scalar(select(Project.owner_id).join(Release).where(shown))
        return None  # reviews do not exist yet

    def published_project(self, session: Session, project_id: UUID) -> PublishedProject | None:
        return catalogue.published_project(session, project_id)

    def published_projects(self, session: Session) -> Iterable[PublishedProject]:
        return catalogue.published_projects(session)

    def email_address(self, session: Session, user_id: UUID) -> str | None:
        return session.scalar(select(User.email).where(User.user_id == user_id, User.email_verified_at.is_not(None)))

    def consumers(self) -> list[Consumer]:
        """Carries out moderation decisions and finishes erasing accounts. Person 4's worker runs it."""

        def handle(session: Session, event: EventEnvelope) -> None:
            match event.event_type:
                case "moderation.case_decided":
                    if enforcement.apply(session, parse_payload(event, ModerationDecided)):
                        notifications.notify(session, self, event)
                case "moderation.appeal_decided":
                    if enforcement.reverse(session, parse_payload(event, AppealDecided)):
                        notifications.notify(session, self, event)
                case "user.data_erased":
                    done = parse_payload(event, ErasureCompleted)
                    accounts.erase(session, done.user_id, done.module, self._erasure_modules)

        types = {"moderation.case_decided", "moderation.appeal_decided", "user.data_erased"}
        return [Consumer(enforcement.CONSUMER, frozenset(types), handle)]


def create() -> CoreAdapter:
    settings = get_settings()
    engine = make_engine(settings.database_url.get_secret_value())
    return CoreAdapter(engine, settings.erasure_modules, payments.load(settings))
