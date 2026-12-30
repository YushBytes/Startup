"""What a project says it needs, and whether a given system has it.

Two kinds of evidence are kept apart. What files say is `inferred`, and gives `likely_compatible` at best. Only a run of
the project on exactly this system, in the sandbox, is `tested` and can give `compatible`. What cannot be read or was
not stated is `unknown`, and one thing that is unknown makes the whole answer unknown.
"""

import json
import re
import tomllib
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from packaging.utils import canonicalize_name
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from artifact_processing.dependencies import Dependencies, Package
from artifact_processing.versions import Conflict, disjoint, satisfies

Verdict = Literal["compatible", "likely_compatible", "incompatible", "unknown"]
System = Literal["linux", "windows", "macos"]
Architecture = Literal["x86_64", "arm64"]
Evidence = Literal["declared", "inferred"]

MAX_REQUIREMENTS = 200

_ENV_NAME = re.compile(r"\s*(?:export\s+)?([A-Za-z_]\w{0,99})\s*=", re.ASCII)
_ENV_USED = re.compile(
    r"""os\.environ(?:\.get\(|\[)\s?["'](\w{1,100})["']|os\.getenv\(\s?["'](\w{1,100})["']"""
    r"""|process\.env\.([A-Z_][A-Z0-9_]{0,99})\b|\bENV\[["'](\w{1,100})["']\]""",
    re.ASCII,
)
# Read without a default, so the program stops when it is not set.
_ENV_REQUIRED = re.compile(
    r"""os\.environ\[\s?["'](\w{1,100})["']\s?\](?!\s{0,5}=[^=])|\bENV\.fetch\(\s?["'](\w{1,100})["']\s?\)""", re.ASCII
)
_SPEC = re.compile(r"[\w.^~<>=!|*+, -]{1,100}", re.ASCII)
_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template", ".env.dist"}
_PLATFORMS = {"darwin": "macos", "win32": "windows"}
_PROCESSORS = {"x64": "x86_64", "ia32": "x86"}
_RUNTIME_NAMES = {"golang": "go", "nodejs": "node", "openjdk": "java", "jdk": "java"}
_RUNTIME_OF = {"PyPI": "python", "npm": "node", "Packagist": "php"}
_CLASSIFIERS = {"microsoft :: windows": "windows", "macos": "macos", "posix :: linux": "linux"}


