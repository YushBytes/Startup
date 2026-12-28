"""Whether a project runs on a customer's system.

Rules and test runs decide; a model only rewords the result. Documentation is read very carefully: a sentence counts
only when all of it is understood, because a missed requirement gives a weaker answer but an invented one a false one.
"""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import PurePosixPath
from typing import Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import Field

from ai_intelligence import guard
from ai_intelligence.ports import AiUnavailableError, Gateway, InvalidOutputError, Prompt
from ai_intelligence.schemas import (
    Compatibility,
    Evidence,
    Fact,
    ProjectProfile,
    ProjectRequirements,
    Requirement,
    RequirementKind,
    RequirementResult,
    SafeExtract,
    Strict,
    SystemProfile,
    TestedOn,
    Verdict,
)

type State = Literal["met", "unmet", "unknown"]
type Finding = tuple[State, str, str]  # state, reason, remedy
type Found = tuple[RequirementKind, str, str]  # kind, name, spec


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z']+", text))


_ALIASES = {
    "nodejs": "node", "node.js": "node", "python3": "python", "cpython": "python", "golang": "go",
    "jdk": "java", "jre": "java", "openjdk": "java", "postgres": "postgresql", "mongo": "mongodb",
}  # fmt: skip
_EMBEDDED = {"sqlite", "sqlite3", "duckdb", "h2"}  # databases inside the program: nothing for the customer to run
_VENDORS = {"nvidia", "amd", "intel", "apple"}
_BASES = ("observed", "declared", "inferred")


# --- requirements -----------------------------------------------------------------------------------------------------


def requirements(profile: ProjectProfile, extract: SafeExtract | None) -> ProjectRequirements:
    """What the project needs, from the profile and from plain statements in its documentation.

    Different ranges for one runtime are all kept, because each can be checked. Of several sizes the largest counts.
    """
    found: dict[Found, Requirement] = {}

    def add(key: Found, basis: Literal["observed", "declared", "inferred"], evidence: list[Evidence]) -> None:
        if key[0] in ("memory_mb", "storage_mb"):
            other = next((k for k in found if k[0] == key[0] and k != key), None)
            if other and int(other[2]) > int(key[2]):
                return
            if other:
                del found[other]
        if old := found.get(key):
            basis = min(old.basis, basis, key=_BASES.index)
            evidence = [*old.evidence, *(e for e in evidence if e not in old.evidence)][:20]
        found[key] = Requirement(kind=key[0], name=key[1], spec=key[2], basis=basis, evidence=evidence)

    for fact in profile.runtimes:
        add(_runtime(fact), fact.basis, fact.evidence)
    for fact in [*profile.databases, *profile.services]:
        name = _service(fact.value)
        if name.split()[0] not in _EMBEDDED:
            add(("service", name, "required"), fact.basis, fact.evidence)
    for file in extract.files if extract else []:
        if file.kind == "documentation":
            for line, body in _statements(file.path, file.text):
                for key in _read(body):
                    add(key, "declared", [Evidence(source="documentation", ref=f"{file.path[:280]}:{line}")])
    # shortcut: the contract holds 100 requirements and the rest is dropped, raise its limit if a real project has more
    return ProjectRequirements(requirements=list(found.values())[:100])


def _runtime(fact: Fact) -> Found:
    match = re.match(r"([a-z][a-z.+#_-]*)\s*(.*)", fact.value.lower())
    if not match:
        return "runtime", fact.value, ""
    spec = match[2]
    return "runtime", _ALIASES.get(match[1], match[1]), spec if len(spec) <= 200 else "unreadable"


def _service(value: str) -> str:
    first, _, rest = " ".join(value.lower().split()).partition(" ")
    return f"{_ALIASES.get(first, first)} {rest}".strip()


# --- statements in documentation --------------------------------------------------------------------------------------

_HEADING = re.compile(r"(#{1,6})\s+(.*)")
_BULLET = re.compile(r"( *)(?:[-*+•]|\d{1,3}[.)])\s+(.*)")

