"""Reads which packages a project uses, from its manifests and lock files. Nothing is installed or resolved.

Everything here is text from a stranger: names and versions must match strict patterns, and what could not be read is
named as a gap instead of being left out quietly.
"""

import configparser
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from pydantic import BaseModel, Field

from artifact_processing.versions import Conflict, satisfies

MAX_PACKAGES = 20_000
MAX_GAPS = 100
MAX_NESTING = 100
# The name of a package means something only together with the place that it comes from.
PYPI = "https://pypi.org/simple"
NPM = ("https://registry.npmjs.org/", "https://registry.yarnpkg.com/")
CRATES = ("registry+https://github.com/rust-lang/crates.io-index", "sparse+https://index.crates.io/")
GEMS = "https://rubygems.org"

_NAME = re.compile(r"(?!.*\.\.)[@A-Za-z0-9_][\w.@/~+-]{0,213}", re.ASCII)
_VERSION = re.compile(r"v?\d[\w.+!~-]{0,99}", re.ASCII)
_CONSTRAINT = re.compile(r"[\w.^~<>=!|*+, -]{1,100}", re.ASCII)


class Package(BaseModel):
    """`version` is empty when the project does not fix one. Then nobody can say what a customer will get."""

    ecosystem: str
    name: str
    version: str = ""
    constraint: str = ""
    direct: bool = False
    sources: list[str] = Field(description="The files that name it")
    depends_on: list[str] = Field(default=[], description="Keys of other packages")
    required: bool = Field(default=False, description="The lock file shows that it is installed on every system")
    runtime: str = Field(default="", description="The versions of the language that the package itself asks for")
    systems: list[str] = Field(default=[], description="The only systems it exists for. Empty: all, or not stated")

    @property
    def key(self) -> str:
        return f"{self.ecosystem}:{self.name}@{self.version}"


class Dependencies(BaseModel):
    packages: list[Package] = []
    gaps: list[str] = Field(
        default=[], description="What could not be read, so that nobody takes the list for complete"
    )
    conflicts: list[Conflict] = Field(default=[], description="A lock file that does not fit its manifest")
    unread_files: list[str] = Field(default=[], description="Lock files and manifests that could not be read")

    @property
    def unpinned(self) -> list[Package]:
        return [p for p in self.packages if not p.version]


class _Found:
    def __init__(self) -> None:
        self.packages: dict[str, Package] = {}
        self.wanted: dict[tuple[str, str, str], Package] = {}  # from manifests, without a fixed version
        # Sets, because the same package can be named a million times.
        self.sources: dict[str, set[str]] = {}
        self.needs: dict[str, set[str]] = {}
        self.conditional: set[tuple[str, str, str]] = set()  # wanted on some systems only
        self.conflicts: list[Conflict] = []
        self.gaps: dict[str, None] = {}
        self.unread: dict[str, None] = {}

    def gap(self, text: str) -> None:
        if len(self.gaps) < MAX_GAPS:
            self.gaps[text[:300]] = None

    def add(
        self,
        ecosystem: str,
        name: Any,
        version: Any,
        path: str,
        *,
        direct: bool = False,
        constraint: Any = "",
        needs: Iterable[str] = (),
        conditional: bool = False,
        required: bool = False,
        runtime: Any = "",
        systems: Iterable[str] = (),
    ) -> None:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            self.gap(f"{path}: a package name is not valid")
            return
        if ecosystem == "PyPI":
            name = canonicalize_name(name)
        if version and (not isinstance(version, str) or not _VERSION.fullmatch(version)):
            self.gap(f"{path}: a version is not valid")
            version = ""
        # A constraint can be an address with a password in it, so only version ranges are kept.
        kept = constraint.strip() if isinstance(constraint, str) and _CONSTRAINT.fullmatch(constraint.strip()) else ""
        made = Package(
            ecosystem=ecosystem, name=name, version=version or "", constraint=kept, direct=direct, sources=[path]
        )
        full = max(len(self.packages), len(self.wanted)) >= MAX_PACKAGES
        if not made.version:
            if not full:
                self.wanted.setdefault((made.key, kept, path), made)
                if conditional:
                    self.conditional.add((made.key, kept, path))
        elif made.key in self.packages or not full:
            old = self.packages.setdefault(made.key, made)
            old.direct |= direct
            old.required |= required
            if isinstance(runtime, str) and _CONSTRAINT.fullmatch(runtime.strip()):
                old.runtime = old.runtime or runtime.strip()
            old.systems = old.systems or list(systems)
            self.sources.setdefault(made.key, set()).add(path)
            self.needs.setdefault(made.key, set()).update(needs)
            full = False
        if full:
            self.gap(f"There are more than {MAX_PACKAGES} packages, the rest is left out")
            self.unread[path] = None

    def address(self, path: str) -> None:
        self.gap(f"{path}: a package comes from an address and not from the registry")


