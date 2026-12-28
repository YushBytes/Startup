"""What the parts of this module, and its neighbours, exchange.

An extract comes from Person 3 and holds untrusted text. A profile and requirements are derived from it, and every
statement in them says where it comes from.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

SCHEMA_VERSION = "1"

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300, pattern=r"^[^\r\n]+$")]
Confidence = Annotated[float, Field(ge=0, le=1)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- input from Person 3 (proposed contract) --------------------------------------------------------------------------


class SafeFile(Strict):
    path: Short
    kind: Literal["manifest", "lockfile", "documentation", "licence", "config"]
    text: str = Field(max_length=200_000)


class Package(Strict):
    name: Short
    version: str = Field(default="", max_length=100)
    ecosystem: Short


class SafeExtract(Strict):
    """Text and facts taken from one uploaded file without running it."""

    artifact_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    files: list[SafeFile] = Field(default=[], max_length=100)
    paths: list[Short] = Field(default=[], max_length=5000, description="File inventory, names only")
    packages: list[Package] = Field(default=[], max_length=5000, description="From the SBOM")


# --- project profile --------------------------------------------------------------------------------------------------


class Evidence(Strict):
    source: Literal["manifest", "documentation", "scanner", "test", "developer"]
    ref: Short = Field(description='For example "pyproject.toml:requires-python"')


class Fact(Strict):
    """observed: read by a parser. declared: a person wrote it. inferred: a model or a rule concluded it."""

    value: Short
    basis: Literal["observed", "declared", "inferred"]
    confidence: Confidence
    evidence: list[Evidence] = Field(min_length=1, max_length=20)


class ProjectProfile(Strict):
    schema_version: str = SCHEMA_VERSION
    project_type: Fact | None = None
    languages: list[Fact] = []
    frameworks: list[Fact] = []
    package_managers: list[Fact] = []
    dependencies: list[Fact] = []
    runtimes: list[Fact] = Field(default=[], description='Value is name and constraint, for example "python >=3.12"')
    databases: list[Fact] = []
    services: list[Fact] = []
    env_vars: list[Fact] = Field(default=[], description="Names only, never values")
    deployment: list[Fact] = []
    unknown: list[Short] = Field(default=[], description="Names of the fields above that no evidence supports")
    problems: list[Short] = Field(default=[], description="Gaps, contradictions and ambiguous claims")


# --- compatibility ----------------------------------------------------------------------------------------------------

RequirementKind = Literal[
    "os", "architecture", "runtime", "memory_mb", "storage_mb", "gpu", "gpu_driver", "network", "service"
]
Verdict = Literal["compatible", "likely_compatible", "incompatible", "unknown"]


class Requirement(Strict):
    """`spec` depends on the kind. os, architecture: accepted names separated by commas. runtime, gpu_driver: a version
    range such as ">=3.12,<4". memory_mb, storage_mb: a whole number. gpu: vendors or "any". network, service:
    "required".
    """

    kind: RequirementKind
    name: Short = Field(description='What it is about, for example "python", "nvidia" or "postgresql"')
    spec: str = Field(max_length=200)
    basis: Literal["observed", "declared", "inferred"]
    evidence: list[Evidence] = Field(min_length=1, max_length=20)


class ProjectRequirements(Strict):
    schema_version: str = SCHEMA_VERSION
    requirements: list[Requirement] = Field(default=[], max_length=100)


class SystemProfile(Strict):
    """What a customer tells us, with their consent. None means not stated. No serial numbers, names or addresses."""

    os: Literal["linux", "windows", "macos"] | None = None
    os_version: str | None = Field(default=None, max_length=50)
    architecture: Literal["x86_64", "arm64"] | None = None
    runtimes: dict[Short, Annotated[str, Field(max_length=50)]] = Field(default={}, max_length=30)
    memory_mb: int | None = Field(default=None, ge=0)
    storage_mb: int | None = Field(default=None, ge=0)
    gpu_vendor: str | None = Field(default=None, max_length=50, description='"none" when there is no GPU')
    gpu_driver: str | None = Field(default=None, max_length=50)
    network: bool | None = None
    services: list[Short] = Field(default=[], max_length=50)


class TestedOn(Strict):
    """A real test run by Person 3."""

    __test__ = False  # not a pytest class

    system: SystemProfile
    passed: bool
    ref: Short


class RequirementResult(Strict):
    requirement: Requirement
    state: Literal["met", "unmet", "unknown"]
    reason: Short
    remedy: str = Field(default="", max_length=300)


class Compatibility(Strict):
    verdict: Verdict
    results: list[RequirementResult]
    tested: Short | None = Field(default=None, description="The test that proves it")


# --- retrieval --------------------------------------------------------------------------------------------------------


class Passage(Strict):
    chunk_id: UUID
    project_id: UUID
    release_id: UUID | None
    kind: str
    ref: str
    text: str
    score: float


class Answer(Strict):
    """`supported` is False when the documents do not answer the question. Then there is no text."""

    supported: bool
    text: str = ""
    sources: list[Passage] = []
