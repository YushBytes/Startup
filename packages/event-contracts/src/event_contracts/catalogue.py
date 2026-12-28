"""Every event the platform may publish, keyed by (name, schema version)."""

from dataclasses import dataclass
from enum import StrEnum

from event_contracts import payloads as p


class Producer(StrEnum):
    CORE = "core-api"
    AI = "ai-intelligence"
    ARTIFACT = "artifact-processing"
    PLATFORM = "platform-ops"


@dataclass(frozen=True)
class EventSpec:
    name: str
    version: int
    producer: Producer
    payload: type[p.Payload]
    meaning: str


_SPECS = [
    # Person 1
    EventSpec("user.registered", 1, Producer.CORE, p.UserRef, "Account created"),
    EventSpec("user.status_changed", 1, Producer.CORE, p.UserStatusChanged, "Account status changed"),
    EventSpec("user.deletion_requested", 1, Producer.CORE, p.UserRef, "User asked for data erasure"),
    EventSpec("project.created", 1, Producer.CORE, p.ProjectRef, "Project record created"),
    EventSpec("project.updated", 1, Producer.CORE, p.ProjectRef, "Catalogue fields changed"),
    EventSpec("project.invitation_created", 1, Producer.CORE, p.ProjectInvitation, "Someone was invited"),
    EventSpec("project.membership_changed", 1, Producer.CORE, p.ProjectMembershipChanged, "Collaborator changed"),
    EventSpec("project.status_changed", 1, Producer.CORE, p.ProjectStatusChanged, "Lifecycle transition"),
    EventSpec("analysis.requested", 1, Producer.CORE, p.AnalysisRequested, "The team asked for AI suggestions"),
    EventSpec("release.published", 1, Producer.CORE, p.ReleasePublished, "Version became available"),
    EventSpec("order.paid", 1, Producer.CORE, p.OrderPaid, "Payment confirmed by the provider"),
    EventSpec("order.refunded", 1, Producer.CORE, p.OrderRefunded, "Full or partial refund confirmed"),
    EventSpec("order.disputed", 1, Producer.CORE, p.OrderDisputed, "Dispute or chargeback opened"),
    EventSpec("entitlement.granted", 1, Producer.CORE, p.EntitlementChanged, "Access granted"),
    EventSpec("entitlement.revoked", 1, Producer.CORE, p.EntitlementChanged, "Access removed"),
    # Person 2
    EventSpec("analysis.completed", 1, Producer.AI, p.AnalysisCompleted, "Project analysis run finished"),
    # Person 3
    EventSpec("artifact.uploaded", 1, Producer.ARTIFACT, p.ArtifactRef, "Upload stored and checksummed"),
    EventSpec("artifact.scan_completed", 1, Producer.ARTIFACT, p.ArtifactChecked, "Security scan finished"),
    EventSpec("artifact.build_completed", 1, Producer.ARTIFACT, p.ArtifactChecked, "Sandbox build finished"),
    EventSpec("artifact.downloaded", 1, Producer.ARTIFACT, p.ArtifactDownloaded, "Entitled download served"),
    EventSpec("compatibility.checked", 1, Producer.ARTIFACT, p.CompatibilityChecked, "Verdict returned"),
    # Person 4
    EventSpec("notification.email_requested", 1, Producer.PLATFORM, p.NotificationRef, "Email is due"),
    EventSpec("moderation.case_decided", 1, Producer.PLATFORM, p.ModerationDecided, "Case decided"),
    EventSpec("moderation.appeal_decided", 1, Producer.PLATFORM, p.AppealDecided, "Appeal decided"),
    EventSpec("user.data_erased", 1, Producer.PLATFORM, p.ErasureCompleted, "A module finished erasure"),
]

CATALOGUE: dict[tuple[str, int], EventSpec] = {(s.name, s.version): s for s in _SPECS}