class Requirement(BaseModel):
    """`spec` is a version range for a runtime, and names separated by commas for a system or processor."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["runtime", "os", "architecture", "configuration", "package"]
    name: str
    spec: str
    source: str = Field(description='File and key, for example "pyproject.toml:requires-python"')
    evidence: Literal["declared", "inferred"] = Field(
        default="declared",
        description="declared: the project says that it needs this. inferred: it was developed or packed with this",
    )


class Needs(BaseModel):
    requirements: list[Requirement] = []
    conflicts: list[Conflict] = []
    env_documented: list[str] = Field(default=[], description="Names in the example settings file")
    env_used: list[str] = Field(default=[], description="Names that the code reads")
    env_required: list[str] = Field(default=[], description="Names that the code reads without a default")
    entry_points: list[str] = Field(default=[], description="How it seems to be started or built")


_Short = Annotated[str, Field(min_length=1, max_length=50)]


class SystemProfile(BaseModel):
    """Everything is optional. What is left out is not guessed."""

    model_config = ConfigDict(extra="forbid")

    os: System | None = None
    architecture: Architecture | None = None
    runtimes: dict[_Short, _Short] = Field(default={}, max_length=30, description='For example {"python": "3.13.1"}')
    packages: dict[Annotated[str, Field(min_length=1, max_length=220)], _Short] = Field(
        default={}, max_length=100, description='Frameworks it has already, for example {"npm:react": "19.0.0"}'
    )
    settings: list[Annotated[str, Field(pattern=r"^\w{1,100}$")]] | None = Field(
        default=None, max_length=200, description="Names of the settings that are set, never their values"
    )

    def label(self) -> str:
        runtimes = [f"{name} {version}" for name, version in sorted(self.runtimes.items())]
        return ", ".join(filter(None, [self.os, self.architecture, *runtimes]))[:200]


class Proof(BaseModel):
    """One finished run in the sandbox. The system is that of our own image, not what the project said about it."""

    run_id: UUID
    succeeded: bool
    os: System
    architecture: Architecture
    runtimes: dict[str, str]
    finished_at: AwareDatetime

    def covers(self, system: SystemProfile) -> bool:
        """Only exactly the same system. Neighbouring versions are a guess again."""
        return (
            (system.os, system.architecture) == (self.os, self.architecture)
            and _named(system.runtimes) == _named(self.runtimes)
            and not system.packages
        )


class Result(BaseModel):
    requirement: Requirement
    state: Literal["met", "unmet", "unknown"]
    reason: str


class PackageSupport(BaseModel):
    """What the packages in the lock file say about the system. Only those that are always installed count."""

    fitting: int = 0
    not_fitting: int = 0
    silent: int = Field(default=0, description="They say nothing, or nothing that we can read")


class Compatibility(BaseModel):
    verdict: Verdict
    basis: Literal["tested", "inferred"] = Field(
        default="inferred", description="tested: the project was installed and built on exactly this system"
    )
    results: list[Result]
    packages: PackageSupport = PackageSupport()
    conflicts: list[Conflict] = Field(default=[], description="Where the project contradicts itself")
    tested: Proof | None = Field(default=None, description="The run on this system, also when it failed")
    not_checked: list[str] = Field(description="What this answer does not cover")


# --- what files say ---------------------------------------------------------------------------------------------------


def is_relevant(name: str) -> bool:
    return name in _READERS or name in _ENV_EXAMPLES or name in ("Dockerfile", "Makefile", "Procfile")


def env_names_used(text: str) -> set[str]:
    return {next(filter(None, m.groups())) for m in _ENV_USED.finditer(text)}


def env_names_required(text: str) -> set[str]:
    return {next(filter(None, m.groups())) for m in _ENV_REQUIRED.finditer(text)}


def _named(runtimes: Mapping[str, str]) -> dict[str, str]:
    return {_RUNTIME_NAMES.get(name.lower(), name.lower()): v.strip().removeprefix("v") for name, v in runtimes.items()}


def _runtime(needs: Needs, name: str, spec: Any, source: str, *, inferred: bool = False) -> None:
    if not isinstance(spec, str) or not spec.strip():
        return
    # A need that we cannot read is still a need, so it stays and makes the answer unknown.
    kept = spec.strip() if _SPEC.fullmatch(spec.strip()) else "not readable"
    evidence: Evidence = "inferred" if inferred else "declared"
    needs.requirements.append(Requirement(kind="runtime", name=name, spec=kept, source=source, evidence=evidence))


def _names(needs: Needs, kind: Literal["os", "architecture"], given: Any, words: dict[str, str], source: str) -> None:
    """npm's lists, or a single name. An unknown one, such as freebsd, stays: then none of our systems fits."""
    given = [given] if isinstance(given, str) else given
    if not isinstance(given, list):
        return
    names = [str(name) for name in given]
    if not names or not all(re.fullmatch(r"!?[a-z0-9_]{1,20}", name) for name in names):
        return
    every: set[str] = {"linux", "windows", "macos"} if kind == "os" else {"x86_64", "arm64"}
    allowed: set[str] = {words.get(g, g) for g in names if not g.startswith("!")} or every
    allowed -= {words.get(g[1:], g[1:]) for g in names if g.startswith("!")}
    spec = ",".join(sorted(allowed)) or "none"
    needs.requirements.append(Requirement(kind=kind, name="os" if kind == "os" else "cpu", spec=spec, source=source))


def _pyproject(needs: Needs, path: str, text: str) -> None:
    data = tomllib.loads(text)
    project, poetry = data.get("project", {}), data.get("tool", {}).get("poetry", {})
    _runtime(needs, "python", project.get("requires-python"), f"{path}:requires-python")
    _runtime(needs, "python", poetry.get("dependencies", {}).get("python"), f"{path}:tool.poetry.dependencies.python")
    systems = set()
    for classifier in project.get("classifiers", []):
        head, _, value = str(classifier).partition(" :: ")
        if head == "Operating System":
            systems.add(_CLASSIFIERS.get(value.lower(), "any"))
    if systems and "any" not in systems:
        spec = ",".join(sorted(systems))
        needs.requirements.append(Requirement(kind="os", name="os", spec=spec, source=f"{path}:classifiers"))
    needs.entry_points += [f"{path}:project.scripts.{name}"[:200] for name in list(project.get("scripts", {}))[:20]]


def _package_json(needs: Needs, path: str, text: str) -> None:
    data = json.loads(text)
    _runtime(needs, "node", data.get("engines", {}).get("node"), f"{path}:engines.node")
    _names(needs, "os", data.get("os"), _PLATFORMS, f"{path}:os")
    _names(needs, "architecture", data.get("cpu"), _PROCESSORS, f"{path}:cpu")
    scripts = data.get("scripts", {})
    needs.entry_points += [f"{path}:scripts.{name}" for name in ("build", "dev", "start") if name in scripts]