# Under any other title ("Training", "Windows", "Recommended") a statement is not about the whole project.
_NEUTRAL_TITLE = _words(
    "requirement requirements prerequisite prerequisites minimum system hardware software environment "
    "installation install installing setup getting started quick start quickstart overview about introduction "
    "documentation guide supported platforms platform compatibility and the following you need needs requires "
    "required is are this project app application"
)
_ASKS = _words("requirement requirements prerequisite prerequisites need needs requires required")
_SOFT = _words(
    "recommended recommend recommends optional optionally ideally prefer preferred preferably suggested better"
)
_HEDGE = _SOFT | _words(
    "if when unless while during for to in not no without never don't doesn't isn't aren't can cannot can't "
    "could may might should per each example tested up most less fewer under below maximum max limit typically "
    "usually sometimes previously formerly deprecated longer planned soon until except instead otherwise "
    "either"
)

_SUBJECT = (
    r"(?:(?:(?:this|the|our) )?(?:project|app|application|tool|software|package|program|product)|you|you'll|users)"
)
_TO_USE = re.compile(rf" to (?:run|install|use|start)(?: (?:{_SUBJECT}|it))?$")
_TRIGGERS = [
    re.compile(pattern)
    for pattern in (
        rf"(?:{_SUBJECT} )?(?:will |also )?(?:requires?|needs?|must have):? (?P<body>.+)",
        r"(?:minimum |system |hardware )*requirements?:? (?P<body>.+)",
        r"(?:minimum|required|at least):? (?P<body>.+)",
        rf"(?:{_SUBJECT} )?(?:only (?:runs|works) on|(?:runs|works) only on|only supports|supports only) (?P<body>.+)",
        r"supported (?:platforms?|operating systems?|os|architectures?)(?: are)?:? (?P<body>.+)",
        r"only (?P<body>[^,]+) (?:is|are) supported",
        rf"(?:{_SUBJECT} is )?(?P<body>[^,]+)[ -]only",
        r"(?P<body>[^,]+) (?:is|are) (?:required|needed|mandatory)",
    )
]
_LABEL_WORDS = _words(
    "minimum supported operating system systems os platform platforms ram memory disk storage space free gpu "
    "cpu processor architecture graphics card network internet hardware"
)


def _statements(path: str, text: str) -> Iterator[tuple[int, str]]:
    """Line number and content of each sentence that states a requirement of the whole project."""
    name_expected = PurePosixPath(path).name.lower().startswith("readme")
    titles: list[tuple[int, bool, bool]] = []  # level, neutral, asks for something
    for line, level, raw in _items(text):
        content = " ".join(raw.lower().replace("\u2019", "'").replace("`", "").split())
        is_title = level < 8 or content.endswith(":") or (content.startswith("**") and content.endswith("**"))
        if level == 9 and is_title:
            level = 8  # stays until the next title, since it may restrict everything that follows
        content = content.replace("*", "").strip()
        while titles and titles[-1][0] >= level:
            titles.pop()
        if not is_title and all(neutral for _, neutral, _ in titles):
            listed = any(asks for _, _, asks in titles)
            for index, sentence in enumerate(re.split(r"(?<=[.;!?]) ", content)):
                if body := _statement(sentence, first=index == 0, listed=listed):
                    yield line, body
        if level != 9:
            words = _words(content)
            titles.append(
                (
                    level,
                    (level == 1 and name_expected) or (bool(words) and words <= _NEUTRAL_TITLE),
                    bool(words & _ASKS),
                )
            )
            name_expected = name_expected and level != 1


def _items(text: str) -> Iterator[tuple[int, int, str]]:
    """Titles, list items and paragraphs as line, level and text. Titles have level 1 to 6, paragraphs 9, items 10 up.

    Code blocks are left out, and so are tables: their meaning depends on column headings.
    """
    items: list[tuple[int, int, list[str]]] = []
    fenced = is_open = False
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.expandtabs(4)
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced, is_open = not fenced, False
        elif fenced or not stripped or "|" in stripped:
            is_open = False
        elif heading := _HEADING.match(stripped):
            items.append((number, len(heading[1]), [heading[2]]))
            is_open = False
        elif is_open and items[-1][1] == 9 and set(stripped) in ({"="}, {"-"}):
            items[-1] = (items[-1][0], 1 if stripped[0] == "=" else 2, items[-1][2])
            is_open = False
        elif bullet := _BULLET.match(line):
            items.append((number, 10 + len(bullet[1]), [bullet[2]]))
            is_open = True
        elif is_open:
            items[-1][2].append(stripped)
        else:
            items.append((number, 9, [stripped]))
            is_open = True
    return ((number, level, " ".join(parts)) for number, level, parts in items)


