"""Trying a project out: what a run is, what a machine for it has to provide, and what its answer is worth.

Nothing here runs anything. Running a stranger's code needs a machine that is made for it, with a kernel of its own and
without our network, database or keys. The containers of this platform share a kernel, and starting others from one of
them would need the Docker socket, which is control over the whole server. So until someone provides an
`ExecutionAdapter`, every run is `unavailable`. `execution.py` moves a run from state to state.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from typing import IO, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from artifact_processing.archive import Format
from artifact_processing.compatibility import Architecture, SystemProfile
from artifact_processing.facts import Facts
from artifact_processing.secret_rules import scan

State = Literal[
    "queued", "starting", "running",
    "succeeded", "failed", "timed_out", "out_of_resources", "cancelled", "unavailable", "error",
]  # fmt: skip
ACTIVE: tuple[State, ...] = ("queued", "starting", "running")
# Every other state is final. `starting` can go back, because a machine that never started has run nothing.
_MOVES: dict[State, set[State]] = {
    "queued": {"starting", "cancelled", "unavailable", "error"},
    "starting": {"running", "queued", "cancelled", "unavailable", "error"},
    "running": {"succeeded", "failed", "timed_out", "out_of_resources", "cancelled", "error"},
}
Runtime = Literal["python", "node"]
Stop = Literal["time", "memory", "disk", "processes", "output"]
Isolation = Literal["microvm", "virtual_machine", "test_double"]

MAX_RESULT = 100_000
LOG_SHOWN = 4000


class IllegalMoveError(Exception):
    """A mistake in our own code. The database would refuse it as well."""


def check_move(old: str, new: str) -> None:
    if new not in _MOVES.get(old, set()):  # type: ignore[call-overload]
        raise IllegalMoveError(f"{old} -> {new}")


class _Fixed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SandboxLimits(_Fixed):
    """For one run. The adapter has to enforce them from outside the machine."""

    seconds: int = Field(default=600, ge=1, le=3600)
    memory_mb: int = Field(default=2048, ge=128, le=16_384)
    cpus: float = Field(default=1, gt=0, le=8)
    disk_mb: int = Field(default=4096, ge=128, le=32_768)
    processes: int = Field(default=256, ge=1, le=4096)
    output_bytes: int = Field(default=1_000_000, ge=0, le=10_000_000)


class Image(_Fixed):
    """An image that we made. What it contains is stated here, because nobody asks the machine about itself."""

    ref: str = Field(pattern=r"^[a-z0-9][a-z0-9./:_-]{0,200}@sha256:[0-9a-f]{64}$", description="Fixed by its digest")
    os: Literal["linux"] = "linux"
    architecture: Architecture
    version: str = Field(pattern=r"^\d+(\.\d+){1,2}$", description="Of the language, for example 3.13.1")


# --- what is run ------------------------------------------------------------------------------------------------------


class Step(_Fixed):
    """A command of ours. It is a list, so no shell reads it, and nothing in it comes from the project."""

    name: str = Field(pattern=r"^[a-z_]{1,30}$")
    argv: tuple[str, ...] = Field(min_length=1)
    network: Literal["none", "registries"] = Field(
        default="none", description="registries: only through a proxy that passes on public package registries"
    )


class Recipe(_Fixed):
    name: str
    version: str
    runtime: Runtime
    steps: tuple[Step, ...]


_PIP = ("python", "-m", "pip")
_QUIET = ("--no-input", "--disable-pip-version-check")
RECIPES = {
    recipe.name: recipe
    for recipe in (
        Recipe(
            name="python-project",
            version="1",
            runtime="python",
            steps=(
                Step(name="install", argv=(*_PIP, "install", *_QUIET, "."), network="registries"),
                Step(name="check", argv=(*_PIP, "check")),
            ),
        ),
        Recipe(
            name="python-requirements",
            version="1",
            runtime="python",
            steps=(
                Step(name="install", argv=(*_PIP, "install", *_QUIET, "-r", "requirements.txt"), network="registries"),
                Step(name="check", argv=(*_PIP, "check")),
                Step(name="compile", argv=("python", "-m", "compileall", "-q", ".")),
            ),
        ),
        Recipe(
            name="node-npm",
            version="1",
            runtime="node",
            steps=(
                Step(name="install", argv=("npm", "ci", "--no-audit", "--no-fund"), network="registries"),
                Step(name="build", argv=("npm", "run", "build", "--if-present")),
            ),
        ),
    )
}


def choose(facts: Facts) -> Recipe | None:
    """None: we have no way to try such a project, which says nothing about it."""
    top = {path for path in [*facts.manifests, *facts.lockfiles] if "/" not in path}
    if "pyproject.toml" in top or "setup.py" in top:
        return RECIPES["python-project"]
    if "requirements.txt" in top:
        return RECIPES["python-requirements"]
    if {"package.json", "package-lock.json"} <= top:
        return RECIPES["node-npm"]
    return None


class Job(_Fixed):
    """Everything that an adapter gets to know. There is no key, address or name of a person in it."""

    run_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    archive_format: Format
    image: Image
    recipe: Recipe
    limits: SandboxLimits


# --- what a real sandbox has to provide -------------------------------------------------------------------------------


class Observation(_Fixed):
    """`finished`, `stopped_by` and `exit_code` are what the host saw. `result` and `log` come from inside the machine,
    where a stranger's code ran, and can be anything."""

    finished: bool
    stopped_by: Stop | None = Field(default=None, description="The limit that ended it")
    exit_code: int | None = None
    result: bytes = Field(default=b"", repr=False)
    log: bytes = Field(default=b"", repr=False, description="At most `output_bytes`, the end of it")