def _table(data: Any, key: str) -> dict[str, Any]:
    value = data.get(key) or {}
    if not isinstance(value, dict):
        raise ValueError
    return value


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    value = data.get(key) or []
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError
    return value


def _lines(text: str) -> Iterator[str]:
    return (line[:500] for line in text.splitlines())


# --- Python -----------------------------------------------------------------------------------------------------------


def _requirement(found: _Found, text: str, path: str) -> None:
    try:
        wanted = Requirement(text)
    except InvalidRequirement:
        found.gap(f"{path}: a line does not name a package of the registry")
        return
    if wanted.url:
        found.address(path)
    pins = [s.version for s in wanted.specifier if s.operator in ("==", "===") and "*" not in s.version]
    version = pins[0] if len(pins) == 1 and not wanted.url else ""
    found.add(
        "PyPI",
        wanted.name,
        version,
        path,
        direct=True,
        constraint=str(wanted.specifier),
        conditional=wanted.marker is not None,
    )


def _requirements(found: _Found, path: str, text: str) -> None:
    for line in _lines(text.replace("\\\n", " ")):
        line = re.split(r"(?:^|\s)#|\s--hash", line, maxsplit=1)[0].strip()
        if line.startswith(("-r", "-c", "--requirement", "--constraint")) and "://" not in line:
            continue  # that file is read on its own when it is in the archive
        if line.startswith("-e") or ("://" in line.partition(";")[0] and " @ " not in line):
            found.address(path)  # also another index, where the same name can be another package
        elif line and not line.startswith("-"):
            _requirement(found, line, path)


def _pyproject(found: _Found, path: str, text: str) -> None:
    data = tomllib.loads(text)
    project, tool = _table(data, "project"), _table(data, "tool")
    groups = [project.get("dependencies") or [], *_table(project, "optional-dependencies").values()]
    groups += _table(data, "dependency-groups").values()
    for group in groups:
        for line in group:
            if isinstance(line, str):  # a group can also include another one
                _requirement(found, line, path)
    poetry = _table(tool, "poetry")
    tables = [_table(poetry, "dependencies")]
    tables += [_table(group, "dependencies") for group in _table(poetry, "group").values()]
    for table in tables:
        for name, value in table.items():
            if name != "python":
                constraint = value.get("version") if isinstance(value, dict) else value
                found.add("PyPI", name, "", path, direct=True, constraint=constraint)


def _python_lock(found: _Found, path: str, text: str) -> None:
    """uv.lock, poetry.lock and pdm.lock."""
    rows = _rows(tomllib.loads(text), "package")
    versions: dict[str, set[str]] = {}
    for row in rows:
        versions.setdefault(canonicalize_name(str(row.get("name"))), set()).add(str(row.get("version", "")))
    always = _always_installed(rows)
    for row in rows:
        source = row.get("source") or {}
        if {"virtual", "editable", "directory"} & source.keys():
            continue  # a part of this project
        needs = row.get("dependencies") or []
        if isinstance(needs, list):
            needs = [n["name"] if isinstance(n, dict) else Requirement(n).name for n in needs]
        keys = []
        for name in map(canonicalize_name, needs):
            known = versions.get(name, set())
            if len(known) == 1:  # with several, only the resolver knows which one is meant
                keys.append(f"PyPI:{name}@{next(iter(known))}")
        if {"git", "url", "path"} & source.keys() or source.get("registry", PYPI) != PYPI:
            found.address(path)
        name = canonicalize_name(str(row.get("name")))
        found.add(
            "PyPI",
            row.get("name"),
            row.get("version"),
            path,
            needs=keys,
            required=name in always and len(versions[name]) == 1,
            runtime=row.get("python-versions") or row.get("requires_python"),
            systems=_wheel_systems(row),
        )


