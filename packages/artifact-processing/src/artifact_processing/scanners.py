"""The two checks that need another program: ClamAV for malware, and OSV for known vulnerabilities.

Each answers with a check. When the program is missing, old, slow or unclear, the check says so and is never a pass.
"""

import socket
import struct
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import IO, Any, Literal, Protocol

import httpx2

from artifact_processing.checks import SEVERITIES, Check, Finding, Severity, finished, unfinished
from artifact_processing.dependencies import Dependencies, Package

CHUNK = 1024 * 1024


class ScannerError(Exception):
    """The scanner gave no usable answer. The message is safe to show."""


# --- malware ----------------------------------------------------------------------------------------------------------


class MalwareScanner(Protocol):
    def scan(self, file: IO[bytes]) -> Check: ...

    def signatures(self) -> tuple[str, datetime]:
        """The version, and when its signatures were made."""


class ClamAV:
    """Talks to `clamd` over TCP. The file is sent to it, so nothing of ours has to open the content.

    clamd must have `AlertExceedsMax yes`. Without it, it calls a file clean that was too large for it to read.
    """

    def __init__(self, host: str, port: int, max_age: timedelta, *, timeout: float = 300) -> None:
        self._address, self._max_age, self._timeout = (host, port), max_age, timeout

    def _ask(self, command: bytes, body: IO[bytes] | None = None, timeout: float | None = None) -> str:
        limit = timeout or self._timeout
        deadline = time.monotonic() + limit
        try:
            with socket.create_connection(self._address, timeout=min(10, limit)) as connection:
                connection.sendall(b"z" + command + b"\0")
                try:
                    while body is not None and (piece := body.read(CHUNK)):
                        connection.settimeout(max(0.1, deadline - time.monotonic()))
                        connection.sendall(struct.pack("!L", len(piece)) + piece)
                    if body is not None:
                        connection.sendall(struct.pack("!L", 0))
                except (BrokenPipeError, ConnectionResetError):
                    pass  # it stopped listening, and usually still says why
                reply = b""
                while not reply.endswith(b"\0") and len(reply) < 10_000:
                    connection.settimeout(max(0.1, deadline - time.monotonic()))
                    piece = connection.recv(4096)
                    if not piece:
                        break
                    reply += piece
        except OSError as exc:
            raise ScannerError(f"ClamAV did not answer ({type(exc).__name__}).") from None
        return reply.rstrip(b"\0").decode("utf-8", "replace").strip()

    def signatures(self) -> tuple[str, datetime]:
        """ "ClamAV 1.4.1/27500/Mon Dec 28 08:26:43 2026" """
        parts = self._ask(b"VERSION", timeout=5).split("/")
        try:
            made = datetime.strptime(parts[2].strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        except (IndexError, ValueError):
            raise ScannerError("ClamAV has no signatures.") from None
        return f"{parts[0].removeprefix('ClamAV').strip()}/{parts[1]}", made

    def scan(self, file: IO[bytes]) -> Check:
        try:
            version, made = self.signatures()
            if datetime.now(UTC) - made > self._max_age:
                raise ScannerError(f"The signatures of ClamAV are from {made:%Y-%m-%d}, which is too old.")
            file.seek(0)
            reply = self._ask(b"INSTREAM", file)
        except ScannerError as exc:
            return unfinished("malware", "error", str(exc), tool="ClamAV")
        if reply == "stream: OK":
            return finished("malware", "ClamAV", version, [])
        if not (reply.startswith("stream: ") and reply.endswith(" FOUND")):
            reason = "The file is larger than ClamAV accepts." if "size limit" in reply else "ClamAV reported an error."
            return unfinished("malware", "error", reason, tool="ClamAV")
        name = reply.removeprefix("stream: ").removesuffix(" FOUND")
        if name.startswith("Heuristics.Limits.Exceeded"):
            return unfinished("malware", "error", "The file is larger than ClamAV can read as a whole.", tool="ClamAV")
        message = "Malware was found"
        found = Finding(
            rule="malware", severity="critical", message=message, subject="", evidence=name[:200], blocking=True
        )
        return finished("malware", "ClamAV", version, [found])


# --- vulnerabilities --------------------------------------------------------------------------------------------------


class VulnerabilityScanner(Protocol):
    def scan(self, found: Dependencies) -> Check: ...


_BATCH = 500
_MAX_DETAILS = 300
_MAX_BYTES = 20_000_000
_WORDS: dict[str, Severity] = {
    "CRITICAL": "critical", "HIGH": "high", "MODERATE": "medium", "MEDIUM": "medium", "LOW": "low",
}  # fmt: skip


class Osv:
    """Asks a server with the API of osv.dev. It receives names and versions of packages, and nothing else."""

    def __init__(
        self, http: httpx2.Client, url: str, block_from: Literal["critical", "high"], *, seconds: float = 120
    ) -> None:
        self._http, self._url, self._seconds = http, url.rstrip("/"), seconds
        self._blocking = SEVERITIES[: SEVERITIES.index(block_from) + 1]

    def scan(self, found: Dependencies) -> Check:
        pinned = [p for p in found.packages if p.version]
        gaps = []
        if found.unread_files:
            gaps.append(f"{len(found.unread_files)} files with dependencies could not be read")
        if found.gaps:
            gaps.append(f"{len(found.gaps)} entries could not be read or come from outside the registries")
        if found.unpinned:
            gaps.append(f"{len(found.unpinned)} packages have no fixed version")
        reason = f"Not covered: {'; '.join(gaps)}." if gaps else ""
        today = f"{datetime.now(UTC):%Y-%m-%d}"
        if not pinned:
            return finished("vulnerabilities", "OSV", today, [], reason)
        deadline = time.monotonic() + self._seconds
        try:
            hits = self._query(pinned, deadline)
            details = self._details(sorted({i for ids in hits.values() for i in ids}), deadline)
        except ScannerError as exc:
            return unfinished("vulnerabilities", "error", str(exc), tool="OSV")
        findings = [f for p in pinned for f in self._findings(p, hits.get(p.key, []), details)]
        return finished("vulnerabilities", "OSV", today, findings, reason)

    def _call(self, method: str, path: str, deadline: float, body: Any = None) -> dict[str, Any]:
        if time.monotonic() > deadline:
            raise ScannerError("The vulnerability database took too long.")
        data = bytearray()
        try:
            with self._http.stream(method, self._url + path, json=body, follow_redirects=False, timeout=20) as reply:
                for piece in reply.iter_bytes():
                    data += piece
                    if time.monotonic() > deadline:  # each single piece can still be in time
                        raise ScannerError("The vulnerability database took too long.")
                    if len(data) > _MAX_BYTES:
                        raise ScannerError("The answer of the vulnerability database is too large.")
                status = reply.status_code
        except httpx2.HTTPError as exc:
            raise ScannerError(f"The vulnerability database did not answer ({type(exc).__name__}).") from None
        if status != 200:
            raise ScannerError(f"The vulnerability database answered {status}.")
        try:
            answer = httpx2.Response(200, content=bytes(data)).json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise ScannerError("The answer of the vulnerability database is not readable.")
        return answer

    def _query(self, packages: Sequence[Package], deadline: float) -> dict[str, list[str]]:
        hits: dict[str, list[str]] = {}
        waiting: list[tuple[Package, str]] = [(package, "") for package in packages]
        while waiting:
            batch, waiting = waiting[:_BATCH], waiting[_BATCH:]
            results = self._call("POST", "/v1/querybatch", deadline, {"queries": [_ask(*q) for q in batch]}).get(
                "results"
            )
            if not isinstance(results, list) or len(results) != len(batch):
                raise ScannerError("The answer of the vulnerability database is incomplete.")
            for (package, _), result in zip(batch, results, strict=True):
                result = result or {}
                hits.setdefault(package.key, []).extend(str(v["id"]) for v in result.get("vulns") or [])
                if token := result.get("next_page_token"):
                    waiting.append((package, str(token)))
        return hits

    def _details(self, ids: list[str], deadline: float) -> dict[str, dict[str, Any]]:
        """Past the limit an entry has no details, and `_severity` then takes it for serious."""
        return {
            i: self._call("GET", f"/v1/vulns/{i}", deadline) for i in ids[:_MAX_DETAILS] if i.replace("-", "").isalnum()
        }

    def _findings(self, package: Package, ids: list[str], details: dict[str, dict[str, Any]]) -> Iterator[Finding]:
        """The same flaw often has several IDs. It is one finding, with the highest severity that any of them names."""
        groups: list[set[str]] = []
        for i in dict.fromkeys(ids):
            entry = details.get(i, {})
            if entry.get("withdrawn"):
                continue
            names = {i, *map(str, entry.get("aliases") or [])}
            joined = [g for g in groups if g & names]
            groups = [g for g in groups if not g & names] + [names.union(*joined)]
        for group in groups:
            known = sorted(set(ids) & group)
            stated = [s for i in known if (s := _severity(i, details.get(i, {})))]
            severity = min(stated, key=SEVERITIES.index) if stated else "high"
            malicious = any(i.startswith("MAL-") for i in known)
            message = "A package that is known to be malicious" if malicious else "A known vulnerability"
            if not stated:
                message += " whose severity is not stated, so it counts as high"
            yield Finding(
                rule=known[0],
                severity=severity,
                message=message,
                subject=f"{package.ecosystem}:{package.name}@{package.version}",
                evidence=f"{', '.join(known)[:150]} in {package.sources[0][:150]}",
                blocking=severity in self._blocking,
            )


def _ask(package: Package, page: str) -> dict[str, Any]:
    version = package.version.removeprefix("v") if package.ecosystem == "Go" else package.version
    query = {"package": {"name": package.name, "ecosystem": package.ecosystem}, "version": version}
    return query | ({"page_token": page} if page else {})


def _severity(identifier: str, entry: dict[str, Any]) -> Severity | None:
    if identifier.startswith("MAL-"):
        return "critical"
    specific = entry.get("database_specific")
    word = specific.get("severity") if isinstance(specific, dict) else None
    return _WORDS.get(word.upper()) if isinstance(word, str) else None