def _statement(sentence: str, *, first: bool, listed: bool) -> str | None:
    """What the sentence asks for, or None when it is conditional, only advice, or about something else."""
    if len(sentence) > 300:
        return None
    parts = [part.strip() for part in re.split(r"[,()]", sentence.rstrip(" .:;!?"))]
    kept = [part for part in parts if part and not _words(part) & _SOFT]
    dropped = [part for part in parts[1:] if _words(part) & _SOFT]
    # "4 GB RAM, 8 GB recommended" states 4 GB. "16 GB RAM (optional)" states nothing.
    if _words(parts[0]) & _SOFT or any(not re.search(r"\d", part) and not _OS.search(part) for part in dropped):
        return None
    text = _TO_USE.sub("", ", ".join(kept))
    if _words(text) & _HEDGE:
        return None
    if not first and not re.match(rf"{_SUBJECT} ", text):
        return None  # "Training mode. Requires 16 GB RAM."
    for trigger in _TRIGGERS:
        if match := trigger.fullmatch(text):
            return match["body"]
    if not listed or _words(text) & {"require", "requires", "need", "needs"}:
        return None
    label, colon, _ = text.partition(":")
    return None if colon and not _words(label) <= _LABEL_WORDS else text


# --- facts in one statement -------------------------------------------------------------------------------------------

_LATER = r"(?:\+| (?:or|and) (?:later|newer|higher|above))"
_LINUX = ("ubuntu", "debian", "fedora", "centos", "rhel", "alpine")
_OS = re.compile(
    rf"\b(?P<name>linux|windows|macos|mac os x|mac os|os x|{'|'.join(_LINUX)})"
    rf"(?: (?P<version>\d{{1,4}}(?:\.\d{{1,4}})?)(?P<later>{_LATER})?)?(?![\w.]\w)"
)
_OS_ITEM = re.sub(r"\?P<\w+>", "?:", _OS.pattern)
_OS_LIST = re.compile(rf"(?:an? |the )?{_OS_ITEM}(?:(?:,? (?:and|or) |, |/){_OS_ITEM})*")
_OS_LABEL = re.compile(r"(?:supported )?(?:operating systems?|platforms?|os):? ")
_OS_REST = re.compile(
    r"$|,| and | with |[ -]only\b| (?:operating systems?|hosts?|machines?|systems?|distributions?|x86[_-]64|x64|amd64|"
    r"arm64|aarch64)\b"
)
_ARCH = re.compile(r"\b(?:(x86[_-]64|x64|amd64)|(arm64|aarch64|apple silicon))\b")
_ARCH_WORDS = _words("a an cpu cpus processor processors architecture architectures supported only or system machine")
_SIZE = re.compile(r"(?<![\w.])(\d{1,6}(?:\.\d{1,2})?)(?: ?[-\u2013] ?\d{1,6}(?:\.\d{1,2})?)? ?([mgt])i?b\b")
_MB = {"m": 1, "g": 1024, "t": 1024 * 1024}
_MEMORY = {"ram", "memory"}
_STORAGE = {"disk", "storage", "ssd", "hdd", "drive"}
_SIZE_WORDS = (
    _MEMORY
    | _STORAGE
    | _words("at least a an minimum min of free available system space hard or more is with machine computer")
)
_GPU_WORDS = _VENDORS | _words(
    "a an at least one gpu cuda graphics card dedicated discrete compatible capable enabled or with vram of"
)
_DRIVER = re.compile(
    rf"(?:an? )?(?:(nvidia|amd|intel) )?(?:gpu |graphics )?drivers?(?: version)? "
    rf"(>= ?|at least )?(\d{{1,5}}(?:\.\d{{1,5}}){{0,3}})({_LATER})?"
)
_NETWORK_WORDS = _words("a an active stable working internet network connection access connectivity")


def _family(name: str) -> str:
    return "linux" if name in _LINUX else "macos" if name not in ("linux", "windows") else name


