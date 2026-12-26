"""Canonical business records. Person 1 owns these tables; other modules read them through a contract."""

from datetime import datetime
from typing import Any, get_args
from uuid import UUID, uuid4

from common_utils.db import Base
from event_contracts.payloads import ProjectStatus
from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column


def _one_of(column: str, *values: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN ({', '.join(repr(v) for v in values)})", name=column)


# --- accounts ---------------------------------------------------------------------------------------------------------


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Empty only after erasure. Always lower case, so one address cannot have two accounts.
    email: Mapped[str | None] = mapped_column(unique=True)
    password_hash: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="active", default="active")
    staff_role: Mapped[str | None]
    email_verified_at: Mapped[datetime | None]
    # Set when the person asked for deletion. A deactivated account without it can be opened again.
    deletion_requested_at: Mapped[datetime | None]
    erased_modules: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("status", "active", "suspended", "deactivated", "erased"),
        _one_of("staff_role", "moderator", "administrator"),
        CheckConstraint("email = lower(email)", name="email_lower"),
        CheckConstraint("status = 'erased' OR (email IS NOT NULL AND password_hash IS NOT NULL)", name="credentials"),
    )


class Token(Base):
    """Sessions and single-use links. Only a hash is stored, so a database leak does not hand out access."""

    __tablename__ = "user_tokens"

    token_hash: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"))
    purpose: Mapped[str]
    # The new address of an email change, the PKCE verifier of a GitHub link, or the encrypted secret of a new
    # authenticator.
    data: Mapped[str | None]
    # When this session passed the second factor. Without it, a session has no staff rights.
    mfa_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of(
            "purpose",
            "session",
            "device",
            "verify_email",
            "reset_password",
            "change_email",
            "mfa_challenge",
            "mfa_enroll",
            "github_link",
        ),
        Index(None, "user_id", "purpose"),
        Index(None, "expires_at"),
    )


class MfaFactor(Base):
    """A person's authenticator app."""

    __tablename__ = "mfa_factors"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    encrypted_secret: Mapped[str]
    # The 30-second step of the last accepted code. Only later codes are accepted, so none works twice.
    last_timecode: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class RecoveryCode(Base):
    """Unused codes for someone who lost their authenticator. Only hashes are stored."""

    __tablename__ = "mfa_recovery_codes"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("mfa_factors.user_id", ondelete="CASCADE"), primary_key=True)
    code_hash: Mapped[str] = mapped_column(primary_key=True)


class RateLimit(Base):
    """Attempts in the current window. The key is a keyed hash, so no address is stored."""

    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(primary_key=True)
    hits: Mapped[int]
    resets_at: Mapped[datetime] = mapped_column(index=True)


class GithubLink(Base):
    __tablename__ = "github_links"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    github_id: Mapped[str] = mapped_column(unique=True)
    login: Mapped[str]
    encrypted_token: Mapped[str]
    linked_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DeveloperProfile(Base):
    __tablename__ = "developer_profiles"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"), primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)
    display_name: Mapped[str]
    headline: Mapped[str] = mapped_column(server_default="")
    bio: Mapped[str] = mapped_column(server_default="")
    portfolio_url: Mapped[str | None]
    social_links: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    links: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    is_public: Mapped[bool] = mapped_column(server_default="true")
    verification: Mapped[str] = mapped_column(server_default="unverified", default="unverified")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("verification", "unverified", "verified", "rejected"),
        CheckConstraint("username = lower(username)", name="username_lower"),
    )


class VerificationRecord(Base):
    """Why a developer is, or is not, shown as verified."""

    __tablename__ = "developer_verifications"

    verification_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("developer_profiles.user_id"), index=True)
    result: Mapped[str]
    method: Mapped[str]
    # The link that was checked. The profile stops being verified when it no longer shows it.
    claim: Mapped[str | None]
    evidence: Mapped[str]
    decided_by: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    decided_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (_one_of("result", "unverified", "verified", "rejected"),)


class Suspension(Base):
    """A moderation decision that was carried out here. It stops a second run and lets an appeal restore the account."""

    __tablename__ = "account_suspensions"

    decision_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"), index=True)
    # Empty when the account was not suspended: it was already closed for good, or the appeal won first.
    previous_status: Mapped[str | None]
    # Whether this decision still keeps the account suspended.
    holds: Mapped[bool] = mapped_column(server_default="false", default=False)
    reversed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


# --- projects ---------------------------------------------------------------------------------------------------------


