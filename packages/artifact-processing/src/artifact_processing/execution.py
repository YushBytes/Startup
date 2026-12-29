"""Moves runs in the sandbox from state to state, and removes every machine afterwards.

This is the part that decides. The part that runs code is an `ExecutionAdapter`, and there is none yet: then nothing is
queued, and the build of every file is reported as `unsupported`.

As with scans, a step is claimed in a transaction of its own, the adapter is called without one, and only the claim that
is still valid may write. A machine always goes by the ID of its run, so a crash at any point leads to the same machine
or to none. The result is stored before the machine is removed, and removing is repeated until it worked.
"""

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from event_contracts.payloads import ArtifactChecked
from event_contracts.payloads import Outcome as EventOutcome
from platform_ops import outbox
from prometheus_client import Counter
from sqlalchemy import Engine, and_, func, or_, select, update
from sqlalchemy.orm import Session

from artifact_processing import core_client
from artifact_processing.compatibility import Proof
from artifact_processing.facts import Facts
from artifact_processing.models import Artifact, SandboxRun
from artifact_processing.sandbox import (
    RECIPES,
    Evidence,
    ExecutionAdapter,
    Image,
    Images,
    Job,
    MachineGoneError,
    Observation,
    Outcome,
    Recipe,
    SandboxLimits,
    State,
    check_move,
    choose,
    evidence,
    normalise,
)
from artifact_processing.storage import Storage, checksum

log = logging.getLogger(__name__)

RUNS = Counter("sandbox_runs_total", "Finished runs in the sandbox", ["state"])
LEFTOVERS = Counter("sandbox_leftover_machines_total", "Machines that were found without a run")

MAX_STARTS = 3
LEASE = timedelta(minutes=5)  # for one call of the adapter
RETRY = timedelta(minutes=1)  # doubles with each attempt
POLL = timedelta(seconds=5)
PER_ROUND = 20

_BUILD: dict[State, Literal["pending", "passed", "failed", "error"]] = {
    "queued": "pending", "starting": "pending", "running": "pending", "succeeded": "passed", "failed": "failed",
    "timed_out": "failed", "out_of_resources": "failed", "cancelled": "error", "unavailable": "error", "error": "error",
}  # fmt: skip