def _read(body: str) -> Iterator[Found]:
    systems = _operating_systems(body)
    if systems:
        exact = any(match["version"] or match["name"] in _LINUX for match in systems)
        name = ", ".join(match[0] for match in systems) if exact else "operating system"
        yield "os", name, ",".join(sorted({_family(match["name"]) for match in systems}))
    pieces = [piece.replace(":", " ").strip() for piece in re.split(r",|/|&| and ", _OS.sub(" ", body))]
    if len({_family(match["name"]) for match in _OS.finditer(body)}) < 2:  # not "Linux x86_64 and macOS arm64"
        names = {
            "x86_64" if match[1] else "arm64"
            for piece in pieces
            if _words(_ARCH.sub(" ", piece)) <= _ARCH_WORDS
            for match in _ARCH.finditer(piece)
        }
        if names:
            yield "architecture", "processor", ",".join(sorted(names))
    for piece in pieces:
        words = _words(_SIZE.sub(" ", piece))
        sizes = [int(float(number) * _MB[unit]) for number, unit in _SIZE.findall(piece)]
        if sizes and min(sizes) > 0 and words <= _SIZE_WORDS:
            if words & _MEMORY and not words & _STORAGE:
                yield "memory_mb", "memory", str(min(sizes))
            elif words & _STORAGE and not words & _MEMORY:
                yield "storage_mb", "storage", str(min(sizes))
        elif words <= _GPU_WORDS and ("gpu" in words or {"graphics", "card"} <= words):
            vendors = (words & _VENDORS) or ({"nvidia"} if "cuda" in words else {"any"})
            yield "gpu", piece if sizes else "gpu", ",".join(sorted(vendors))
        elif (driver := _DRIVER.fullmatch(piece)) and (driver[2] or driver[4]):
            yield "gpu_driver", driver[1] or "gpu", f">={driver[3]}"
        elif words <= _NETWORK_WORDS and ("internet" in words or len(words & {"network", "access", "connection"}) > 1):
            yield "network", "internet", "required"


def _operating_systems(body: str) -> list[re.Match[str]]:
    body = _OS_LABEL.sub("", body, count=1) if _OS_LABEL.match(body) else body
    match = _OS_LIST.match(body)
    if not match:
        return []
    rest = body[match.end() :]
    # "Linux or Docker", "Linux (Windows through WSL)" and "Windows Terminal" do not restrict the system.
    if " or " in rest or "wsl" in rest or _OS.search(rest) or not _OS_REST.match(rest):
        return []
    return list(_OS.finditer(match[0]))


# --- versions ---------------------------------------------------------------------------------------------------------

_TOKEN = re.compile(r"(\^|~>|~=|~|>=|<=|>|<|==|=|!=)?v?(\d{1,9}(?:\.\d{1,9}){0,3})((?:\.[x*]){0,3})(\+)?")
_UNSTABLE = re.compile(r"nightly|dev|canary|snapshot|preview|next|alpha|beta|rc|ea\b")


def _ranges(spec: str, name: str) -> list[SpecifierSet] | None:
    """Alternatives, one of which must hold. None when any part is not understood."""
    text = _java(" ".join(spec.lower().split()), name)
    if "===" in text:  # compares letters, not versions
        return None
    if name == "python":  # its own rules differ: ">3.8" allows 3.8.1, but not in npm
        try:
            return [SpecifierSet(text)]
        except InvalidSpecifier:
            pass
    text = re.sub(r" or (?:later|newer|higher|above)\b", "+", text)
    result = []
    for option in text.split("||"):
        option = re.sub(r"^\s*(\S+) - (\S+)\s*$", r">=\1 <=\2", option)
        option = re.sub(r"([<>=~^!]) +", r"\1", option)
        clauses: list[str] = []
        for token in re.split(r"[,\s]+", option.strip()):
            if token in ("", "*", "x", "any"):
                if text and not option.strip():
                    return None  # "||" with nothing on one side
                continue
            clause = _clause(token)
            if clause is None:
                return None
            clauses.append(clause)
        try:
            result.append(SpecifierSet(",".join(clauses)))
        except InvalidSpecifier:
            return None
    return result