class Project(Base):
    """One piece of software, as customers see it. Changes to it wait in `pending_changes` once it has been live.

    The row is never deleted: releases, purchases and the audit log need the ID after the owner is gone.
    """

    __tablename__ = "projects"

    project_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("developer_profiles.user_id"), index=True)
    slug: Mapped[str] = mapped_column(unique=True)
    title: Mapped[str]
    summary: Mapped[str] = mapped_column(server_default="", default="")
    description: Mapped[str] = mapped_column(server_default="", default="")
    category: Mapped[str | None]
    project_type: Mapped[str | None]
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    platforms: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    visibility: Mapped[str] = mapped_column(server_default="public", default="public")
    status: Mapped[str] = mapped_column(server_default="draft", default="draft")
    pending_changes: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}", default=dict)
    # Counts changes to the text, so that nobody submits or analyses a version they have not seen.
    revision: Mapped[int] = mapped_column(server_default="1", default=1)
    ai_allowed: Mapped[bool] = mapped_column(server_default="false", default=False)
    published_at: Mapped[datetime | None]
    last_published_at: Mapped[datetime | None]
    # Set when the owner's account is erased. Nobody can change the project from then on.
    closed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        _one_of("status", *get_args(ProjectStatus)),
        _one_of("visibility", "public", "unlisted"),
        CheckConstraint(
            "status <> 'published' OR (published_at IS NOT NULL AND last_published_at IS NOT NULL AND summary <> '' "
            "AND description <> '' AND category IS NOT NULL AND project_type IS NOT NULL)",
            name="published_is_complete",
        ),
        CheckConstraint("closed_at IS NULL OR status IN ('archived', 'suspended')", name="closed_is_offline"),
        Index("ix_projects_catalogue", "last_published_at", postgresql_where=text("status = 'published'")),
    )


class Collaborator(Base):
    __tablename__ = "project_collaborators"

    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("developer_profiles.user_id"), primary_key=True, index=True)
    role: Mapped[str]
    joined_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (_one_of("role", "editor", "viewer"),)


class Invitation(Base):
    """An open invitation. Answering or withdrawing it deletes it, so it cannot be used twice."""

    __tablename__ = "project_invitations"

    invitation_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("developer_profiles.user_id"), index=True)
    role: Mapped[str]
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (UniqueConstraint("project_id", "user_id"), _one_of("role", "editor", "viewer"))


# --- publishing -------------------------------------------------------------------------------------------------------


class ArtifactReport(Base):
    """What Person 3 found out about one file. The file itself and the full reports stay with them."""

    __tablename__ = "artifact_reports"

    artifact_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    sha256: Mapped[str]
    scan_state: Mapped[str]
    build_state: Mapped[str]
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reported_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("scan_state", "pending", "passed", "failed", "error", "unsupported"),
        _one_of("build_state", "pending", "passed", "failed", "error", "unsupported"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
    )


class Release(Base):
    """A version of a project. Fixed once it is published."""

    __tablename__ = "releases"

    release_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id))
    version_label: Mapped[str]
    notes: Mapped[str] = mapped_column(server_default="", default="")
    # One file belongs to one version. Its checks stay in the report, because they change later.
    artifact_id: Mapped[UUID | None] = mapped_column(ForeignKey(ArtifactReport.artifact_id), unique=True)
    declared_systems: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    has_components: Mapped[bool | None]
    component_licences: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    # withdrawn: no new customers, the others keep it. suspended: nobody can download it.
    status: Mapped[str] = mapped_column(server_default="draft", default="draft")
    published_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("status", "draft", "published", "withdrawn", "suspended"),
        CheckConstraint(
            "status = 'draft' OR (published_at IS NOT NULL AND artifact_id IS NOT NULL)", name="published_has_file"
        ),
        # Capitals do not make another version.
        Index("uq_releases_version", "project_id", func.lower(text("version_label")), unique=True),
    )


