import io
import json
import os
import socket
import struct
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from artifact_processing.checks import NAMES, Check, Finding, Status, counts, finished, tools, unfinished, verdict
from artifact_processing.dependencies import Dependencies, Package
from artifact_processing.scanners import ClamAV, Osv
from artifact_processing.settings import ArtifactSettings
from pydantic import ValidationError

# --- all checks together ----------------------------------------------------------------------------------------------


def checks(**changes: Status) -> list[Check]:
    made = []
    for name in NAMES:
        status = changes.get(name, "pass")
        if status in ("error", "skipped"):
            made.append(unfinished(name, status, "why"))  # type: ignore[arg-type]
            continue
        blocking = [Finding(rule="r", severity="high", message="m", subject="s", blocking=status == "fail")]
        made.append(finished(name, name, "1", [] if status == "pass" else blocking))
    return made


def test_only_checks_that_ran_count_as_passed() -> None:
    assert verdict(checks()) == "passed"
    assert verdict(checks(patterns="warning")) == "passed"
    assert verdict([]) == "error"
    for name in NAMES:
        assert verdict(checks(**{name: "fail"})) == "failed"
        assert verdict(checks(**{name: "error"})) == "error"
        assert verdict(checks(**{name: "skipped"})) == "error"
        assert verdict([c for c in checks() if c.name != name]) == "error"
    assert verdict(checks(malware="skipped"), {"malware"}) == "passed"
    assert verdict(checks(malware="skipped", secrets="fail"), {"malware"}) == "failed"
    unreadable = [c for c in checks() if c.name != "archive"] + [unfinished("archive", "skipped", "", unsupported=True)]
    assert verdict(unreadable) == "unsupported"


def test_warnings_stay_visible_in_what_person_1_gets() -> None:
    found = checks(patterns="warning", malware="skipped")
    assert counts(found) == {"high": 1}
    assert "malware" not in tools(found)
    assert finished("secrets", "t", "1", [], "Only a part was read.").status == "warning"


# --- ClamAV -----------------------------------------------------------------------------------------------------------


@contextmanager
def clamd(reply: bytes, *, made: datetime | None = None, stop_early: bool = False) -> Iterator[tuple[int, list[bytes]]]:
    """Speaks the protocol of clamd: a command that ends with NUL, then pieces with their length before them."""
    server = socket.create_server(("127.0.0.1", 0))
    received: list[bytes] = []

    def answer(connection: socket.socket) -> None:
        with connection, connection.makefile("rb") as source:
            command = b""
            while not command.endswith(b"\0"):
                command += source.read(1)
            if command == b"zVERSION\0":
                connection.sendall(f"ClamAV 1.4.1/27500/{made or datetime.now(UTC):%a %b %d %H:%M:%S %Y}\0".encode())
                return
            while not stop_early and (length := struct.unpack("!L", source.read(4))[0]):
                received.append(source.read(length))
            connection.sendall(reply)

    def serve() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            answer(connection)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], received
    finally:
        server.close()
        thread.join(2)


def scan_malware(port: int, data: bytes = b"data" * 1000, timeout: float = 10) -> Check:
    return ClamAV("127.0.0.1", port, timedelta(days=3), timeout=timeout).scan(io.BytesIO(data))


def test_clamav_answers() -> None:
    with clamd(b"stream: OK\0") as (port, received):
        check = scan_malware(port)
        assert (check.status, check.tool_version) == ("pass", "1.4.1/27500")
        assert b"".join(received) == b"data" * 1000
    with clamd(b"stream: Win.Test.EICAR_HDB-1 FOUND\0") as (port, _):
        check = scan_malware(port)
        assert (check.status, check.findings[0].evidence) == ("fail", "Win.Test.EICAR_HDB-1")


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (b"INSTREAM size limit exceeded. ERROR\0", "larger"),
        (b"stream: Heuristics.Limits.Exceeded.MaxFileSize FOUND\0", "larger"),
        (b"stream: something ERROR\0", "error"),
        (b"", "error"),
    ],
)
def test_an_unclear_answer_of_clamav_is_no_pass(reply: bytes, reason: str) -> None:
    with clamd(reply) as (port, _):
        check = scan_malware(port)
    assert check.status == "error"
    assert reason in check.reason


def test_clamav_that_is_old_or_gone_is_no_pass() -> None:
    with clamd(b"stream: OK\0", made=datetime.now(UTC) - timedelta(days=9)) as (port, _):
        assert "too old" in scan_malware(port).reason
    with socket.create_server(("127.0.0.1", 0)) as silent:
        check = scan_malware(silent.getsockname()[1], timeout=0.3)
        assert (check.status, "did not answer" in check.reason) == ("error", True)
        port = silent.getsockname()[1]
    assert scan_malware(port).status == "error"


# --- OSV --------------------------------------------------------------------------------------------------------------

LIBRARY = Package(ecosystem="PyPI", name="library", version="1.0", sources=["uv.lock"])
OTHER = Package(ecosystem="Go", name="github.com/a/b", version="v1.2.3", sources=["go.mod"])
Reply = Callable[[httpx2.Request], httpx2.Response]


def osv(hits: list[list[str]], entries: dict[str, Any], sent: list[Any] | None = None) -> Reply:
    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/querybatch":
            body = json.loads(request.content)
            if sent is not None:
                sent.append(body)
            return httpx2.Response(200, json={"results": [{"vulns": [{"id": i} for i in ids]} for ids in hits]})
        return httpx2.Response(200, json=entries[request.url.path.rpartition("/")[2]])

    return answer