def _clause(token: str) -> str | None:
    match = _TOKEN.fullmatch(token)
    if not match:
        try:
            return str(SpecifierSet(token))  # for example ">=3.12rc1"
        except InvalidSpecifier:
            return None
    operator, version, wild, plus = match[1] or "", match[2], bool(match[3]), bool(match[4])
    parts = [int(part) for part in version.split(".")]
    partial = wild or len(parts) < 3

    def next_after(index: int) -> str:
        return ".".join(str(part) for part in [*parts[:index], parts[index] + 1])

    if plus:
        return None if operator or wild else f">={version}"
    if operator == "^":
        index = next((i for i, part in enumerate(parts) if part), len(parts) - 1)
        return f">={version},<{next_after(index)}"
    if operator == "~":
        return f">={version},<{next_after(min(1, len(parts) - 1))}"
    if operator in ("~=", "~>"):
        return f"~={version}" if len(parts) > 1 and not wild else None
    if operator == ">" and partial:
        return f">={next_after(len(parts) - 1)}"
    if operator == "<=" and partial:
        return f"<{next_after(len(parts) - 1)}"
    if operator in (">=", "<", ">", "<="):
        return f"{operator}{version}"
    return f"{'!=' if operator == '!=' else '=='}{version}{'.*' if partial else ''}"


def _java(text: str, name: str) -> str:
    return re.sub(r"(?<![\d.])1\.(?=\d)", "", text) if name == "java" else text  # Java 8 calls itself 1.8


def _version(text: str, name: str = "") -> Version | None:
    text = _java(text.strip().lower(), name)
    try:
        return Version(Version(text).public)
    except InvalidVersion:
        match = re.match(r"(?:[a-z]{1,20} ?)?v?(\d{1,9}(?:\.\d{1,9}){0,3})(?![\d.])", text)
        return Version(match[1]) if match and not _UNSTABLE.search(text) else None


def _allows(spec: str, version: str, name: str = "") -> bool | None:
    """None when either cannot be read, or when the version is too short to tell ("3" for ">=3.12")."""
    options, have = _ranges(spec, name), _version(version, name)
    if options is None or have is None:
        return None
    samples = [have]
    if len(have.release) < 3 and str(have) == have.base_version:
        # "3.12" can be any 3.12.x: try both ends and every limit in between.
        limits = [Version(s.version.removesuffix(".*")) for option in options for s in option]
        inside = [v for v in limits if v.release[: len(have.release)] == have.release]
        samples += [Version(f"{have}.999999"), *inside, *(Version(f"{v.base_version}.0.1") for v in inside)]
    answers = {any(option.contains(v, prereleases=True) for option in options) for v in samples}
    return answers.pop() if len(answers) == 1 else None


# --- evaluation -------------------------------------------------------------------------------------------------------


def evaluate(requirements: ProjectRequirements, system: SystemProfile, tested: Iterable[TestedOn]) -> Compatibility:
    """The verdict, by rules only.

    A requirement that we inferred can lower the verdict to unknown but never makes it incompatible. A passed test does
    not cover what the customer has not told us, so an open question about anything but the runtime also means unknown.
    """
    wanted = requirements.requirements
    results = [_check(requirement, wanted, system) for requirement in wanted]
    required = {r.name for r in wanted if r.kind == "runtime"}
    matching = [test for test in tested if _same_system(test.system, system, required)]
    failed = next((test for test in matching if not test.passed), None)
    passed = next((test for test in matching if test.passed), None)
    unmet = [result for result in results if result.state == "unmet"]

    if any(result.requirement.basis != "inferred" for result in unmet):
        return Compatibility(verdict="incompatible", results=results)
    if failed:
        return Compatibility(verdict="incompatible", results=results, tested=failed.ref)
    if not unmet and passed and all(r.state == "met" or r.requirement.kind == "runtime" for r in results):
        return Compatibility(verdict="compatible", results=results, tested=passed.ref)
    if results and all(result.state == "met" for result in results):
        return Compatibility(verdict="likely_compatible", results=results)
    return Compatibility(verdict="unknown", results=results)


def _runtimes(system: SystemProfile) -> dict[str, str]:
    return {_ALIASES.get(name.lower(), name.lower()): version for name, version in system.runtimes.items()}