class MachineGoneError(Exception):
    """There is no machine for this run, although there should be one."""


class ExecutionAdapter(Protocol):
    """One throwaway machine for each run. Every method can be called again after a crash, so all go by `run_id`.

    An adapter must provide, and its own tests must show:

    - a kernel of its own for each run (`isolation`), and a disk that is gone afterwards;
    - no way to our network, to the internet or to the cloud's metadata address. A step with `registries` reaches one
      proxy, and nothing else;
    - no key, no socket of a container engine and no folder of the host inside;
    - all `limits`, enforced from outside, also when this service is down;
    - the steps in their order as a user without rights, ending at the first that fails, and then `RunReport` as JSON.
    """

    isolation: Isolation

    def start(self, job: Job, file: IO[bytes]) -> None:
        """Copies the file in and starts. Does nothing when this run has a machine already."""

    def observe(self, run_id: UUID) -> Observation:
        """Raises MachineGoneError when there is none."""

    def destroy(self, run_id: UUID) -> None:
        """Returns when machine and disk are gone. Also fine when there never was one."""

    def machines(self) -> Sequence[UUID]:
        """The runs of this environment that have a machine or a disk now."""


# --- what the answer is worth -----------------------------------------------------------------------------------------


class StepReport(_Fixed):
    name: str = Field(pattern=r"^[a-z_]{1,30}$")
    exit_code: int = Field(ge=-255, le=255)
    seconds: float = Field(ge=0, le=100_000, allow_inf_nan=False)


class RunReport(_Fixed):
    """What our program in the machine writes at its end."""

    schema_version: Literal[1]
    run_id: UUID
    steps: list[StepReport] = Field(max_length=20)


class Evidence(_Fixed):
    """Kept with the run, so that anyone can see later what a result rests on."""

    isolation: Isolation
    image: Image
    recipe: str
    recipe_version: str
    limits: SandboxLimits
    sha256: str
    exit_code: int | None = None
    stopped_by: Stop | None = None
    steps: list[StepReport] = []
    log_sha256: str = ""
    log_bytes: int = 0
    log_end: str = Field(default="", description="The end of the output, for the team. Untrusted text")

    @property
    def tool(self) -> str:
        return f"{self.recipe} {self.recipe_version} ({self.isolation})"


class Outcome(_Fixed):
    state: State
    reason: str = ""
    steps: list[StepReport] = []

    @model_validator(mode="after")
    def _final(self) -> "Outcome":
        if self.state in ACTIVE:
            raise ValueError("an outcome is final")
        return self


def normalise(job: Job, seen: Observation) -> Outcome:
    """The same observation always gives the same outcome. What the host saw comes first, and anything odd is an error:
    a project may fail its own test, but it cannot pass by writing nonsense."""
    if seen.stopped_by == "time":
        return Outcome(state="timed_out", reason=f"It did not finish within {job.limits.seconds} seconds.")
    if seen.stopped_by:
        return Outcome(state="out_of_resources", reason=f"It reached the limit for {seen.stopped_by}.")
    if seen.exit_code is None or len(seen.result) > MAX_RESULT:
        return Outcome(state="error", reason="The machine ended without a usable result.")
    try:
        report = RunReport.model_validate_json(seen.result)
    except ValidationError:
        return Outcome(state="error", reason="The machine ended without a usable result.")
    names, wanted = [s.name for s in report.steps], [s.name for s in job.recipe.steps]
    codes = [s.exit_code for s in report.steps]
    if report.run_id != job.run_id or names != wanted[: len(names)] or any(codes[:-1]):
        return Outcome(state="error", reason="The result does not belong to this run.")
    if codes and codes[-1]:
        reason = f'The step "{names[-1]}" ended with code {codes[-1]}.'
        return Outcome(state="failed", reason=reason, steps=report.steps)
    if not wanted or names != wanted or seen.exit_code:
        return Outcome(state="error", reason="Not every step was run.")
    return Outcome(state="succeeded", steps=report.steps)


_ESCAPES = re.compile(r"\x1b\[[0-9;?]{0,20}[A-Za-z]")
_UNSEEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff]")


def evidence(job: Job, isolation: Isolation, seen: Observation | None, outcome: Outcome) -> Evidence:
    log = seen.log[-job.limits.output_bytes :] if seen and job.limits.output_bytes else b""
    text = _UNSEEN.sub("", _ESCAPES.sub("", log[-4 * LOG_SHOWN :].decode("utf-8", "replace")))
    if any(finding.blocking for finding in scan("log", text)):
        text = "(left out, because it contains something that looks like a key)"
    return Evidence(
        isolation=isolation,
        image=job.image,
        recipe=job.recipe.name,
        recipe_version=job.recipe.version,
        limits=job.limits,
        sha256=job.sha256,
        exit_code=seen.exit_code if seen else None,
        stopped_by=seen.stopped_by if seen else None,
        steps=outcome.steps,
        log_sha256=sha256(log).hexdigest() if log else "",
        log_bytes=len(log),
        log_end=text[-LOG_SHOWN:],
    )


class RunView(BaseModel):
    """One run, as the team sees it."""

    model_config = ConfigDict(from_attributes=True)

    run_id: UUID
    state: State
    reason: str
    recipe: str
    recipe_version: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    evidence: Evidence | None


def profile(image: Image, runtime: str) -> SystemProfile:
    return SystemProfile(os=image.os, architecture=image.architecture, runtimes={runtime: image.version})


Images = Mapping[Runtime, Image]
