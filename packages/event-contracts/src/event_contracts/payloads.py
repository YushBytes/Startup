"""Event payloads.

Payloads are thin: identifiers and enumerated states only. No names, emails, free text, tokens or code. A
consumer that needs more reads it from the owning module. See docs/contracts/events.md.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
VersionLabel = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")]
OfferKind = Literal["hosted", "source_code"]
ProjectStatus = Literal[
    "draft",
    "submitted",
    "under_review",
    "changes_requested",
    "approved",
    "published",
    "rejected",
    "suspended",
    "archived",
]
CollaboratorRole = Literal["editor", "viewer"]
Outcome = Literal["passed", "failed", "error"]
TargetType = Literal["project", "release", "review", "user"]
ModerationAction = Literal[
    "none", "request_changes", "suspend_project", "remove_review", "revoke_access", "suspend_user"
]


class Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class UserRef(Payload):
    user_id: UUID


class UserStatusChanged(Payload):
    user_id: UUID
    from_status: Code
    to_status: Code


class ProjectRef(Payload):
    project_id: UUID
    owner_id: UUID


class ProjectInvitation(ProjectRef):
    invitation_id: UUID
    user_id: UUID


class ProjectMembershipChanged(ProjectRef):
    """The person's role from now on. None: they no longer work on the project."""

    user_id: UUID
    role: CollaboratorRole | None


class ProjectStatusChanged(ProjectRef):
    from_status: ProjectStatus
    to_status: ProjectStatus
    reason_code: Code | None = None


class ReleasePublished(ProjectRef):
    release_id: UUID
    version_label: VersionLabel


class OrderItem(Payload):
    project_id: UUID
    offer_kind: OfferKind
    amount_minor: int = Field(ge=0, description="Amount in the currency's minor unit, e.g. paise or cents")


class OrderPaid(Payload):
    order_id: UUID
    buyer_id: UUID
    currency: Currency
    items: tuple[OrderItem, ...] = Field(min_length=1, max_length=100)


class OrderRefunded(OrderPaid):
    """`items` holds only the refunded items and amounts."""

    refund_id: UUID


class OrderDisputed(OrderPaid):
    """`items` holds only the disputed items and amounts."""

    dispute_id: UUID


class EntitlementChanged(Payload):
    entitlement_id: UUID
    user_id: UUID
    project_id: UUID
    offer_kind: OfferKind


class ArtifactRef(Payload):
    artifact_id: UUID
    project_id: UUID
    release_id: UUID | None = None


class ArtifactChecked(ArtifactRef):
    outcome: Outcome


class ArtifactDownloaded(ArtifactRef):
    user_id: UUID


class CompatibilityChecked(Payload):
    project_id: UUID
    user_id: UUID | None = None
    verdict: Literal["compatible", "likely_compatible", "incompatible", "unknown"]


class AnalysisRequested(Payload):
    project_id: UUID


class AnalysisCompleted(Payload):
    run_id: UUID
    project_id: UUID
    outcome: Outcome


class NotificationRef(Payload):
    notification_id: UUID


class ModerationDecided(Payload):
    case_id: UUID
    decision_id: UUID
    target_type: TargetType
    target_id: UUID
    action: ModerationAction
    reason_code: Code


class AppealDecided(Payload):
    """On `overturned`, the module that applied `action` must reverse it."""

    case_id: UUID
    decision_id: UUID
    target_type: TargetType
    target_id: UUID
    action: ModerationAction
    outcome: Literal["upheld", "overturned"]


class ErasureCompleted(Payload):
    user_id: UUID
    module: Code