def _same_system(test: SystemProfile, system: SystemProfile, required: set[str]) -> bool:
    """Same OS, architecture and minor version of the runtimes that matter. What one side does not state is no match."""
    if not (test.os and test.os == system.os and test.architecture and test.architecture == system.architecture):
        return False
    if test.os_version and system.os_version:
        major = [re.findall(r"\d+", text)[:1] for text in (test.os_version, system.os_version)]
        if major[0] != major[1]:
            return False
    theirs, ours = _runtimes(test), _runtimes(system)
    for name in required or theirs:
        one, two = _version(theirs.get(name, ""), name), _version(ours.get(name, ""), name)
        if one is None or two is None or (one.major, one.minor) != (two.major, two.minor):
            return False
    return True


def _check(requirement: Requirement, wanted: list[Requirement], system: SystemProfile) -> RequirementResult:
    if requirement.kind in ("os", "architecture") and _contradiction(requirement.kind, wanted):
        what = "operating system" if requirement.kind == "os" else "processor"
        reason = f"The project's statements about the {what} contradict each other."
        finding: Finding = ("unknown", reason, "Ask the developer.")
    else:
        finding = _CHECKS[requirement.kind](requirement, system)
    state, reason, remedy = finding
    if state == "unmet" and requirement.basis == "inferred":
        reason += " This requirement is our estimate, not a statement by the developer."
    return RequirementResult(
        requirement=requirement,
        state=state,
        reason=guard.clean_line(reason, 300),
        remedy="" if state == "met" else guard.clean_line(remedy, 300),
    )


def _names(spec: str) -> set[str]:
    return {name.strip().lower() for name in spec.split(",") if name.strip()}


def _contradiction(kind: str, wanted: list[Requirement]) -> bool:
    accepted = [_names(r.spec) for r in wanted if r.kind == kind and r.basis != "inferred"]
    return len(accepted) > 1 and not set.intersection(*accepted)


def _os(requirement: Requirement, system: SystemProfile) -> Finding:
    accepted = _names(requirement.spec)
    names = " or ".join(sorted(accepted))
    if not accepted or system.os is None:
        return (
            "unknown",
            f"Needs {names or 'an operating system that is not named'}; yours is not known.",
            "Tell us it.",
        )
    if system.os not in accepted:
        return "unmet", f"Needs {names}; you have {system.os}.", f"Use a computer or virtual machine with {names}."
    exact = [match for match in _OS.finditer(requirement.name.lower()) if _family(match["name"]) == system.os]
    if not exact or any(_os_fits(match, (system.os_version or "").lower()) for match in exact):
        return "met", f"Runs on {system.os}.", ""
    label = " or ".join(match[0] for match in exact)[:100]
    return "unknown", f"Needs {label}; we cannot tell whether your version of {system.os} fits.", f"Check for {label}."


def _os_fits(match: re.Match[str], stated: str) -> bool:
    if match["name"] in _LINUX and match["name"] not in stated:
        return False
    if not match["version"]:
        return True
    number = re.search(r"\d{1,9}(?:\.\d{1,9}){0,3}", stated)
    if not number:
        return False
    want, have = Version(match["version"]), Version(number[0])
    return have.release[: len(want.release)] == want.release or bool(match["later"] and have >= want)


def _architecture(requirement: Requirement, system: SystemProfile) -> Finding:
    accepted = _names(requirement.spec)
    names = " or ".join(sorted(accepted))
    if not accepted or system.architecture is None:
        return "unknown", f"Needs a processor of type {names or 'unknown'}; yours is not known.", "Tell us its type."
    if system.architecture in accepted:
        return "met", f"Runs on {system.architecture} processors.", ""
    return (
        "unmet",
        f"Needs a processor of type {names}; yours is {system.architecture}.",
        f"Use a computer with {names}, or ask the developer for a version for {system.architecture}.",
    )


def _runtime_check(requirement: Requirement, system: SystemProfile) -> Finding:
    name = _ALIASES.get(requirement.name.lower(), requirement.name.lower())
    label = f"{name[:60]} {requirement.spec[:80]}".strip()
    have = _runtimes(system).get(name)
    if have is None:
        return (
            "unknown",
            f"Needs {label}; we do not know whether you have it.",
            f"Install {label} or tell us your version.",
        )
    fits = True if requirement.spec.strip() in ("", "*") else _allows(requirement.spec, have, name)
    if fits is None:
        return "unknown", f"Needs {label}; we cannot tell whether version {have} fits.", "Tell us the full version."
    if fits:
        return "met", f"Needs {label}; you have {have or 'it'}.", ""
    if re.fullmatch(r"v?[\d.]+", requirement.spec.strip()):
        # From a Dockerfile or .python-version: what the developer uses, not a limit.
        reason = f"The project uses {label}; you have {have}, which may or may not work."
        return "unknown", reason, f"Install {label} to be sure."
    return "unmet", f"Needs {label}; you have {have}.", f"Install {label}."


