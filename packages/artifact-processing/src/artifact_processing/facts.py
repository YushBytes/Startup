"""One pass over an archive: what is in it, and what the secret and pattern rules find.

The result depends only on the bytes and on the version of this code, so it can be made again at any time.
"""

import hashlib
import logging
from collections import Counter
from collections.abc import Callable
from typing import IO, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from artifact_processing import compatibility, dependencies, pattern_rules, secret_rules
from artifact_processing.archive import Archive, Entry, Format, Limits
from artifact_processing.checks import Finding

log = logging.getLogger(__name__)

SCHEMA_VERSION = "2"
MAX_TEXT = 2 * 1024 * 1024  # of one file, for the rules
MAX_KEPT = 5 * 1024 * 1024  # of one lock file
MAX_KEPT_TOTAL = 25 * 1024 * 1024
MAX_EXCERPT = 200_000  # characters of one file for the AI service
MAX_EXCERPTS_TOTAL = 4_000_000
MAX_FINDINGS = 5000

ExcerptKind = Literal["manifest", "lockfile", "documentation", "licence", "config"]

_LANGUAGES = {
    "py": "Python", "js": "JavaScript", "jsx": "JavaScript", "mjs": "JavaScript", "cjs": "JavaScript",
    "ts": "TypeScript", "tsx": "TypeScript", "go": "Go", "java": "Java", "kt": "Kotlin", "rs": "Rust", "rb": "Ruby",
    "php": "PHP", "cs": "C#", "cpp": "C++", "cc": "C++", "c": "C", "h": "C", "swift": "Swift", "dart": "Dart",
    "scala": "Scala", "sh": "Shell", "ps1": "PowerShell", "sql": "SQL", "vue": "Vue", "svelte": "Svelte",
}  # fmt: skip
# Copies of other people's code say nothing about this project. The rules read them all the same.
_FOREIGN = {"node_modules", "vendor", "venv", ".venv", "site-packages", ".git", "__pycache__"}
_TESTS = {"test", "tests", "spec", "examples"}
_CONFIG = {
    ".env.example", ".env.sample", ".env.template", ".python-version", ".nvmrc", ".node-version", "Dockerfile",
    "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml", "Makefile", "Procfile", "tsconfig.json",
}  # fmt: skip


class File(BaseModel):
    path: str
    size: int
    sha256: str
    language: str | None = None
    binary: bool = False


class Excerpt(BaseModel):
    path: str
    kind: ExcerptKind
    text: str


class Facts(BaseModel):
    """Paths leave out `root`, the one folder that archives of a repository usually put everything in."""

    schema_version: str = SCHEMA_VERSION
    artifact_id: UUID
    sha256: str
    root: str = ""
    files: list[File]
    links: list[str] = []
    expanded_bytes: int
    languages: dict[str, int] = Field(default={}, description="Bytes of source text, without copies of other code")
    manifests: list[str] = []
    lockfiles: list[str] = []
    documentation: list[str] = []
    licences: list[str] = []
    dependencies: dependencies.Dependencies
    needs: compatibility.Needs
    excerpts: list[Excerpt] = Field(default=[], description="Text for the AI service. Untrusted")


def load(data: bytes | None, sha256: str) -> Facts | None:
    """None: there are none for exactly this file, or another version of this code wrote them. A new scan makes them."""
    try:
        facts = Facts.model_validate_json(data) if data else None
    except ValidationError:
        log.warning("stored facts are not readable")
        return None
    return facts if facts and facts.sha256 == sha256 else None


class Inspection(BaseModel):
    facts: Facts
    secrets: list[Finding]
    patterns: list[Finding]
    partly_read: list[str]  # too long for the rules
    notes: list[Finding]  # about the archive itself


def _kind(path: str) -> ExcerptKind | None:
    folder, _, name = path.rpartition("/")
    lower = name.lower()
    if name in dependencies.LOCKFILES:
        return "lockfile"
    if name in dependencies.MANIFESTS or dependencies.is_requirements(name):
        return "manifest"
    if lower.startswith(("licence", "license", "copying")):
        return "licence"
    if name in _CONFIG:
        return "config"
    if lower.startswith(("readme", "install", "changelog")) or (
        lower.endswith((".md", ".rst")) and folder.partition("/")[0].lower() in ("", "docs", "doc")
    ):
        return "documentation"
    return None