class Offer(Base):
    """What customers get, the price and the licence. Fixed once it is active: a new price is a new offer."""

    __tablename__ = "offers"

    offer_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    status: Mapped[str] = mapped_column(server_default="draft", default="draft")
    kind: Mapped[str]
    name: Mapped[str]
    amount_minor: Mapped[int]
    currency: Mapped[str]
    billing: Mapped[str]
    licence_code: Mapped[str]
    licence_version: Mapped[str] = mapped_column(server_default="", default="")
    licence_text: Mapped[str] = mapped_column(server_default="", default="")
    max_users: Mapped[int | None]
    update_months: Mapped[int | None] = mapped_column(comment="Later versions included. 0: none, empty: all")
    support: Mapped[str] = mapped_column(server_default="", default="")
    hosted_url: Mapped[str | None]
    replaces_offer_id: Mapped[UUID | None] = mapped_column(ForeignKey("offers.offer_id"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    activated_at: Mapped[datetime | None]
    retired_at: Mapped[datetime | None]

    __table_args__ = (
        _one_of("status", "draft", "active", "retired"),
        _one_of("kind", "hosted", "source_code"),
        _one_of("billing", "once", "monthly", "yearly"),
        CheckConstraint("amount_minor >= 0", name="amount"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        CheckConstraint("kind = 'hosted' OR (billing = 'once' AND hosted_url IS NULL)", name="source_code_once"),
        CheckConstraint("status <> 'active' OR activated_at IS NOT NULL", name="active_since"),
    )


OPEN_SUBMISSION = ("submitted", "under_review", "approved")


class Submission(Base):
    """One request to publish: exactly what was reviewed, and what the reviewer decided."""

    __tablename__ = "submissions"

    submission_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id))
    number: Mapped[int]
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    artifact_id: Mapped[UUID | None] = mapped_column(ForeignKey(ArtifactReport.artifact_id))
    release_id: Mapped[UUID | None] = mapped_column(ForeignKey(Release.release_id))
    release: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    offers: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]", default=list)
    # What the reviewer has to look at and accept, see licences.flags.
    flags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    status: Mapped[str] = mapped_column(server_default="submitted", default="submitted")
    submitted_by: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.user_id"))
    reason_code: Mapped[str | None]
    note: Mapped[str] = mapped_column(server_default="", default="", comment="Shown to the team")
    evidence: Mapped[str] = mapped_column(server_default="", default="", comment="Only for staff")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    decided_at: Mapped[datetime | None]
    published_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("project_id", "number"),
        _one_of("status", *OPEN_SUBMISSION, "changes_requested", "rejected", "published", "withdrawn"),
        Index(
            "uq_submissions_open",
            "project_id",
            unique=True,
            postgresql_where=text("status IN ('submitted', 'under_review', 'approved')"),
        ),
        Index("ix_submissions_queue", "status", "created_at"),
    )


class Restriction(Base):
    """A moderation decision about a project or a version that was carried out here. Its ID stops a second run."""

    __tablename__ = "project_restrictions"

    restriction_id: Mapped[UUID] = mapped_column(primary_key=True, comment="The decision, unless made by hand")
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    release_id: Mapped[UUID | None] = mapped_column(ForeignKey(Release.release_id), comment="Empty: the whole project")
    action: Mapped[str]
    by_hand: Mapped[bool] = mapped_column(server_default="false", default=False)
    # Empty when there was nothing to do, or the appeal won first.
    previous_status: Mapped[str | None]
    holds: Mapped[bool] = mapped_column(server_default="false", default=False)
    reversed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (_one_of("action", "suspend_project", "request_changes", "revoke_access"),)


class AnalysisRun(Base):
    """One analysis by Person 2. It changes nothing by itself."""

    __tablename__ = "analysis_runs"

    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    revision: Mapped[int]
    source: Mapped[str]
    outcome: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (_one_of("outcome", "passed", "failed", "error"),)


class Proposal(Base):
    """A value suggested by AI. It reaches the project only when a person accepts it."""

    __tablename__ = "proposals"

    proposal_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey(AnalysisRun.run_id))
    field: Mapped[str]
    value: Mapped[Any] = mapped_column(JSONB)
    confidence: Mapped[float]
    evidence: Mapped[list[str]] = mapped_column(ARRAY(Text))
    status: Mapped[str] = mapped_column(server_default="pending", default="pending")
    accepted_value: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    decided_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.user_id"))
    decided_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("run_id", "field"),
        _one_of("status", "pending", "accepted", "rejected", "superseded"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence"),
    )


class Question(Base):
    """Something the analysis could not find out. The answer is a statement by the developer, not evidence."""

    __tablename__ = "clarification_questions"

    question_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey(AnalysisRun.run_id))
    text: Mapped[str]
    required: Mapped[bool]
    answer: Mapped[str | None]
    answered_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.user_id"))
    answered_at: Mapped[datetime | None]

    __table_args__ = (UniqueConstraint("run_id", "text"),)


# --- orders -----------------------------------------------------------------------------------------------------------


