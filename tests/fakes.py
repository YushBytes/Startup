"""A stand-in for Person 1's core platform."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from common_utils.web import ProblemError
from event_contracts.payloads import TargetType
from fastapi import Request
from platform_ops.ports import Principal, PublishedProject, Role
from sqlalchemy.orm import Session


def project(title: str = "Invoice Kit", **changes: object) -> PublishedProject:
    fields: dict[str, object] = {
        "project_id": uuid4(),
        "title": title,
        "summary": "",
        "description": "",
        "category": "finance",
        "project_type": "library",
        "is_free": True,
        "developer_name": "asha",
        "published_at": datetime(2026, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    return PublishedProject.model_validate(fields | changes)


@dataclass
class FakeCore:
    projects: dict[UUID, PublishedProject] = field(default_factory=dict)
    owners: dict[UUID, UUID] = field(default_factory=dict)
    emails: dict[UUID, str] = field(default_factory=dict)
    audience: list[UUID] = field(default_factory=list)

    def add(self, *projects: PublishedProject) -> None:
        self.projects |= {p.project_id: p for p in projects}

    def authenticate(self, request: Request) -> Principal:
        """Test-only: trusts a header. Never copy this into a real adapter."""
        header = request.headers.get("X-Test-User")
        if header is None:
            raise ProblemError(401, "unauthenticated", "Sign in first.")
        user_id, _, roles = header.partition(":")
        return Principal(UUID(user_id), frozenset(cast(list[Role], roles.split(","))))

    def published_project(self, session: Session, project_id: UUID) -> PublishedProject | None:
        return self.projects.get(project_id)

    def published_projects(self, session: Session) -> Iterable[PublishedProject]:
        return list(self.projects.values())

    def owner_of(self, session: Session, target_type: TargetType, target_id: UUID) -> UUID | None:
        return target_id if target_type == "user" else self.owners.get(target_id)

    def email_address(self, session: Session, user_id: UUID) -> str | None:
        return self.emails.get(user_id)

    def release_audience(self, session: Session, project_id: UUID) -> Iterable[UUID]:
        return self.audience