class _Reader:
    def __init__(self) -> None:
        self.files: list[File] = []
        self.links: list[str] = []
        self.texts: dict[str, str] = {}
        self.kept = 0
        self.env_used: set[str] = set()
        self.env_required: set[str] = set()
        self.secrets: list[Finding] = []
        self.patterns: list[Finding] = []
        self.partly_read: list[str] = []

    def file(self, entry: Entry, pieces: Callable[[], bytes | None]) -> None:
        digest, text, size = hashlib.sha256(), bytearray(), 0
        name = entry.path.rpartition("/")[2]
        relevant = _kind(entry.path) is not None or compatibility.is_relevant(name) or _below_root(entry.path)
        limit = MAX_KEPT if relevant else MAX_TEXT
        while (piece := pieces()) is not None:
            digest.update(piece)
            size += len(piece)
            if len(text) < limit:
                text += piece[: limit - len(text)]
        wide = text.startswith((b"\xff\xfe", b"\xfe\xff"))
        binary = b"\0" in text[:8192] and not wide
        extension = name.rpartition(".")[2].lower() if "." in name else ""
        self.files.append(
            File(
                path=entry.path,
                size=size,
                sha256=digest.hexdigest(),
                language=_LANGUAGES.get(extension),
                binary=binary,
            )
        )
        self._more(self.patterns, pattern_rules.scan_file(entry.path, bytes(text[:16])))
        if binary:
            self._more(self.secrets, secret_rules.scan_binary(entry.path, bytes(text)))
            return
        content = text.decode("utf-16" if wide else "utf-8", "replace")
        if size > len(text) or len(text) > MAX_TEXT:
            self.partly_read.append(entry.path)
        scanned = content[:MAX_TEXT]
        self._more(self.secrets, secret_rules.scan(entry.path, scanned))
        self._more(self.patterns, pattern_rules.scan_text(entry.path, scanned))
        if len(self.env_used) < 1000 and not _foreign(entry.path):
            self.env_used |= compatibility.env_names_used(scanned)
            if _TESTS.isdisjoint(entry.path.lower().split("/")):
                self.env_required |= compatibility.env_names_required(scanned)
        if relevant and size == len(text) and self.kept + len(content) <= MAX_KEPT_TOTAL and not _foreign(entry.path):
            self.kept += len(content)
            self.texts[entry.path] = content

    @staticmethod
    def _more(known: list[Finding], found: list[Finding]) -> None:
        # The ones that block must never be crowded out by thousands of harmless ones.
        limit = MAX_FINDINGS * (2 if any(f.blocking for f in found) else 1)
        known += sorted(found, key=lambda f: not f.blocking)[: max(0, limit - len(known))]


def _foreign(path: str) -> bool:
    return not _FOREIGN.isdisjoint(path.split("/")[:-1])


def _below_root(path: str) -> bool:
    """Whether the path would be relevant once the common folder is left out."""
    return _kind(path.partition("/")[2]) is not None


def _common_root(paths: list[str]) -> str:
    first = {path.partition("/")[0] for path in paths}
    return first.pop() if len(first) == 1 and all("/" in path for path in paths) else ""


def inspect(file: IO[bytes], form: Format, size: int, limits: Limits, artifact_id: UUID, sha256: str) -> Inspection:
    archive, reader = Archive(file, form, size, limits), _Reader()
    for entry, pieces in archive.walk():
        if entry.kind == "file":
            reader.file(entry, lambda source=pieces: next(source, None))  # type: ignore[misc]
        elif entry.kind == "link":
            reader.links.append(entry.path)
    root = _common_root([f.path for f in reader.files] + reader.links)

    def short(path: str) -> str:
        return path[len(root) + 1 :] if root and path.startswith(root + "/") else path

    def findings(found: list[Finding]) -> list[Finding]:
        return [f.model_copy(update={"subject": short(f.subject)}) for f in found]

    files = sorted((f.model_copy(update={"path": short(f.path)}) for f in reader.files), key=lambda f: f.path)
    texts = {short(path): text for path, text in reader.texts.items()}
    own = [f for f in files if not _foreign(f.path)]
    kinds: dict[str, list[str]] = {}
    for f in own:
        if kind := _kind(f.path):
            kinds.setdefault(kind, []).append(f.path)
    languages: Counter[str] = Counter()
    for f in own:
        if f.language and not f.binary:
            languages[f.language] += f.size
    paths = [f.path for f in own]
    named = dependencies.MANIFESTS | dependencies.LOCKFILES
    copied = sum(_foreign(f.path) and f.path.rpartition("/")[2] in named for f in files)
    packages = dependencies.read(texts, paths)
    if copied:
        packages.gaps.append(f"{copied} files with dependencies are in copies of other code, and were not read")
    facts = Facts(
        artifact_id=artifact_id,
        sha256=sha256,
        root=root,
        files=files,
        links=sorted(map(short, reader.links)),
        expanded_bytes=sum(f.size for f in files),
        languages=dict(languages.most_common()),
        manifests=kinds.get("manifest", []),
        lockfiles=kinds.get("lockfile", []),
        documentation=kinds.get("documentation", []),
        licences=kinds.get("licence", []),
        dependencies=packages,
        needs=compatibility.read(texts, paths, reader.env_used, reader.env_required),
        excerpts=_excerpts(texts),
    )
    notes = [
        Finding(
            rule="case_collision",
            severity="low",
            message="On Windows and macOS this is the same file as another one",
            subject=short(path),
        )
        for path in archive.collisions
    ]
    return Inspection(
        facts=facts,
        secrets=findings(reader.secrets),
        patterns=findings(reader.patterns),
        partly_read=sorted(map(short, reader.partly_read)),
        notes=notes,
    )


def _excerpts(texts: dict[str, str]) -> list[Excerpt]:
    """Files near the top first. A cut lock file or manifest could not be read, so only prose is cut."""
    order = {"manifest": 0, "documentation": 1, "config": 2, "licence": 3, "lockfile": 4}
    chosen: list[Excerpt] = []
    total = 0
    for path in sorted(texts, key=lambda p: (p.count("/"), order.get(_kind(p) or "", 9), p)):
        kind = _kind(path)
        if kind is None or len(path) > 300 or not texts[path].strip():
            continue
        text = texts[path]
        if len(text) > MAX_EXCERPT:
            if kind not in ("documentation", "licence"):
                continue
            text = text[:MAX_EXCERPT]
        if len(chosen) < 100 and total + len(text) <= MAX_EXCERPTS_TOTAL:
            total += len(text)
            chosen.append(Excerpt(path=path, kind=kind, text=text))
    return chosen
