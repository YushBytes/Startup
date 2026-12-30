"""This module's tables. The files themselves are in the storage, never in the database."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from common_utils.db import Base
from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from artifact_processing.storage import Key


class Artifact(Base):
    """One uploaded file. Its bytes never change, so its ID and checksum always belong together.

    `status` says how far the processing is, and `scan_state` what it found. They are the words of Person 1's contract.
    """

    __tablename__ = "artifacts"

    artifact_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID]
    filename: Mapped[str]
    archive_format: Mapped[str]
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="queued")
    scan_state: Mapped[str] = mapped_column(server_default="pending")
    # Counts every start. A worker that was overtaken finds another number and leaves the result alone.
    run: Mapped[int] = mapped_column(server_default="0")
    result_run: Mapped[int | None]  # the run that `scan_state` comes from
    attempts: Mapped[int] = mapped_column(server_default="0")
    next_run_at: Mapped[datetime | None] = mapped_column(server_default=func.now())  # None: nothing to do
    lease_until: Mapped[datetime | None]
    problem: Mapped[str | None]  # a code, never a quotation from the file
    reported: Mapped[bool] = mapped_column(server_default="false")  # whether Person 1 knows the present state
    changed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    scanned_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("project_id", "sha256"),
        CheckConstraint("status IN ('queued', 'processing', 'completed', 'failed')", name="status"),
        CheckConstraint("scan_state IN ('pending', 'passed', 'failed', 'error', 'unsupported')", name="scan_state"),
        CheckConstraint("scan_state <> 'passed' OR result_run IS NOT NULL", name="passed_has_result"),
        Index("ix_artifacts_due", "next_run_at", postgresql_where=text("next_run_at IS NOT NULL")),
        Index("ix_artifacts_unreported", "changed_at", postgresql_where=text("NOT reported")),
    )

    @property
    def key(self) -> Key:
        return Key(self.artifact_id, self.sha256)


class ArtifactCheck(Base):
    """What one check found in one run. Earlier runs stay, as evidence for what was known when."""

    __tablename__ = "artifact_checks"

    artifact_id: Mapped[UUID] = mapped_column(ForeignKey(Artifact.artifact_id), primary_key=True)
    run: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str]
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    checked_at: Mapped[datetime]

    __table_args__ = (CheckConstraint("status IN ('pass', 'fail', 'warning', 'error', 'skipped')", name="status"),)


class SandboxRun(Base):
    """One attempt to install and build a file on a machine of its own. It stays as evidence."""

    __tablename__ = "sandbox_runs"

    run_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    artifact_id: Mapped[UUID] = mapped_column(ForeignKey(Artifact.artifact_id))
    sha256: Mapped[str]
    recipe: Mapped[str]
    recipe_version: Mapped[str]
    image: Mapped[dict[str, Any]] = mapped_column(JSONB)
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(server_default="queued")
    reason: Mapped[str] = mapped_column(server_default="")
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    cancel_requested: Mapped[bool] = mapped_column(server_default="false")
    step: Mapped[int] = mapped_column(server_default="0")  # counts every claim, like `run` above
    attempts: Mapped[int] = mapped_column(server_default="0")
    next_step_at: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_until: Mapped[datetime | None]
    deadline_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    cleaned_at: Mapped[datetime | None]  # when its machine was gone for certain

    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'starting', 'running', 'succeeded', 'failed', 'timed_out', 'out_of_resources', "
            "'cancelled', 'unavailable', 'error')",
            name="state",
        ),
        CheckConstraint("(state IN ('queued', 'starting', 'running')) = (finished_at IS NULL)", name="final_has_time"),
        Index("ix_sandbox_runs_artifact", "artifact_id", "created_at"),
        Index("ix_sandbox_runs_due", "next_step_at", postgresql_where=text("cleaned_at IS NULL")),
        Index("uq_sandbox_runs_active", "artifact_id", unique=True, postgresql_where=text("finished_at IS NULL")),
    )
