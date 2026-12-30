"""From an uploaded file to a result that Person 1 knows.

`advance` brings one file as far as it can come now: it scans when a scan is due, then reports what is not reported yet.
It can be called at any time, twice, or by two workers. A run is claimed in a transaction of its own, the scan holds no
transaction, and only the run that still owns the claim may write the result.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import IO
from uuid import UUID

from common_utils.logs import describe_exception
from common_utils.web import ProblemError
from event_contracts import EventEnvelope, parse_payload
from event_contracts.payloads import ArtifactChecked, ArtifactRef, Outcome
from platform_ops import outbox
from platform_ops.worker import Consumer
from prometheus_client import Counter
from sqlalchemy import ColumnElement, Engine, and_, func, or_, select, update
from sqlalchemy.orm import Session

from artifact_processing import compatibility, core_client
from artifact_processing.archive import Limits, RefusedError, TooSlowError, UnsupportedError
from artifact_processing.checks import Check, Finding, ScanState, counts, finished, guarded, tools, unfinished, verdict
from artifact_processing.core_client import CoreClient, ReportRefusedError
from artifact_processing.dependencies import Dependencies
from artifact_processing.execution import Execution
from artifact_processing.facts import Inspection
from artifact_processing.facts import load as load_facts
from artifact_processing.inspector import InspectionError, inspect_apart
from artifact_processing.models import Artifact, ArtifactCheck
from artifact_processing.pattern_rules import VERSION as PATTERNS_VERSION
from artifact_processing.scanners import MalwareScanner, VulnerabilityScanner
from artifact_processing.secret_rules import VERSION as SECRETS_VERSION
from artifact_processing.storage import Storage, checksum

log = logging.getLogger(__name__)

MISMATCHES = Counter("artifact_checksum_mismatches_total", "Stored files that are not what was uploaded")
RUNS = Counter("scanner_runs_total", "Runs of a scanner", ["scanner", "outcome"])

MAX_ATTEMPTS = 5
# Longer than all time limits of one scan together: inspection, ClamAV and OSV.
LEASE = timedelta(minutes=20)
RETRY = timedelta(minutes=1)  # doubles with each attempt
RESCAN_RETRY = timedelta(hours=1)
PER_ROUND = 5

ARCHIVE_VERSION = "1"


@dataclass(frozen=True)
class Pipeline:
    engine: Engine
    storage: Storage
    core: CoreClient
    limits: Limits
    malware: MalwareScanner | None = None
    vulnerabilities: VulnerabilityScanner | None = None
    optional: frozenset[str] = frozenset()
    rescan_after: timedelta | None = None
    execution: Execution | None = None
    systems: tuple[compatibility.SystemProfile, ...] = ()  # what the public page says something about
    wake: threading.Event = field(default_factory=threading.Event)  # there may be something to do
    stopping: threading.Event = field(default_factory=threading.Event)

    def advance(self, artifact_id: UUID) -> None:
        claimed = self._claim(artifact_id)
        if claimed is not None:
            if claimed.attempts > MAX_ATTEMPTS:
                # Every attempt ended without a result, so something in the file stops the worker itself.
                self._finish(claimed, [], None)
            else:
                self._finish(claimed, *self._scan(claimed))
        self.report(artifact_id)

    # --- one run ---

    def _claim(self, artifact_id: UUID) -> Artifact | None:
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            due = select(Artifact).where(Artifact.artifact_id == artifact_id, _due())
            found = session.scalar(due.with_for_update(skip_locked=True))
            if found is None:
                return None
            found.status, found.run, found.attempts = "processing", found.run + 1, found.attempts + 1
            found.lease_until = session.scalar(select(func.now() + LEASE))
            session.flush()
            return found

    def _scan(self, artifact: Artifact) -> tuple[list[Check], Inspection | None]:
        def failed(exc: Exception) -> None:
            log.warning(
                "check stopped", extra={"artifact_id": artifact.artifact_id, "failure": describe_exception(exc)}
            )

        try:
            file = self.storage.open(artifact.key)
        except OSError as exc:
            failed(exc)
            return [unfinished("integrity", "error", "The stored file could not be opened.")], None
        with file:
            integrity = guarded("integrity", lambda: _integrity(file, artifact.sha256), failed)
            if integrity.status != "pass":
                return [integrity], None
            archive, inspection = self._inspect(file, artifact, failed)
            checks = [integrity, archive, *_rules(inspection)]
            checks.append(guarded("malware", lambda: self._malware(file), failed))
        found = inspection.facts.dependencies if inspection else None
        checks.append(guarded("vulnerabilities", lambda: self._vulnerabilities(found), failed))
        return checks, inspection

    def _inspect(
        self, file: IO[bytes], artifact: Artifact, failed: Callable[[Exception], None]
    ) -> tuple[Check, Inspection | None]:
        name, tool = "archive", "archive rules"
        try:
            form, size = artifact.archive_format, artifact.size_bytes
            made = inspect_apart(file, form, size, self.limits, artifact.artifact_id, artifact.sha256)  # type: ignore[arg-type]
        except RefusedError as exc:
            finding = Finding(
                rule=exc.rule, severity="high", message=exc.message, subject=exc.subject[:300], blocking=True
            )
            return finished(name, tool, ARCHIVE_VERSION, [finding]), None
        except UnsupportedError as exc:
            return unfinished(name, "skipped", str(exc), tool=tool, unsupported=True), None
        except TooSlowError:
            return unfinished(name, "error", "Reading the archive took too long.", tool=tool), None
        except (InspectionError, OSError) as exc:
            failed(exc)
            return unfinished(name, "error", "The reader of the archive stopped.", tool=tool), None
        return finished(name, tool, ARCHIVE_VERSION, made.notes), made

    def _malware(self, file: IO[bytes]) -> Check:
        if self.malware is None:
            return unfinished("malware", "skipped", "No malware scanner is set up.")
        return self.malware.scan(file)

    def _vulnerabilities(self, found: Dependencies | None) -> Check:
        if found is None:
            return unfinished("vulnerabilities", "skipped", "The archive could not be read.")
        if self.vulnerabilities is None:
            return unfinished("vulnerabilities", "skipped", "No vulnerability database is set up.")
        return self.vulnerabilities.scan(found)

    # --- the result ---

    def _finish(self, claimed: Artifact, checks: list[Check], inspection: Inspection | None) -> None:
        for check in checks:
            if check.status != "skipped":
                outcome = {"fail": "failed", "error": "error"}.get(check.status, "passed")
                RUNS.labels(check.name, outcome).inc()
        state = verdict(checks, self.optional)
        with Session(self.engine) as session, session.begin():
            row = session.scalar(
                select(Artifact)
                .where(
                    Artifact.artifact_id == claimed.artifact_id,
                    Artifact.run == claimed.run,
                    Artifact.status == "processing",
                )
                .with_for_update()
            )
            if row is None:
                log.warning("another worker took over", extra={"artifact_id": claimed.artifact_id})
                return
            if inspection:  # only now, because the row is ours until the commit
                self.storage.write_facts(claimed.key, inspection.facts.model_dump_json().encode())
            row.lease_until = None
            for check in checks:
                details = check.model_dump(mode="json", exclude={"name", "status", "checked_at"})
                session.add(
                    ArtifactCheck(
                        artifact_id=row.artifact_id,
                        run=row.run,
                        name=check.name,
                        status=check.status,
                        details=details,
                        checked_at=check.checked_at,
                    )
                )
            may_help = state == "error" and any(c.status == "error" for c in checks)
            if may_help and row.attempts < MAX_ATTEMPTS:
                row.status, row.problem = "queued", "check_incomplete"
                row.next_run_at = func.now() + RETRY * 2 ** (row.attempts - 1)
                return
            if state == "error" and row.scan_state in ("passed", "failed"):
                # An outage of a scanner is no news about the file. The last full result stays until there is another.
                row.status, row.problem, row.attempts = "completed", "rescan_incomplete", 0
                row.next_run_at = func.now() + RESCAN_RETRY
                return
            self._settle(session, row, state, finished=bool(checks) and not may_help)
            if inspection and self.execution:
                self.execution.request(session, row, inspection.facts)

    def _settle(self, session: Session, row: Artifact, state: ScanState, *, finished: bool) -> None:
        row.status = "completed" if finished else "failed"
        row.problem = None if state in ("passed", "failed") else f"scan_{state}"
        row.scan_state, row.result_run, row.attempts = state, row.run, 0
        row.scanned_at = row.changed_at = func.clock_timestamp()
        row.next_run_at = func.now() + self.rescan_after if self.rescan_after else None
        row.reported = False
        outcome: Outcome = "passed" if state == "passed" else "failed" if state == "failed" else "error"
        event = ArtifactChecked(artifact_id=row.artifact_id, project_id=row.project_id, outcome=outcome)
        outbox.publish(session, "artifact.scan_completed", event)
        log.info("scan finished", extra={"artifact_id": row.artifact_id, "scan_state": state, "run": row.run})

    # --- telling Person 1 ---

    def report(self, artifact_id: UUID) -> bool:
        """Send the present state, unless it is known already. False: try again later."""
        with Session(self.engine) as session:
            row = session.get(Artifact, artifact_id)
            if row is None or row.reported:
                return True
            checks = [] if row.result_run is None else load_checks(session, artifact_id, row.result_run)
            project_id, changed_at = row.project_id, row.changed_at
            build = core_client.Check(state="unsupported")
            if self.execution:
                build = self.execution.report(session, artifact_id)
            scan = core_client.Check(
                state=row.scan_state,  # type: ignore[arg-type]
                tool=tools(checks),
                checked_at=row.scanned_at,
                findings={str(k): v for k, v in counts(checks).items()},
            )
            # `reported_at` is the time of the change and not of sending, so a late report never hides a newer one.
            body = core_client.Report(
                sha256=row.sha256,
                reported_at=changed_at,
                scan=scan,
                build=build,
                compatibility=self._compatibility(session, row),
            )
        try:
            self.core.report(project_id, artifact_id, body)
        except ReportRefusedError as exc:
            log.error("report refused", extra={"artifact_id": artifact_id, "failure": str(exc)})
        except ProblemError as exc:
            log.warning("report not sent", extra={"artifact_id": artifact_id, "failure": exc.code})
            return False
        with Session(self.engine) as session, session.begin():
            same = and_(Artifact.artifact_id == artifact_id, Artifact.changed_at == changed_at)
            session.execute(update(Artifact).where(same).values(reported=True))
        return True

    def _compatibility(self, session: Session, row: Artifact) -> list[core_client.Compatibility]:
        """For the systems that are chosen in the settings, and for those on which it was really run."""
        facts = load_facts(self.storage.read_facts(row.key), row.sha256) if row.scan_state == "passed" else None
        if facts is None:
            return []
        proofs = self.execution.proofs(session, row.artifact_id) if self.execution else []
        tried = [compatibility.SystemProfile(os=p.os, architecture=p.architecture, runtimes=p.runtimes) for p in proofs]
        answers = {}
        for system in [*self.systems, *tried]:
            found = compatibility.evaluate(facts.needs, system, facts.dependencies, proofs)
            tested = found.tested.finished_at if found.basis == "tested" and found.tested else None
            answers[system.label()] = core_client.Compatibility(
                system=system.label(), verdict=found.verdict, basis=found.basis, checked_at=tested or row.scanned_at
            )
        return list(answers.values())[:100]

    # --- when it runs ---

    def advance_due(self) -> int:
        """New files, retries, repeated scans, and reports that were lost."""
        with Session(self.engine) as session:
            # A report follows its change within seconds. A minute later, something went wrong.
            late = and_(~Artifact.reported, Artifact.changed_at < func.now() - timedelta(minutes=1))
            due = select(Artifact.artifact_id).where(_due()).order_by(Artifact.next_run_at).limit(PER_ROUND)
            # In any order. The oldest first would be the same ones each time, when Person 1's API refuses just those.
            unsent = select(Artifact.artifact_id).where(late).order_by(func.random()).limit(PER_ROUND)
            found = [*session.scalars(due), *session.scalars(unsent)]
        for artifact_id in dict.fromkeys(found):
            if self.stopping.is_set():
                break
            try:
                self.advance(artifact_id)
            except Exception:  # one file must not hold up the others
                log.exception("file not advanced", extra={"artifact_id": artifact_id})
        return len(found)

    def consumer(self) -> Consumer:
        """Only says that there is work. The platform holds a transaction while it handles an event, and a scan is long.
        Nothing is lost, because the row of the file is the queue."""

        def handle(_: Session, event: EventEnvelope) -> None:
            parse_payload(event, ArtifactRef)
            self.wake.set()

        return Consumer("artifact-scan", frozenset({"artifact.uploaded"}), handle)

    def run(self, seconds: float = 60) -> None:
        """One scan after the other, because they are heavy. More processes share the work safely."""
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                found = self.advance_due()
            except Exception:
                log.exception("scan round failed")
                found = 0
            # A full round means that more is waiting. The pause is for a time when Person 1's API is down.
            self.wake.wait(seconds if found < PER_ROUND else 2)

    def run_builds(self, seconds: float = 5) -> None:
        """Beside the scans, because a run has to be watched while a long scan goes on."""
        if self.execution is None or not self.execution.available:
            return
        rounds = 0
        while not self.stopping.is_set():
            try:
                for artifact_id in self.execution.advance_due(self.stopping):
                    self.report(artifact_id)
                if rounds % 100 == 0:
                    self.execution.sweep()
            except Exception:
                log.exception("round of builds failed")
            rounds += 1
            self.stopping.wait(seconds)

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()


def _due() -> ColumnElement[bool]:
    free = or_(Artifact.status != "processing", Artifact.lease_until < func.now())
    return and_(Artifact.next_run_at <= func.now(), free)


def _integrity(file: IO[bytes], expected: str) -> Check:
    actual = checksum(file)
    found = []
    if actual != expected:
        MISMATCHES.inc()
        message = "The stored file is not the one that was uploaded"
        found = [Finding(rule="checksum", severity="critical", message=message, subject="", blocking=True)]
    return finished("integrity", "SHA-256", "", found)


def _rules(inspection: Inspection | None) -> list[Check]:
    if inspection is None:
        reason = "The archive could not be read."
        return [unfinished(name, "skipped", reason) for name in ("secrets", "patterns")]
    long = inspection.partly_read
    reason = f"Only the beginning of {len(long)} long files was read." if long else ""
    return [
        finished("secrets", "secret rules", SECRETS_VERSION, inspection.secrets, reason),
        finished("patterns", "pattern rules", PATTERNS_VERSION, inspection.patterns, reason),
    ]


def load_checks(session: Session, artifact_id: UUID, run: int) -> list[Check]:
    query = select(ArtifactCheck).where(ArtifactCheck.artifact_id == artifact_id, ArtifactCheck.run == run)
    rows = session.scalars(query.order_by(ArtifactCheck.name))
    return [
        Check.model_validate({**r.details, "name": r.name, "status": r.status, "checked_at": r.checked_at})
        for r in rows
    ]


def request_scan(session: Session, artifact_id: UUID | None = None) -> int:
    """Scan one file again, or all of them, for example with new signatures. The old result counts until then."""
    idle = Artifact.status != "processing"
    chosen = idle if artifact_id is None else and_(idle, Artifact.artifact_id == artifact_id)
    query = update(Artifact).where(chosen).values(next_run_at=func.now(), attempts=0).returning(Artifact.artifact_id)
    return len(session.scalars(query).all())