def _version_file(runtime: str) -> Any:
    def read(needs: Needs, path: str, text: str) -> None:
        line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        if re.fullmatch(r"v?\d+(\.\d+){0,2}", line):
            _runtime(needs, runtime, line.removeprefix("v"), path, inferred=True)

    return read


def _go_mod(needs: Needs, path: str, text: str) -> None:
    if match := re.search(r"^go (\d+\.\d+(?:\.\d+)?)\s*$", text[:20_000], re.MULTILINE):
        _runtime(needs, "go", f">={match[1]}", f"{path}:go")


def _cargo(needs: Needs, path: str, text: str) -> None:
    version = tomllib.loads(text).get("package", {}).get("rust-version")
    if isinstance(version, str):
        _runtime(needs, "rust", f">={version}", f"{path}:rust-version")


def _composer(needs: Needs, path: str, text: str) -> None:
    _runtime(needs, "php", json.loads(text).get("require", {}).get("php"), f"{path}:require.php")


def _pattern(runtime: str, pattern: str, key: str, *, least: bool = False) -> Any:
    """For files that are programs or XML: one well-known line, and nothing is run or resolved."""
    line = re.compile(pattern, re.MULTILINE | re.ASCII)

    def read(needs: Needs, path: str, text: str) -> None:
        if match := line.search(text[:200_000]):
            _runtime(needs, runtime, f">={match[1]}" if least else match[1], f"{path}:{key}")

    return read


def _tool_versions(needs: Needs, path: str, text: str) -> None:
    for line in text.splitlines()[:100]:
        if match := re.match(r"(python|nodejs|golang|ruby|php|rust)\s{1,20}(\d+(?:\.\d+){0,2})\s*(?:#|$)", line[:200]):
            _runtime(needs, _RUNTIME_NAMES.get(match[1], match[1]), match[2], path, inferred=True)


def _runtime_txt(needs: Needs, path: str, text: str) -> None:
    if match := re.match(r"\s{0,20}python-(\d+(?:\.\d+){1,2})\s*$", text[:100]):
        _runtime(needs, "python", match[1], path, inferred=True)


def _global_json(needs: Needs, path: str, text: str) -> None:
    _runtime(needs, "dotnet", json.loads(text).get("sdk", {}).get("version"), f"{path}:sdk.version", inferred=True)


def _dockerfile(needs: Needs, path: str, text: str) -> None:
    for line in text.splitlines()[:2000]:
        if match := _BASE_IMAGE.match(line[:300]):
            name = _RUNTIME_NAMES.get(match[1].lower(), match[1].lower())
            _runtime(needs, name, match[2], f"{path}:FROM", inferred=True)


_BASE_IMAGE = re.compile(
    r"(?i)FROM\s+(?:--platform=\S+\s+)?(?:docker\.io/)?(?:library/)?(python|node|golang|rust|ruby|php):(\d+(?:\.\d+){0,2})"
)
_READERS: dict[str, Any] = {
    "Dockerfile": _dockerfile,
    "pyproject.toml": _pyproject,
    "package.json": _package_json,
    ".python-version": _version_file("python"),
    ".nvmrc": _version_file("node"),
    ".node-version": _version_file("node"),
    "go.mod": _go_mod,
    "Cargo.toml": _cargo,
    "composer.json": _composer,
    "setup.py": _pattern("python", r"\bpython_requires\s{0,3}=\s{0,3}[\"']([^\"'\n]{1,100})[\"']", "python_requires"),
    "setup.cfg": _pattern("python", r"^python_requires\s{0,3}=\s{0,3}([^\n]{1,100})$", "python_requires"),
    "Gemfile": _pattern("ruby", r"^ruby\s{1,3}[\"']([^\"'\n]{1,50})[\"']", "ruby"),
    "pom.xml": _pattern(
        "java", r"<(?:java\.version|maven\.compiler\.(?:release|source))>(?:1\.)?(\d{1,2})<", "java.version", least=True
    ),
    "build.gradle": _pattern("java", r"JavaLanguageVersion\.of\((\d{1,2})\)", "toolchain", least=True),
    "build.gradle.kts": _pattern("java", r"JavaLanguageVersion\.of\((\d{1,2})\)", "toolchain", least=True),
    ".ruby-version": _version_file("ruby"),
    ".tool-versions": _tool_versions,
    "runtime.txt": _runtime_txt,
    "global.json": _global_json,
}