def _always_installed(rows: list[dict[str, Any]]) -> set[str]:
    """Not those for development, for an extra, or for some systems only. When in doubt a package is left out."""
    by_name = {canonicalize_name(str(row.get("name"))): row for row in rows}
    always = {
        name
        for name, row in by_name.items()
        if not row.get("optional")
        and not row.get("markers")
        and not row.get("marker")
        and {"main", "default"} & {*(row.get("groups") or []), row.get("category")}
    }
    # uv.lock names the project itself, and a condition stands where a package is needed.
    ahead = [n for n, row in by_name.items() if {"virtual", "editable", "directory"} & (row.get("source") or {}).keys()]
    seen = set(ahead)
    while ahead:
        for need in by_name.get(ahead.pop(), {}).get("dependencies") or []:
            if isinstance(need, dict) and not need.get("marker"):
                name = canonicalize_name(str(need.get("name")))
                if name not in seen:
                    seen.add(name)
                    ahead.append(name)
    return always | seen


_WHEEL_SYSTEMS = {"manylinux": "linux", "musllinux": "linux", "linux": "linux", "macosx": "macos", "win": "windows"}
_WHEEL_PROCESSORS = {
    "x86_64": ["x86_64"], "amd64": ["x86_64"], "aarch64": ["arm64"], "arm64": ["arm64"],
    "universal2": ["x86_64", "arm64"],
}  # fmt: skip


def _wheel_systems(row: dict[str, Any]) -> list[str]:
    """Empty when the source can be had as well, because then it can be built anywhere."""
    given = [*(row.get("wheels") or []), *(row.get("files") or [])]
    names = [str(f.get("url") or f.get("filename") or f.get("file") or "") for f in given]
    if not names or row.get("sdist") or not all(name.endswith(".whl") for name in names):
        return []
    found = set()
    for name in names[:500]:
        for tag in name[-200:-4].rpartition("-")[2].split("."):
            match = re.match(r"(manylinux|musllinux|linux|macosx|win)", tag)
            if not match:
                return []  # `any`, or something that we do not know
            processors = next((p for end, p in _WHEEL_PROCESSORS.items() if tag.endswith(end)), ["other"])
            found |= {f"{_WHEEL_SYSTEMS[match[1]]}-{processor}" for processor in processors}
    return sorted(found)


def _setup_cfg(found: _Found, path: str, text: str) -> None:
    config = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        config.read_string(text)
    except configparser.Error:
        raise ValueError from None
    groups = [config.get("options", "install_requires", fallback="")]
    if config.has_section("options.extras_require"):
        groups += [value for _, value in config.items("options.extras_require")]
    for line in _lines("\n".join(groups)):
        if line.strip():
            _requirement(found, line.strip(), path)


def _pipfile_lock(found: _Found, path: str, text: str) -> None:
    data = json.loads(text)
    for section in ("default", "develop"):
        for name, value in _table(data, section).items():
            found.add("PyPI", name, str(value.get("version", "")).removeprefix("=="), path)


# --- JavaScript -------------------------------------------------------------------------------------------------------


def _package_json(found: _Found, path: str, text: str) -> None:
    data = json.loads(text)
    for section in ("dependencies", "optionalDependencies", "devDependencies"):
        for name, constraint in _table(data, section).items():
            if isinstance(constraint, str) and re.search(r"://|^(git|github|file|link):|^[\w.-]+/", constraint):
                found.address(path)
            exact = (
                constraint if isinstance(constraint, str) and re.fullmatch(r"\d+\.\d+\.\d+[\w.+-]*", constraint) else ""
            )
            found.add("npm", name, exact, path, direct=True, constraint=constraint)