def _size(what: str, have: Callable[[SystemProfile], int | None], slack: float) -> Callable[..., Finding]:
    def check(requirement: Requirement, system: SystemProfile) -> Finding:
        stated = have(system)
        if not re.fullmatch(r"[0-9]{1,12}", requirement.spec.strip()):
            return "unknown", f"The amount of {what} that the project needs is not clear.", "Ask the developer."
        need = int(requirement.spec)
        if stated is None:
            return "unknown", f"Needs {need} MB of {what}; yours is not known.", f"Tell us how much {what} you have."
        if stated >= need:
            return "met", f"Needs {need} MB of {what}; you have {stated} MB.", ""
        state: State = "unknown" if stated >= need * slack else "unmet"
        return state, f"Needs {need} MB of {what}; you have {stated} MB.", f"Free or add {need - stated} MB of {what}."

    return check


def _gpu(requirement: Requirement, system: SystemProfile) -> Finding:
    accepted = _names(requirement.spec)
    names = "GPU" if accepted == {"any"} else f"{' or '.join(sorted(accepted))} GPU"
    vendor = (system.gpu_vendor or "").strip().lower()
    if not accepted or not vendor:
        return "unknown", f"Needs a {names}; yours is not known.", "Tell us which GPU you have."
    if vendor == "none":
        return "unmet", f"Needs a {names}; you have no GPU.", f"Use a computer or cloud service with a {names}."
    if "any" in accepted or accepted & _words(vendor):
        if _SIZE.search(requirement.name.lower()):
            return (
                "unknown",
                f"Needs {requirement.name[:100]}; we do not check GPU memory.",
                "Compare it with your GPU.",
            )
        return "met", f"Needs a {names}; you have {vendor}.", ""
    if _words(vendor) & _VENDORS:
        return "unmet", f"Needs a {names}; you have {vendor}.", f"Use a computer or cloud service with a {names}."
    return "unknown", f"Needs a {names}; we do not recognise {vendor}.", "Tell us who made your GPU."


def _gpu_driver(requirement: Requirement, system: SystemProfile) -> Finding:
    name = requirement.name.lower()
    label = f"{name[:60]} driver {requirement.spec[:80]}"
    vendor = (system.gpu_vendor or "").strip().lower()
    if vendor == "none":
        return "unmet", f"Needs {label}; you have no GPU.", "Use a computer or cloud service with a suitable GPU."
    if name in _VENDORS and name not in _words(vendor):
        if _words(vendor) & _VENDORS:
            return "unmet", f"Needs {label}; you have a GPU by {vendor}.", f"Use a computer with a GPU by {name}."
        return "unknown", f"Needs {label}; the maker of your GPU is not known.", "Tell us who made your GPU."
    fits = _allows(requirement.spec, system.gpu_driver) if system.gpu_driver and requirement.spec.strip() else None
    if fits is None:
        return "unknown", f"Needs {label}; we cannot tell whether yours fits.", "Tell us your driver version."
    if fits:
        return "met", f"Needs {label}; you have {system.gpu_driver}.", ""
    return "unmet", f"Needs {label}; you have {system.gpu_driver}.", f"Install {label}."


def _network(requirement: Requirement, system: SystemProfile) -> Finding:
    if system.network is None:
        return "unknown", "Needs a network connection; we do not know whether you have one.", "Connect the computer."
    if system.network:
        return "met", "Needs a network connection; you have one.", ""
    return "unmet", "Needs a network connection; you have none.", "Connect the computer to the network."


def _service_check(requirement: Requirement, system: SystemProfile) -> Finding:
    name = _service(requirement.name)
    label = name[:100]
    if any(have == name or have.startswith(f"{name} ") for have in map(_service, system.services)):
        return "met", f"Needs {label}; you have it.", ""
    # A list of services is rarely complete, so a missing name proves nothing.
    return "unknown", f"Needs {label}; you have not listed it.", f"Set up {label}, or tell us that you have it."