def read(
    texts: Mapping[str, str], paths: Iterable[str], env_used: Iterable[str], env_required: Iterable[str] = ()
) -> Needs:
    needs = Needs(env_used=sorted(env_used)[:200], env_required=sorted(env_required)[:200])
    documented: set[str] = set()
    for path in sorted(texts):
        name = path.rpartition("/")[2]
        if name in _ENV_EXAMPLES:
            documented |= {m[1] for line in texts[path].splitlines() if (m := _ENV_NAME.match(line[:500]))}
        elif reader := _READERS.get(name):
            try:
                reader(needs, path, texts[path])
            except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                continue  # the reader of dependencies names files that are not readable
    needs.env_documented = sorted(documented)[:200]
    starts = {
        "Dockerfile",
        "Makefile",
        "Procfile",
        "main.py",
        "manage.py",
        "app.py",
        "index.js",
        "server.js",
        "main.go",
    }
    needs.entry_points += [path for path in sorted(paths) if path in starts]
    needs.requirements = list(dict.fromkeys(needs.requirements))[:MAX_REQUIREMENTS]
    needs.conflicts = _conflicts(needs.requirements)
    return needs


def _conflicts(requirements: list[Requirement]) -> list[Conflict]:
    """Two files in one folder that cannot both be right. The parts of a larger project may differ."""
    found = []
    # An image can be there for a tool only.
    chosen = [r for r in requirements if r.kind != "configuration" and not r.source.endswith(":FROM")][:40]
    for i, one in enumerate(chosen):
        for other in chosen[i + 1 :]:
            folders = {r.source.partition(":")[0].rpartition("/")[0] for r in (one, other)}
            if (one.kind, one.name) != (other.kind, other.name) or len(folders) > 1:
                continue
            if one.kind == "runtime":
                clash = disjoint(one.spec, other.spec, one.name)
            else:
                clash = not set(one.spec.split(",")) & set(other.spec.split(","))
            if clash:
                message = f"{one.name}: {one.spec} and {other.spec} do not fit together"
                found.append(Conflict(message=message, sources=[one.source, other.source]))
    return found


# --- the answer -------------------------------------------------------------------------------------------------------


def evaluate(
    needs: Needs, system: SystemProfile, dependencies: Dependencies | None = None, tested: Iterable[Proof] = ()
) -> Compatibility:
    """The same input always gives the same answer. `tested` must come from finished runs in a real sandbox."""
    packages = dependencies.packages if dependencies else []
    results = [_check(requirement, system) for requirement in needs.requirements]
    results += _settings(needs, system)
    results += _frameworks(packages, system)
    unfit, support = _package_support(packages, system)
    results += unfit
    conflicts = needs.conflicts + (dependencies.conflicts if dependencies else [])
    states = {result.state for result in results}
    verdict: Verdict = "likely_compatible"
    if "unmet" in states:
        verdict = "incompatible"
    elif "unknown" in states or conflicts or not any(_declares_runtime(r.requirement) for r in results):
        verdict = "unknown"  # a project that states no runtime has told us nothing
    run = max((t for t in tested if t.covers(system)), key=lambda t: t.finished_at, default=None)
    basis: Literal["tested", "inferred"] = "inferred"
    if run and run.succeeded and verdict != "incompatible":
        verdict, basis = "compatible", "tested"
    elif run and (run.succeeded or verdict == "likely_compatible"):
        # Files and run contradict each other. A run can also fail because a registry was down.
        verdict = "unknown"
    return Compatibility(
        verdict=verdict,
        basis=basis,
        results=results,
        packages=support,
        conflicts=conflicts,
        tested=run,
        not_checked=_not_checked(needs, system, packages, support, run),
    )


def _not_checked(
    needs: Needs, system: SystemProfile, packages: list[Package], support: PackageSupport, run: Proof | None
) -> list[str]:
    notes = []
    if run is None:
        notes.append("Nothing was verified: the project was not run on this system.")
    elif run.succeeded:
        notes.append("It was installed and built there. Whether it does what it promises was not tested.")
    else:
        notes.append("It was tried on this system and did not succeed.")
    if not packages:
        notes.append("No package of the project is known.")
    elif quiet := len(packages) - support.fitting - support.not_fitting:
        notes.append(f"{quiet} packages do not say whether they support this system, or are not always installed.")
    if needs.env_required and system.settings is None:
        notes.append(f"It needs settings, for example {', '.join(needs.env_required[:5])}.")
    named = {name for package in packages for name in _keys(package)}
    if strangers := [name for name in system.packages if _key(name) not in named]:
        notes.append(f"The project does not name {', '.join(strangers[:5])}.")
    return notes