class Order(Base):
    __tablename__ = "orders"

    order_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    buyer_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    status: Mapped[str] = mapped_column(server_default="pending", default="pending")
    currency: Mapped[str]
    total_minor: Mapped[int] = mapped_column(BigInteger)
    idempotency_key: Mapped[str]
    # Empty when nothing is due. The references are the provider's checkout and the one charge that paid the order.
    provider: Mapped[str | None]
    provider_ref: Mapped[str | None]
    payment_ref: Mapped[str | None]
    checkout_url: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime]
    paid_at: Mapped[datetime | None]
    refunded_minor: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)
    payment_failed_at: Mapped[datetime | None]
    checked_at: Mapped[datetime | None] = mapped_column(comment="When the provider was last asked about it")

    __table_args__ = (
        UniqueConstraint("buyer_id", "idempotency_key"),
        UniqueConstraint("provider", "provider_ref"),
        UniqueConstraint("provider", "payment_ref"),
        _one_of("status", "pending", "paid", "expired", "cancelled", "refunded"),
        CheckConstraint("total_minor >= 0", name="total"),
        CheckConstraint("refunded_minor BETWEEN 0 AND total_minor", name="refunded"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        CheckConstraint("status <> 'paid' OR paid_at IS NOT NULL", name="paid_since"),
        CheckConstraint("status <> 'paid' OR total_minor = 0 OR payment_ref IS NOT NULL", name="paid_with"),
        Index("ix_orders_buyer", "buyer_id", "created_at"),
        Index("ix_orders_open", "created_at", postgresql_where=text("status <> 'paid'")),
    )


class OrderLine(Base):
    """What was ordered, on the terms of that moment. The database refuses to change or delete it."""

    __tablename__ = "order_items"

    order_item_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey(Order.order_id))
    offer_id: Mapped[UUID] = mapped_column(ForeignKey(Offer.offer_id), index=True)
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    release_id: Mapped[UUID | None] = mapped_column(ForeignKey(Release.release_id))
    seller_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    project_title: Mapped[str]
    offer_name: Mapped[str]
    version_label: Mapped[str | None]
    sha256: Mapped[str | None]
    kind: Mapped[str]
    billing: Mapped[str]
    amount_minor: Mapped[int]
    commission_minor: Mapped[int]
    licence_code: Mapped[str]
    licence_version: Mapped[str]
    licence_text: Mapped[str]
    max_users: Mapped[int | None]
    update_months: Mapped[int | None]
    support: Mapped[str]

    __table_args__ = (
        UniqueConstraint("order_id", "offer_id"),
        CheckConstraint("amount_minor >= 0 AND commission_minor BETWEEN 0 AND amount_minor", name="amounts"),
    )


class PaymentEvent(Base):
    """What the provider told us about a payment, and what we made of it. No card or personal details."""

    __tablename__ = "payment_events"

    payment_event_id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    provider: Mapped[str]
    provider_event_id: Mapped[str]
    event_type: Mapped[str]
    # Empty when no order of ours has the ID in the message.
    order_id: Mapped[UUID | None] = mapped_column(ForeignKey(Order.order_id), index=True)
    payment_ref: Mapped[str]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str]
    outcome: Mapped[str]
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())
    solved_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("provider", "provider_event_id"),
        Index("ix_payment_events_payment", "provider", "payment_ref"),
    )


class Entitlement(Base):
    """Someone may download a version, and newer ones within the update period."""

    __tablename__ = "entitlements"

    entitlement_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    project_id: Mapped[UUID] = mapped_column(ForeignKey(Project.project_id), index=True)
    offer_id: Mapped[UUID] = mapped_column(ForeignKey(Offer.offer_id))
    # One paid item gives access once.
    order_item_id: Mapped[UUID] = mapped_column(ForeignKey(OrderLine.order_item_id), unique=True)
    release_id: Mapped[UUID] = mapped_column(ForeignKey(Release.release_id), comment="The version that was bought")
    updates_until: Mapped[datetime | None] = mapped_column(comment="Empty: all later versions")
    status: Mapped[str] = mapped_column(server_default="active", default="active")
    revoked_at: Mapped[datetime | None]
    revoked_reason: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("status", "active", "revoked"),
        CheckConstraint("(status = 'revoked') = (revoked_at IS NOT NULL)", name="revoked_since"),
        Index("ix_entitlements_user", "user_id", "created_at"),
        Index("uq_entitlements_offer", "user_id", "offer_id", unique=True, postgresql_where=text("status = 'active'")),
    )


