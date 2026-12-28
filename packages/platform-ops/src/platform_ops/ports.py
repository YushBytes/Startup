"""What this module needs from Person 1's core platform.

Person 1 implements `CorePlatform` once and points the CORE_ADAPTER setting at it. Everything here reads through the
session it is given, so it sees committed business data and never keeps a second copy as the authority.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from importlib import import_module
from typing import Literal, Protocol
from uuid import UUID

from common_utils.web import ProblemError
from event_contracts.payloads import OfferKind, TargetType
from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

Role = Literal["customer", "developer", "moderator", "administrator"]


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    roles: frozenset[Role]

    @property
    def is_moderator(self) -> bool:
        return bool(self.roles & {"moderator", "administrator"})

    @property
    def is_administrator(self) -> bool:
        return "administrator" in self.roles


class PublishedProject(BaseModel):
    """The public, confirmed catalogue fields of a project that customers may currently see."""

    model_config = ConfigDict(frozen=True)

    project_id: UUID
    title: str
    summary: str
    description: str
    category: str
    project_type: str
    tags: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    distributions: tuple[OfferKind, ...] = ()
    is_free: bool
    developer_name: str
    published_at: datetime
    updated_at: datetime


class CorePlatform(Protocol):
    def authenticate(self, request: Request) -> Principal:
        """Return the verified caller, or raise ProblemError(401, ...)."""

    def published_project(self, session: Session, project_id: UUID) -> PublishedProject | None:
        """None when the project does not exist or is not publicly visible."""

    def published_projects(self, session: Session) -> Iterable[PublishedProject]: ...

    def owner_of(self, session: Session, target_type: TargetType, target_id: UUID) -> UUID | None:
        """The user responsible for a project, release or review; for a user, that user."""

    def email_address(self, session: Session, user_id: UUID) -> str | None:
        """None when the account is gone or its address is not verified."""

    def release_audience(self, session: Session, project_id: UUID) -> Iterable[UUID]:
        """Users with a currently valid entitlement to the project."""


class NoCore:
    """Used until Person 1's adapter exists. Nobody can sign in and the catalogue is empty."""

    def authenticate(self, request: Request) -> Principal:
        raise ProblemError(401, "unauthenticated", "Sign-in is not connected yet.")

    def published_project(self, session: Session, project_id: UUID) -> PublishedProject | None:
        return None

    def published_projects(self, session: Session) -> Iterable[PublishedProject]:
        return ()

    def owner_of(self, session: Session, target_type: TargetType, target_id: UUID) -> UUID | None:
        return None

    def email_address(self, session: Session, user_id: UUID) -> str | None:
        return None

    def release_audience(self, session: Session, project_id: UUID) -> Iterable[UUID]:
        return ()


def load_core(path: str) -> CorePlatform:
    """Load `package.module:factory` and call the factory."""
    module, _, name = path.partition(":")
    factory: Callable[[], CorePlatform] = getattr(import_module(module), name)
    return factory()