def _settings(needs: Needs, system: SystemProfile) -> list[Result]:
    if system.settings is None:
        return []
    results = []
    for name in needs.env_required:
        made = Requirement(kind="configuration", name=name, spec="set", source="source code", evidence="inferred")
        there = name in system.settings
        reason = "It is set" if there else "The code reads it without a default, and it is not set"
        results.append(Result(requirement=made, state="met" if there else "unknown", reason=reason))
    return results


def _key(name: str) -> str:
    ecosystem, found, rest = name.partition(":")
    return f"{ecosystem.lower()}:{canonicalize_name(rest)}" if found else canonicalize_name(name)


def _keys(package: Package) -> tuple[str, str]:
    return _key(package.name), _key(f"{package.ecosystem}:{package.name}")


def _frameworks(packages: list[Package], system: SystemProfile) -> list[Result]:
    """Packages that the system has already, against the range or the version that the project names."""
    if not system.packages:
        return []
    known: dict[str, list[Package]] = {}
    for package in packages:
        for key in _keys(package):
            known.setdefault(key, []).append(package)
    results = []
    for name, have in system.packages.items():
        found = known.get(_key(name), [])
        for package in ([p for p in found if p.direct] or found)[:5]:
            evidence: Evidence = "declared" if package.constraint else "inferred"
            made = Requirement(
                kind="package",
                name=f"{package.ecosystem}:{package.name}",
                spec=package.constraint or package.version or "any",
                source=package.sources[0],
                evidence=evidence,
            )
            results.append(
                _compare(made, have, satisfies(made.spec, have, package.ecosystem) if made.spec != "any" else True)
            )
    return results


def _package_support(packages: list[Package], system: SystemProfile) -> tuple[list[Result], PackageSupport]:
    runtimes, support, results = _named(system.runtimes), PackageSupport(), []
    for package in packages:
        if not package.required:
            continue
        name = _RUNTIME_OF.get(package.ecosystem, "")
        states: list[bool | None] = []
        if package.runtime and name in runtimes:
            fits = satisfies(package.runtime, runtimes[name], name)
            states.append(fits)
            if fits is False:
                # pip refuses such a package. npm installs it and only warns.
                evidence: Evidence = "declared" if package.ecosystem == "PyPI" else "inferred"
                results.append(_unfit(package, "runtime", name, package.runtime, evidence))
        if package.systems and system.os and system.architecture:
            fits = f"{system.os}-{system.architecture}" in package.systems
            states.append(fits)
            if not fits:
                results.append(_unfit(package, "os", "platform", ",".join(package.systems), "declared"))
        if False in states:
            support.not_fitting += 1
        elif True in states:
            support.fitting += 1
        else:
            support.silent += 1
    results.sort(key=lambda r: r.state != "unmet")
    return results[:50], support


def _unfit(package: Package, kind: Literal["runtime", "os"], name: str, spec: str, evidence: Evidence) -> Result:
    source = f"{package.sources[0]}: {package.name} {package.version}"
    made = Requirement(kind=kind, name=name, spec=spec, source=source, evidence=evidence)
    reason = f"The package {package.name} needs {name} {spec}"
    return Result(requirement=made, state="unmet" if evidence == "declared" else "unknown", reason=reason)


def _declares_runtime(requirement: Requirement) -> bool:
    return requirement.kind == "runtime" and requirement.evidence == "declared"


def _check(requirement: Requirement, system: SystemProfile) -> Result:
    if requirement.kind == "runtime":
        have = _named(system.runtimes).get(requirement.name)
        return _compare(requirement, have, satisfies(requirement.spec, have, requirement.name) if have else None)
    have = system.os if requirement.kind == "os" else system.architecture
    return _compare(requirement, have, have in requirement.spec.split(",") if have else None)


def _compare(requirement: Requirement, have: str | None, fits: bool | None) -> Result:
    what = f"{requirement.name} {requirement.spec}"
    if fits is None:
        reason = "It could not be compared" if have else "The system profile does not say"
        return Result(requirement=requirement, state="unknown", reason=f"{reason}. Needed: {what}")
    if not fits and requirement.evidence == "inferred":
        # It was made with this version, which does not say that it needs it.
        return Result(requirement=requirement, state="unknown", reason=f"Made with {what}. Others were not tried")
    return Result(requirement=requirement, state="met" if fits else "unmet", reason=f"Needed: {what}")