_CHECKS: dict[RequirementKind, Callable[[Requirement, SystemProfile], Finding]] = {
    "os": _os,
    "architecture": _architecture,
    "runtime": _runtime_check,
    # The firmware keeps part of the memory: a computer sold with 8 GB often reports 7.6.
    "memory_mb": _size("memory", lambda system: system.memory_mb, 0.9),
    "storage_mb": _size("storage", lambda system: system.storage_mb, 1),
    "gpu": _gpu,
    "gpu_driver": _gpu_driver,
    "network": _network,
    "service": _service_check,
}


# --- explanation ------------------------------------------------------------------------------------------------------


class Explanation(Strict):
    verdict: Verdict = Field(description="Copy the given verdict")
    text: str = Field(min_length=1, max_length=1500)


PROMPT = Prompt(
    task="compatibility",
    version="compatibility-1",
    instructions=(
        "Rules have already checked whether a project runs on a customer's computer. Reword the reasons for the "
        "customer in at most six short, plain sentences: first what is not met, then what is not known, with the "
        "remedies given. Use only the given results. Add no facts, numbers, links or advice of your own. Do not say "
        "whether the project is compatible, works or is safe; the verdict is shown above your text. Copy the verdict "
        "into its field unchanged."
    ),
    output=Explanation,
)

_OPENING: dict[Verdict, str] = {
    "compatible": "The project passed a test on a system like yours, and no known requirement speaks against it.",
    "likely_compatible": "Your system meets every requirement we know of, but there is no test on a system like yours.",
    "incompatible": "Your system does not meet a requirement of the project.",
    "unknown": "We cannot tell yet whether the project runs on your system.",
}
_POSITIVE = re.compile(
    r"(?<!not )\bcompatible\b|\b(?:will|should|can|does) (?:run|work)|\b(?:runs|works) (?:on|with|fine|well)|"
    r"\b(?:all|every|everything)\b[^.]{0,60}\b(?:met|fine|satisfied|good|ready)\b|\bmeets? (?:all|every)|\bready to\b"
)
_NEGATIVE = re.compile(
    r"\bincompatible\b|\bnot (?:be )?compatible\b|\b(?:will|does|can|should) ?not (?:run|work|install|meet)|"
    r"\b(?:won't|can't|doesn't|shouldn't) (?:run|work|install|meet)|\bnot met\b|\bunmet\b|\bfails?\b"
)


def explain(gateway: Gateway, compatibility: Compatibility) -> str:
    """The result in words. The first sentence is always ours, and so is the rest if the model's is not usable."""
    verdict = compatibility.verdict
    opening = _OPENING[verdict]
    if verdict == "incompatible" and compatibility.tested:
        opening = "The project failed a test on a system like yours."
    results = sorted(compatibility.results, key=lambda r: ("unmet", "unknown", "met").index(r.state))
    if not results:
        return opening
    plain = " ".join(f"{r.reason} {r.remedy}".strip() for r in results if r.state != "met")
    # Only the results: no evidence, no test details and nothing else about the customer's system.
    facts = json.dumps(
        [{"state": r.state, "reason": r.reason, "remedy": r.remedy} for r in results], ensure_ascii=False
    )
    try:
        answer = gateway.complete(PROMPT, {"verdict": verdict, "results": facts}).value
    except (AiUnavailableError, InvalidOutputError):  # fmt: skip
        return f"{opening} {plain}".strip()
    text = guard.clean_line(answer.text, 1500)
    usable = text and answer.verdict == verdict and _faithful(text, verdict, facts)
    return f"{opening} {text if usable else plain}".strip()


def _faithful(text: str, verdict: Verdict, facts: str) -> bool:
    lower = text.lower().replace("\u2019", "'")
    if guard.unsupported_claims(text) or "://" in lower or "www." in lower:
        return False
    if verdict in ("incompatible", "unknown") and _POSITIVE.search(lower):
        return False
    if verdict != "incompatible" and _NEGATIVE.search(lower):
        return False
    return set(re.findall(r"\d+(?:\.\d+)*", lower)) <= set(re.findall(r"\d+(?:\.\d+)*", facts))