def _package_lock(found: _Found, path: str, text: str) -> None:
    data = json.loads(text)
    packages = _table(data, "packages")
    if not packages:
        _package_lock_v1(found, path, _table(data, "dependencies"), 0)
        return

    def target(place: str, name: str) -> str | None:
        """Node looks in the nearest folder first, then further up."""
        if place.count("node_modules/") > MAX_NESTING:
            raise ValueError
        while True:
            inner = f"{place}/node_modules/{name}".lstrip("/")
            if inner in packages:
                version = packages[inner].get("version")
                return f"npm:{packages[inner].get('name', name)}@{version}" if version else None
            if not place:
                return None
            place = place.rpartition("/node_modules/")[0] if "/node_modules/" in place else ""

    root = packages.get("", {})
    direct = {n for s in ("dependencies", "devDependencies", "optionalDependencies") for n in _table(root, s)}
    for place, row in packages.items():
        if "node_modules/" not in place or row.get("link"):
            continue  # the project itself and its workspaces
        name = place.rpartition("node_modules/")[2]
        needs = [target(place, n) for s in ("dependencies", "optionalDependencies") for n in _table(row, s)]
        if not str(row.get("resolved") or NPM[0]).startswith(NPM):
            found.address(path)
        found.add(
            "npm",
            row.get("name", name),
            row.get("version"),
            path,
            direct=place == f"node_modules/{name}" and name in direct,
            needs=[n for n in needs if n],
            required=not any(row.get(key) for key in ("dev", "optional", "devOptional", "peer")),
            runtime=engines.get("node") if isinstance(engines := row.get("engines"), dict) else "",
            systems=_npm_systems(row),
        )


def _npm_systems(row: dict[str, Any]) -> list[str]:
    def chosen(key: str, words: dict[str, str]) -> list[str]:
        stated = row.get(key) or []
        given = [stated] if isinstance(stated, str) else [str(g) for g in stated]
        allowed = [word for name, word in words.items() if name in given]
        if not any(not g.startswith("!") for g in given):
            allowed = [word for name, word in words.items() if f"!{name}" not in given]
        return allowed or ["other"]

    if not row.get("os") and not row.get("cpu"):
        return []
    systems = chosen("os", {"linux": "linux", "darwin": "macos", "win32": "windows"})
    return sorted(f"{s}-{p}" for s in systems for p in chosen("cpu", {"x64": "x86_64", "arm64": "arm64"}))


def _yarn_lock(found: _Found, path: str, text: str) -> None:
    """Version 1, and the later ones that look like YAML."""
    name = version = origin = ""

    def close() -> None:
        if not version or name == "__metadata":
            return
        real = name
        if "://" in origin.partition("@")[0]:
            if not origin.startswith(NPM):
                found.address(path)
        elif origin:
            rest, _, where = origin[1:].partition("@")
            real = origin[:1] + rest
            if where.startswith("workspace:"):
                return  # a part of this project
            if not where.startswith("npm:"):
                found.address(path)
        found.add("npm", real, version, path)

    for line in text.splitlines():
        if line[:1] not in ("", " ", "#"):
            close()
            first = line[:500].split(",")[0].strip().rstrip(":").strip('"')
            alias = re.fullmatch(r"@?[^@]+@npm:(@?[^@]+)@.*", first)
            name = alias[1] if alias else first[:1] + first[1:].partition("@")[0]
            version = origin = ""
        elif match := re.fullmatch(r'  (version|resolved|resolution):? "?([^"\s]{1,400})"?', line[:500]):
            if match[1] == "version":
                version = match[2]
            else:
                origin = match[2]
    close()


def _pnpm_lock(found: _Found, path: str, text: str) -> None:
    """Only the keys below `packages`, which is all that is needed. No reader for YAML is."""
    inside = False
    for line in _lines(text):
        if line[:1] not in ("", " ", "#"):
            inside = line.rstrip() == "packages:"
        elif inside and (match := re.fullmatch(r"  '?/?([^\s'(]+)(?:\([^\s']*)?'?:.{0,20}", line)):
            key = match[1]
            parts = re.fullmatch(r"(@[^@/]+/[^@/]+|[^@/]+)@(\d[^@/_]*)", key)
            parts = parts or re.fullmatch(r"(@[^/]+/[^/]+|[^/@]+)/(\d[^/_]*)(?:_.*)?", key)
            if parts:
                found.add("npm", parts[1], parts[2], path)
            else:
                found.address(path)