def scan_packages(reply: Reply, *packages: Package, block_from: Any = "high", **found: Any) -> Check:
    http = httpx2.Client(transport=httpx2.MockTransport(reply))
    return Osv(http, "https://osv.invalid/", block_from).scan(Dependencies(packages=list(packages), **found))


def rated(word: str, **more: Any) -> dict[str, Any]:
    return {"database_specific": {"severity": word}, **more}


def test_serious_vulnerabilities_block_and_others_warn() -> None:
    for word, status in (("CRITICAL", "fail"), ("HIGH", "fail"), ("MODERATE", "warning"), ("LOW", "warning")):
        check = scan_packages(osv([["GHSA-1"]], {"GHSA-1": rated(word)}), LIBRARY)
        assert (check.status, check.findings[0].subject) == (status, "PyPI:library@1.0")
    check = scan_packages(osv([["GHSA-1"]], {"GHSA-1": rated("HIGH")}), LIBRARY, block_from="critical")
    assert check.status == "warning"
    assert scan_packages(osv([[]], {}), LIBRARY).status == "pass"


def test_one_flaw_with_two_names_counts_once_and_an_unknown_severity_is_serious() -> None:
    entries = {
        "PYSEC-1": {"aliases": ["CVE-1"]},
        "GHSA-1": rated("LOW", aliases=["CVE-1"]),
        "GHSA-2": rated("LOW", withdrawn="x"),
    }
    check = scan_packages(osv([["PYSEC-1", "GHSA-1", "GHSA-2"]], entries), LIBRARY)
    assert [(f.rule, f.severity) for f in check.findings] == [("GHSA-1", "low")]
    unknown = scan_packages(osv([["PYSEC-1"]], entries), LIBRARY)
    assert (unknown.status, unknown.findings[0].severity) == ("fail", "high")
    assert scan_packages(osv([["MAL-1"]], {"MAL-1": {}}), LIBRARY).findings[0].severity == "critical"


def test_only_names_and_versions_are_sent() -> None:
    sent: list[Any] = []
    scan_packages(osv([[], []], {}, sent), LIBRARY, OTHER)
    assert sent == [
        {
            "queries": [
                {"package": {"name": "library", "ecosystem": "PyPI"}, "version": "1.0"},
                {"package": {"name": "github.com/a/b", "ecosystem": "Go"}, "version": "1.2.3"},
            ]
        }
    ]


def test_what_was_not_covered_is_a_warning() -> None:
    loose = Package(ecosystem="npm", name="loose", sources=["package.json"])
    check = scan_packages(osv([[]], {}), LIBRARY, loose, unread_files=["yarn.lock"])
    assert check.status == "warning"
    assert "1 files" in check.reason
    assert "1 packages" in check.reason


def _fails(_: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("secret address")


@pytest.mark.parametrize(
    "reply",
    [
        _fails,
        lambda _: httpx2.Response(500),
        lambda _: httpx2.Response(302, headers={"Location": "https://elsewhere.invalid"}),
        lambda _: httpx2.Response(200, content=b"no json"),
        lambda _: httpx2.Response(200, json={"results": []}),
    ],
)
def test_an_outage_of_the_database_is_no_pass(reply: Reply) -> None:
    check = scan_packages(reply, LIBRARY)
    assert check.status == "error"
    assert "secret" not in check.reason


# --- sandbox and settings ---------------------------------------------------------------------------------------------


def test_systems_for_the_public_page_are_complete() -> None:
    good = {"os": "linux", "architecture": "x86_64", "runtimes": {"python": "3.13"}}
    ArtifactSettings.model_validate({"database_url": "x", "compatibility_systems": [good]})
    for wrong in ({}, good | {"runtimes": {}}, good | {"os": None}, good | {"packages": {"npm:react": "19"}}):
        with pytest.raises(ValidationError, match="compatibility_systems"):
            ArtifactSettings.model_validate({"database_url": "x", "compatibility_systems": [wrong]})


SAFE = {
    "app_env": "production",
    "database_url": "x",
    "artifacts_service_key": "a" * 32,
    "ai_service_key": "b" * 32,
    "artifacts_storage_dir": "C:/files" if os.name == "nt" else "/files",
    "clamav_host": "clamav",
    "osv_api_url": "https://api.osv.dev",
    "public_base_url": "https://startup.example",
}


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"ai_service_key": "a" * 32}, "must differ"),
        ({"clamav_host": None}, "clamav_host"),
        ({"optional_checks": ["malware"]}, "malware"),
        ({"osv_api_url": None}, "osv_api_url"),
        ({"osv_api_url": "http://api.osv.dev"}, "https"),
        ({}, "development adapter"),  # there is no other one yet
        ({"cors_origins": ["http://startup.example"]}, "https"),
        ({"cors_origins": ["*"]}, "exact origins"),
        ({"artifacts_service_key": "local-only-artifacts-service-key"}, "artifacts_service_key"),
    ],
)
def test_production_refuses_unsafe_settings(change: dict[str, Any], named: str) -> None:
    unchecked = SAFE | {"osv_api_url": None, "optional_checks": ["vulnerabilities"]}
    with pytest.raises(ValidationError, match="development adapter"):  # the last thing that is checked
        ArtifactSettings.model_validate(unchecked)
    with pytest.raises(ValidationError, match=named):
        ArtifactSettings.model_validate(SAFE | change)