@dataclass(frozen=True)
class Execution:
    engine: Engine
    storage: Storage
    adapter: ExecutionAdapter | None = None
    images: Images = field(default_factory=dict)
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    testing: bool = False  # only our tests may use an adapter that runs nothing

    def __post_init__(self) -> None:
        if self.adapter and self.adapter.isolation == "test_double" and not self.testing:
            raise ValueError("a test double isolates nothing, so it cannot be used here")

    @property
    def available(self) -> bool:
        return self.adapter is not None

    # --- asking for a run ---

    def plan(self, facts: Facts) -> tuple[Recipe, Image] | None:
        """None: this kind of project cannot be tried here."""
        recipe = choose(facts)
        image = self.images.get(recipe.runtime) if recipe else None
        return (recipe, image) if recipe and image else None

    def request(self, session: Session, artifact: Artifact, facts: Facts, *, again: bool = False) -> SandboxRun | None:
        """The caller has locked the row of the file. Nothing is made when the same run is waiting or has a result."""
        planned = self.plan(facts)
        if self.adapter is None or planned is None or artifact.scan_state != "passed":
            return None
        recipe, image = planned
        latest = self.latest(session, artifact.artifact_id)
        if latest and latest.finished_at is None:
            return latest
        same = latest and (latest.recipe, latest.recipe_version, latest.image) == (
            recipe.name, recipe.version, image.model_dump(mode="json"),
        )  # fmt: skip
        if latest and same and not again and latest.state in ("succeeded", "failed", "timed_out", "out_of_resources"):
            return latest
        run = SandboxRun(
            artifact_id=artifact.artifact_id,
            sha256=artifact.sha256,
            recipe=recipe.name,
            recipe_version=recipe.version,
            image=image.model_dump(mode="json"),
            limits=self.limits.model_dump(mode="json"),
        )
        session.add(run)
        session.flush()
        session.refresh(run)
        return run

    def cancel(self, session: Session, artifact_id: UUID) -> SandboxRun | None:
        """The machine is stopped by the worker, usually within seconds. None: nothing is running."""
        waiting = select(SandboxRun).where(SandboxRun.artifact_id == artifact_id, SandboxRun.finished_at.is_(None))
        run = session.scalar(waiting.with_for_update())
        if run:
            run.cancel_requested, run.next_step_at = True, func.now()
            session.flush()
            session.refresh(run)
        return run

    # --- one step ---

    def advance(self, run_id: UUID) -> UUID | None:
        """Returns the ID of the file when its build has a new result."""
        adapter = self.adapter
        claimed = self._claim(run_id) if adapter else None
        if adapter is None or claimed is None:
            return None
        run, now = claimed
        if run.finished_at is not None:
            self._remove(adapter, run)
            return None
        if run.cancel_requested:
            return self._finish(adapter, run, Outcome(state="cancelled", reason="Someone on the team stopped it."))
        if run.state == "running":
            return self._watch(adapter, run, now)
        return self._start(adapter, run)

    def _claim(self, run_id: UUID) -> tuple[SandboxRun, datetime] | None:
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            due = select(SandboxRun, func.now()).where(SandboxRun.run_id == run_id, _due())
            found = session.execute(due.with_for_update(skip_locked=True)).one_or_none()
            if found is None:
                return None
            run, now = found
            run.step += 1
            run.lease_until = now + LEASE
            return run, now

    def _write(self, run: SandboxRun, state: State | None = None, **values: Any) -> bool:
        """False: another worker took over, and its view counts."""
        if state:
            check_move(run.state, state)
            values["state"] = state
        mine = and_(SandboxRun.run_id == run.run_id, SandboxRun.step == run.step, SandboxRun.finished_at.is_(None))
        with Session(self.engine) as session, session.begin():
            done = session.scalar(update(SandboxRun).where(mine).values(**values).returning(SandboxRun.run_id))
        if done is None:
            log.warning("another worker took over a run", extra={"run_id": run.run_id})
            return False
        run.state = state or run.state
        return True

    def _start(self, adapter: ExecutionAdapter, run: SandboxRun) -> UUID | None:
        if run.state == "starting":
            # The last worker was lost in the middle. Whatever it started is removed first.
            self._put_back(adapter, run)
            return None
        if run.attempts >= MAX_STARTS:
            reason = "No isolated machine could be started, so nothing was run."
            return self._finish(adapter, run, Outcome(state="unavailable", reason=reason))
        with Session(self.engine) as session:
            artifact = session.get_one(Artifact, run.artifact_id)
        if artifact.scan_state != "passed":
            reason = "The security scan does not pass any more."
            return self._finish(adapter, run, Outcome(state="cancelled", reason=reason))
        if (recipe := RECIPES.get(run.recipe)) is None or recipe.version != run.recipe_version:
            reason = "Our way to try such projects has changed meanwhile. Start it again."
            return self._finish(adapter, run, Outcome(state="cancelled", reason=reason))
        if not self.storage.exists(artifact.key):
            return self._finish(adapter, run, Outcome(state="error", reason="The stored file is missing."))
        run.attempts += 1
        if not self._write(run, "starting", attempts=run.attempts):
            return None
        try:
            with self.storage.open(artifact.key) as file:
                if checksum(file) != run.sha256:
                    reason = "The stored file is not the one that was scanned."
                    return self._finish(adapter, run, Outcome(state="error", reason=reason))
                adapter.start(self._job(run, artifact), file)
        except Exception as exc:
            log.warning("no machine for a run", extra={"run_id": run.run_id, "failure": type(exc).__name__})
            self._put_back(adapter, run)
            return None
        limit = timedelta(seconds=SandboxLimits.model_validate(run.limits).seconds)
        times = {"started_at": func.now(), "deadline_at": func.now() + limit, "next_step_at": func.now() + POLL}
        self._write(run, "running", lease_until=None, **times)
        return None

    def _put_back(self, adapter: ExecutionAdapter, run: SandboxRun) -> None:
        try:
            adapter.destroy(run.run_id)
        except Exception as exc:
            # The claim ends by itself, and then this is tried again. Two machines for one run must never exist.
            log.error("machine not removed", extra={"run_id": run.run_id, "failure": type(exc).__name__})
            return
        self._write(run, "queued", lease_until=None, next_step_at=func.now() + RETRY * 2 ** max(0, run.attempts - 1))

    def _watch(self, adapter: ExecutionAdapter, run: SandboxRun, now: datetime) -> UUID | None:
        late = run.deadline_at is not None and now >= run.deadline_at
        seen: Observation | None = None
        try:
            seen = adapter.observe(run.run_id)
        except MachineGoneError:
            return self._finish(adapter, run, Outcome(state="error", reason="The machine disappeared."))
        except Exception as exc:
            log.warning("run not observed", extra={"run_id": run.run_id, "failure": type(exc).__name__})
            if late:
                reason = "The machine could not be reached until its time was over."
                return self._finish(adapter, run, Outcome(state="error", reason=reason))
        if seen and seen.finished:
            with Session(self.engine) as session:
                artifact = session.get_one(Artifact, run.artifact_id)
            return self._finish(adapter, run, normalise(self._job(run, artifact), seen), seen)
        if late:
            # The adapter should have ended it. We do not rely on that.
            seconds = SandboxLimits.model_validate(run.limits).seconds
            reason = f"It did not finish within {seconds} seconds."
            return self._finish(adapter, run, Outcome(state="timed_out", reason=reason), seen)
        self._write(run, lease_until=None, next_step_at=func.now() + POLL)
        return None

    def _finish(
        self, adapter: ExecutionAdapter, run: SandboxRun, outcome: Outcome, seen: Observation | None = None
    ) -> UUID | None:
        check_move(run.state, outcome.state)
        with Session(self.engine) as session, session.begin():
            # The file first and then the run, in the same order as everywhere.
            artifact = session.get_one(Artifact, run.artifact_id, with_for_update=True)
            row = session.get_one(SandboxRun, run.run_id, with_for_update=True)
            if row.step != run.step or row.finished_at is not None:
                log.warning("another worker took over a run", extra={"run_id": run.run_id})
                return None
            row.state, row.reason, row.finished_at = outcome.state, outcome.reason, func.clock_timestamp()
            if run.started_at:  # otherwise nothing was run, and there is nothing to show for it
                made = evidence(self._job(run, artifact), adapter.isolation, seen, outcome)
                row.evidence = made.model_dump(mode="json")
            artifact.changed_at, artifact.reported = func.clock_timestamp(), False
            result = _BUILD[outcome.state]
            told: EventOutcome = "passed" if result == "passed" else "failed" if result == "failed" else "error"
            event = ArtifactChecked(artifact_id=artifact.artifact_id, project_id=artifact.project_id, outcome=told)
            outbox.publish(session, "artifact.build_completed", event)
        RUNS.labels(outcome.state).inc()
        log.info("run finished", extra={"run_id": run.run_id, "run_state": outcome.state})
        self._remove(adapter, run)
        return run.artifact_id

    def _remove(self, adapter: ExecutionAdapter, run: SandboxRun) -> None:
        values: dict[str, Any] = {"cleaned_at": func.now()}
        try:
            adapter.destroy(run.run_id)
        except Exception as exc:
            log.error("machine not removed", extra={"run_id": run.run_id, "failure": type(exc).__name__})
            values = {"next_step_at": func.now() + RETRY}
        with Session(self.engine) as session, session.begin():
            mine = SandboxRun.run_id == run.run_id
            session.execute(update(SandboxRun).where(mine).values(lease_until=None, **values))

    def _job(self, run: SandboxRun, artifact: Artifact) -> Job:
        recipe = RECIPES.get(run.recipe)
        if recipe is None or recipe.version != run.recipe_version:
            # Our own list changed meanwhile. Without steps, no result can be a success.
            recipe = Recipe(name=run.recipe, version=run.recipe_version, runtime="python", steps=())
        return Job.model_validate(
            {
                "run_id": run.run_id,
                "sha256": run.sha256,
                "archive_format": artifact.archive_format,
                "image": run.image,
                "recipe": recipe,
                "limits": run.limits,
            }
        )

    # --- when it runs ---

    def advance_due(self, stopping: threading.Event | None = None) -> list[UUID]:
        """One step for each run that is due. Returns the files with a new result."""
        if self.adapter is None:
            return []
        with Session(self.engine) as session:
            due = select(SandboxRun.run_id).where(_due()).order_by(SandboxRun.next_step_at).limit(PER_ROUND)
            found = list(session.scalars(due))
        done = []
        for run_id in found:
            if stopping and stopping.is_set():
                break
            try:
                if artifact_id := self.advance(run_id):
                    done.append(artifact_id)
            except Exception:  # one run must not hold up the others
                log.exception("run not advanced", extra={"run_id": run_id})
        return done

    def sweep(self) -> int:
        """Removes machines that belong to no run that is going on. There should never be one."""
        if self.adapter is None:
            return 0
        there = list(self.adapter.machines())
        with Session(self.engine) as session:
            known = select(SandboxRun.run_id).where(SandboxRun.run_id.in_(there), SandboxRun.cleaned_at.is_(None))
            expected = set(session.scalars(known))
        strays = [run_id for run_id in there if run_id not in expected]
        for run_id in strays:
            log.error("machine without a run", extra={"run_id": run_id})
            LEFTOVERS.inc()
            self.adapter.destroy(run_id)
        return len(strays)

    # --- what is known ---

    @staticmethod
    def runs(session: Session, artifact_id: UUID) -> list[SandboxRun]:
        query = select(SandboxRun).where(SandboxRun.artifact_id == artifact_id)
        return list(session.scalars(query.order_by(SandboxRun.created_at.desc(), SandboxRun.run_id).limit(20)))

    def latest(self, session: Session, artifact_id: UUID) -> SandboxRun | None:
        return next(iter(self.runs(session, artifact_id)), None)

    def report(self, session: Session, artifact_id: UUID) -> core_client.Check:
        """In the words of Person 1's contract. Without a run it is `unsupported`, which never means that it is safe."""
        run = self.latest(session, artifact_id)
        if run is None:
            return core_client.Check(state="unsupported")
        tool = Evidence.model_validate(run.evidence).tool if run.evidence else ""
        return core_client.Check(state=_BUILD[run.state], tool=tool, checked_at=run.finished_at)  # type: ignore[index]

    def proofs(self, session: Session, artifact_id: UUID) -> list[Proof]:
        """Runs that say something about the project itself. An outage, a limit or a test double says nothing."""
        made = []
        for run in self.runs(session, artifact_id):
            if run.state not in ("succeeded", "failed") or run.evidence is None or run.finished_at is None:
                continue
            known = Evidence.model_validate(run.evidence)
            recipe = RECIPES.get(known.recipe)
            if recipe is None or (known.isolation == "test_double" and not self.testing):
                continue
            made.append(
                Proof(
                    run_id=run.run_id,
                    succeeded=run.state == "succeeded",
                    os=known.image.os,
                    architecture=known.image.architecture,
                    runtimes={recipe.runtime: known.image.version},
                    finished_at=run.finished_at,
                )
            )
        return made


def _due() -> Any:
    open_ones = or_(SandboxRun.finished_at.is_(None), SandboxRun.cleaned_at.is_(None))
    free = or_(SandboxRun.lease_until.is_(None), SandboxRun.lease_until < func.now())
    return and_(open_ones, SandboxRun.next_step_at <= func.now(), free)