def _package_lock_v1(found: _Found, path: str, table: Mapping[str, Any], depth: int) -> None:
    if depth > MAX_NESTING:
        raise ValueError
    for name, row in table.items():
        if not str(row.get("resolved") or NPM[0]).startswith(NPM):
            found.address(path)
        found.add("npm", name, row.get("version"), path)
        _package_lock_v1(found, path, _table(row, "dependencies"), depth + 1)


# --- others -----------------------------------------------------------------------------------------------------------


def _go_mod(found: _Found, path: str, text: str) -> None:
    block = ""
    for line in _lines(text):
        code, _, comment = line.partition("//")
        words = code.split()
        if words[1:] == ["("]:
            block = words[0]
        elif words == [")"]:
            block = ""
        else:
            words = [block, *words] if block and words else words
            if words[:1] == ["require"] and len(words) == 3:
                found.add("Go", words[1], words[2], path, direct=comment.strip() != "indirect")
            elif words[:1] == ["replace"]:
                found.gap(f"{path}: a module is replaced by another one")


def _cargo_lock(found: _Found, path: str, text: str) -> None:
    rows = _rows(tomllib.loads(text), "package")
    versions: dict[str, set[str]] = {}
    for row in rows:
        versions.setdefault(str(row.get("name")), set()).add(str(row.get("version")))
    for row in rows:
        if "source" not in row:
            continue  # a part of this project
        if not str(row["source"]).startswith(CRATES):
            found.address(path)
        keys = []
        for need in row.get("dependencies") or []:
            name, _, rest = need.partition(" ")
            known = {rest.partition(" ")[0]} if rest else versions.get(name, set())
            if len(known) == 1:
                keys.append(f"crates.io:{name}@{next(iter(known))}")
        found.add("crates.io", row.get("name"), row.get("version"), path, needs=keys)


def _composer_lock(found: _Found, path: str, text: str) -> None:
    data = json.loads(text)
    for section in ("packages", "packages-dev"):
        for row in _rows(data, section):
            php = (row.get("require") or {}).get("php")
            always = section == "packages"
            found.add("Packagist", row.get("name"), row.get("version"), path, required=always, runtime=php)


def _gemfile_lock(found: _Found, path: str, text: str) -> None:
    section = ""
    for line in _lines(text):
        if line and not line.startswith(" "):
            section = line.strip()
        elif section == "GEM" and (m := re.fullmatch(r" {4}([\w.-]+) \((\d[\w.]*)(?:-[\w.-]+)?\)", line, re.ASCII)):
            found.add("RubyGems", m[1], m[2], path)
        elif line.startswith("  remote:") and (section != "GEM" or line.partition(":")[2].strip().rstrip("/") != GEMS):
            found.address(path)