class Download(Base):
    """One permission to download a file. Whether it was used is in Person 3's `artifact.downloaded`."""

    __tablename__ = "downloads"

    download_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"), index=True)
    release_id: Mapped[UUID] = mapped_column(ForeignKey(Release.release_id))
    artifact_id: Mapped[UUID] = mapped_column(ForeignKey(ArtifactReport.artifact_id))
    entitlement_id: Mapped[UUID | None] = mapped_column(ForeignKey(Entitlement.entitlement_id), index=True)
    via: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("via", "entitled", "team", "staff"),
        CheckConstraint("(via = 'entitled') = (entitlement_id IS NOT NULL)", name="entitled_by"),
    )


class Refund(Base):
    __tablename__ = "refunds"

    refund_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey(Order.order_id))
    kind: Mapped[str] = mapped_column(server_default="refund", default="refund")
    status: Mapped[str] = mapped_column(server_default="requested", default="requested")
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    # Empty when an administrator, the provider or a bank started it.
    requested_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.user_id"))
    reason: Mapped[str] = mapped_column(server_default="", default="")
    answer: Mapped[str] = mapped_column(server_default="", default="")
    decided_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.user_id"))
    decided_at: Mapped[datetime | None]
    provider_ref: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    completed_at: Mapped[datetime | None]

    __table_args__ = (
        _one_of("kind", "refund", "chargeback"),
        _one_of("status", "requested", "approved", "rejected", "failed", "completed"),
        CheckConstraint("amount_minor > 0", name="amount"),
        UniqueConstraint("order_id", "kind", "provider_ref"),
        Index("uq_refunds_open", "order_id", unique=True, postgresql_where=text("status IN ('requested', 'approved')")),
        Index("ix_refunds_status", "status", "created_at"),
    )


class RefundItem(Base):
    __tablename__ = "refund_items"

    refund_id: Mapped[UUID] = mapped_column(ForeignKey(Refund.refund_id), primary_key=True)
    order_item_id: Mapped[UUID] = mapped_column(ForeignKey(OrderLine.order_item_id), primary_key=True)
    amount_minor: Mapped[int]

    __table_args__ = (CheckConstraint("amount_minor > 0", name="amount"),)


class Dispute(Base):
    """A buyer asked their bank for the money back. The bank decides."""

    __tablename__ = "disputes"

    dispute_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey(Order.order_id))
    provider_ref: Mapped[str]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str]
    opened_at: Mapped[datetime]
    closed_at: Mapped[datetime | None]

    __table_args__ = (UniqueConstraint("order_id", "provider_ref"), _one_of("status", "open", "won", "lost"))


class Payout(Base):
    """A transfer to a seller that was made at the provider. This records it and moves nothing."""

    __tablename__ = "payouts"

    payout_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    seller_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"), index=True)
    currency: Mapped[str]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    reference: Mapped[str] = mapped_column(unique=True)
    paid_at: Mapped[datetime]
    recorded_by: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("amount_minor > 0", name="amount"),)


class LedgerEntry(Base):
    """What sellers are owed, and our commission. The database refuses to change or delete entries."""

    __tablename__ = "seller_ledger"

    entry_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    seller_id: Mapped[UUID] = mapped_column(ForeignKey("users.user_id"))
    order_item_id: Mapped[UUID | None] = mapped_column(ForeignKey(OrderLine.order_item_id))
    refund_id: Mapped[UUID | None] = mapped_column(ForeignKey(Refund.refund_id))
    payout_id: Mapped[UUID | None] = mapped_column(ForeignKey(Payout.payout_id), unique=True)
    entry: Mapped[str]
    currency: Mapped[str]
    gross_minor: Mapped[int] = mapped_column(BigInteger)
    commission_minor: Mapped[int] = mapped_column(BigInteger)
    net_minor: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        _one_of("entry", "sale", "refund", "payout"),
        CheckConstraint("entry = 'payout' OR net_minor = gross_minor - commission_minor", name="adds_up"),
        CheckConstraint(
            "(entry = 'payout') = (payout_id IS NOT NULL) AND (entry = 'payout') = (order_item_id IS NULL) "
            "AND (entry = 'refund') = (refund_id IS NOT NULL)",
            name="source",
        ),
        UniqueConstraint("refund_id", "order_item_id"),
        Index("uq_seller_ledger_sale", "order_item_id", unique=True, postgresql_where=text("entry = 'sale'")),
        Index("ix_seller_ledger_seller", "seller_id", "currency"),
    )