_PARSERS: dict[str, Callable[[_Found, str, str], None]] = {
    "pyproject.toml": _pyproject,
    "setup.cfg": _setup_cfg,
    "uv.lock": _python_lock,
    "pdm.lock": _python_lock,
    "poetry.lock": _python_lock,
    "Pipfile.lock": _pipfile_lock,
    "package.json": _package_json,
    "package-lock.json": _package_lock,
    "npm-shrinkwrap.json": _package_lock,
    "yarn.lock": _yarn_lock,
    "pnpm-lock.yaml": _pnpm_lock,
    "go.mod": _go_mod,
    "Cargo.lock": _cargo_lock,
    "composer.lock": _composer_lock,
    "Gemfile.lock": _gemfile_lock,
}
_LOCKS = {
    "PyPI": {"uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock"},
    "npm": {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"},
}
LOCKFILES = frozenset(
    {
        "uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
        "pnpm-lock.yaml", "bun.lock", "bun.lockb", "go.sum", "Cargo.lock", "composer.lock", "Gemfile.lock",
    }
)  # fmt: skip
MANIFESTS = frozenset(
    {
        "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "package.json", "go.mod", "Cargo.toml", "composer.json",
        "Gemfile", "pom.xml", "build.gradle", "build.gradle.kts", "pubspec.yaml", "Package.swift", "mix.exs",
    }
)  # fmt: skip
# They name packages, but nothing here can read them. go.sum repeats go.mod, and the others stand beside a lock file.
_UNREADABLE = {
    "bun.lock", "bun.lockb", "setup.py", "pom.xml",
    "build.gradle", "build.gradle.kts", "pubspec.yaml", "Package.swift", "mix.exs",
}  # fmt: skip
_NEEDS_LOCK = {
    "Pipfile": "Pipfile.lock", "Cargo.toml": "Cargo.lock", "composer.json": "composer.lock", "Gemfile": "Gemfile.lock",
}  # fmt: skip


def is_requirements(name: str) -> bool:
    return re.fullmatch(r"[\w.-]*requirements[\w.-]*\.txt", name) is not None


def is_relevant(name: str) -> bool:
    return name in _PARSERS or is_requirements(name)


def _split(path: str) -> tuple[str, str]:
    folder, _, name = path.rpartition("/")
    return folder, name


def read(texts: Mapping[str, str], paths: list[str]) -> Dependencies:
    """`texts` holds the files that `is_relevant` names, `paths` every file of the project."""
    found = _Found()
    present = set(paths)
    for path in sorted(paths):
        folder, name = _split(path)
        lock = _NEEDS_LOCK.get(name)
        missing_lock = lock and (f"{folder}/{lock}" if folder else lock) not in present
        if name in _UNREADABLE or missing_lock:
            found.unread[path] = None
            continue
        if not is_relevant(name):
            continue
        if path not in texts:
            found.unread[path] = None
            found.gap(f"{path}: too large, or not text")
            continue
        try:
            _PARSERS.get(name, _requirements)(found, path, texts[path])
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            # The message of the parser would quote the file.
            found.unread[path] = None
            found.gap(f"{path}: not readable")
    for key, package in found.packages.items():
        package.sources, package.depends_on = sorted(found.sources[key]), sorted(found.needs[key])
    _settle(found)
    packages = sorted(found.packages.values(), key=lambda p: p.key)
    known = {p.key for p in packages}
    for package in packages:
        package.depends_on = [key for key in package.depends_on if key in known]
    return Dependencies(
        packages=packages, gaps=list(found.gaps), conflicts=found.conflicts, unread_files=list(found.unread)
    )


def _settle(found: _Found) -> None:
    """A range in a manifest is settled by the lock file beside it or in a folder above."""
    locked: dict[tuple[str, str], list[tuple[str, Package]]] = {}
    for package in found.packages.values():
        for source in package.sources:
            folder, name = _split(source)
            if name in _LOCKS.get(package.ecosystem, ()):
                locked.setdefault((package.ecosystem, package.name), []).append((folder, package))
    for key, wanted in found.wanted.items():
        folder = _split(wanted.sources[0])[0]
        hits = [
            package
            for place, package in locked.get((wanted.ecosystem, wanted.name), [])
            if not place or folder == place or folder.startswith(place + "/")
        ]
        fits = [satisfies(wanted.constraint, p.version, p.ecosystem) if wanted.constraint else None for p in hits[:20]]
        if hits and len(hits) <= 20 and not any(fit is not False for fit in fits) and key not in found.conditional:
            if len(found.conflicts) < MAX_GAPS:
                message = f"{wanted.name}: {wanted.constraint} does not fit the locked {hits[0].version}"
                found.conflicts.append(Conflict(message=message, sources=[wanted.sources[0], hits[0].sources[0]]))
        elif len(hits) <= 20:
            hits = [p for p, fit in zip(hits, fits, strict=True) if fit is not False]
            for package in hits:
                package.constraint = package.constraint or wanted.constraint
        for package in hits:
            package.direct = package.direct or wanted.direct
        if not hits:
            old = found.packages.setdefault(f"{wanted.key} {wanted.constraint}", wanted)
            old.sources = sorted({*old.sources, *wanted.sources})
