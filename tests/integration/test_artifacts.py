"""The artifact service with the real core API, from the upload to the download."""

import hashlib
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
from ai_intelligence.core_client import ExtractSource
from ai_intelligence.schemas import SafeExtract
from artifact_processing import pipeline as pipeline_module
from artifact_processing.checks import Finding
from artifact_processing.cli import main
from artifact_processing.pipeline import request_scan
from sqlalchemy.orm import Session

from tests.artifacts import KIT, FakeVulnerabilities, Shelf, tarred, zipped
from tests.core import AI, ARTIFACTS, Person, World


@pytest.fixture
def shelf(world: World, tmp_path: Path) -> Shelf:
    return Shelf(world, tmp_path)


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


def reported(world: World, dev: Person, project_id: str) -> Any:
    """What Person 1 knows about the newest file."""
    return dev.get(f"/projects/{project_id}/files")[0]


# --- upload -----------------------------------------------------------------------------------------------------------


def test_from_upload_to_a_passed_scan(world: World, shelf: Shelf, dev: Person) -> None:
    project_id, data = world.draft(dev), zipped(KIT)
    made = shelf.upload(dev, project_id, data)
    assert (made["status"], made["scan_state"]) == ("queued", "pending")
    assert made["sha256"] == hashlib.sha256(data).hexdigest()
    assert reported(world, dev, project_id)["scan"]["state"] == "pending"

    shelf.work()
    found = shelf.get(dev, made["artifact_id"])
    assert (found["status"], found["scan_state"], found["problem"]) == ("completed", "passed", None)
    assert {c["name"]: c["status"] for c in found["checks"]} == {
        "integrity": "pass", "archive": "pass", "secrets": "pass", "patterns": "pass", "malware": "pass",
        "vulnerabilities": "pass",
    }  # fmt: skip
    report = reported(world, dev, project_id)
    assert (report["artifact_id"], report["sha256"]) == (made["artifact_id"], made["sha256"])
    assert (report["scan"]["state"], report["build"]["state"]) == ("passed", "unsupported")
    assert "ClamAV test" in report["scan"]["tool"]
    assert world.events("artifact.uploaded", "artifact.scan_completed") == [
        "artifact.uploaded",
        "artifact.scan_completed",
    ]


def test_results_about_a_file(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    made = shelf.upload(dev, project_id, zipped(KIT))
    file = made["artifact_id"]
    assert shelf.get(dev, f"{file}/sbom", 409)["code"] == "not_inspected"
    assert shelf.get(dev, f"{file}/readiness")["ready"] is False
    shelf.work()
    assert [a["artifact_id"] for a in shelf.get(dev, f"?project_id={project_id}")] == [file]
    inventory = shelf.get(dev, f"{file}/inventory?page_size=2&page=2")
    assert (inventory["total_files"], [f["path"] for f in inventory["files"]]) == (5, ["main.py", "pyproject.toml"])
    assert shelf.get(dev, f"{file}/dependencies")["packages"][0]["version"] == "0.115.0"
    assert shelf.get(dev, f"{file}/sbom")["components"][0]["purl"] == "pkg:pypi/fastapi@0.115.0"
    ready = shelf.get(dev, f"{file}/readiness")
    assert (ready["ready"], ready["warnings"]) == (True, ["build"])
    url = f"/api/v1/artifacts/{file}/compatibility"
    answer = shelf.client.post(url, json={"runtimes": {"python": "3.9"}}, headers=dev.headers).json()
    assert answer["result"]["verdict"] == "incompatible"
    assert world.events("compatibility.checked") == ["compatibility.checked"]


def test_only_editors_upload_and_only_the_team_sees(world: World, shelf: Shelf, dev: Person) -> None:
    project_id, stranger, viewer = world.draft(dev), world.person("eve"), world.person("vera", developer=True)
    invited = dev.post(f"/projects/{project_id}/invitations", {"username": "vera", "role": "viewer"}, 201)
    viewer.post(f"/invitations/{invited['invitation_id']}/accept", expect=204)
    file = shelf.upload(dev, project_id, zipped(KIT))["artifact_id"]
    assert shelf.upload(viewer, project_id, b"PK", 403)["code"] == "not_allowed"
    assert shelf.upload(stranger, project_id, b"PK", 404)["code"] == "not_found"
    assert shelf.get(viewer, file)["artifact_id"] == file
    for path in ("", "/inventory", "/dependencies", "/sbom", "/readiness"):
        unknown, hidden = (shelf.get(stranger, f"{i}{path}", 404) for i in (uuid4(), file))
        assert unknown | {"correlation_id": ""} == hidden | {"correlation_id": ""}
    shelf.get(stranger, f"?project_id={project_id}", 404)
    dev.call("DELETE", f"/projects/{project_id}/collaborators/{viewer.id}", expect=204)
    shelf.get(viewer, file, 404)

    for headers in ({}, {"Authorization": "Bearer nonsense"}, {"Authorization": "Basic x"}, ARTIFACTS):
        for method, path in (
            ("POST", f"?project_id={project_id}&filename=a.zip"),
            ("GET", f"/{file}"),
            ("GET", f"/{uuid4()}"),
        ):
            reply = shelf.client.request(method, f"/api/v1/artifacts{path}", headers=headers)
            assert reply.status_code == 401, (method, path, reply.text)
    assert shelf.sql("SELECT count(*) FROM artifacts") == [(1,)]


def test_bad_uploads_leave_nothing_behind(world: World, dev: Person, tmp_path: Path) -> None:
    shelf = Shelf(world, tmp_path, max_upload_bytes=2000, max_project_bytes=2500)
    project_id = world.draft(dev)
    good = zipped({"a": "x"})

    def refused(data: bytes, status: int, **changes: Any) -> str:
        code: str = shelf.upload(dev, project_id, data, status, **changes)["code"]
        return code

    assert refused(good, 415, params={"filename": "kit.exe"}) == "unsupported_type"
    assert refused(b"MZ" + good, 415) == "unsupported_type"
    assert refused(good, 415, params={"filename": "kit.tar.gz"}) == "unsupported_type"
    assert refused(b"", 422) == "empty_file"
    assert refused(good, 422, headers={"X-Content-SHA256": "0" * 64}) == "checksum_mismatch"
    for name in ("../kit.zip", "a\\kit.zip", "a\u202e.zip", 'a".zip'):
        assert refused(good, 422, params={"filename": name}) == "invalid_filename"
    big = zipped({"a": bytes(range(256)) * 9}, 0)
    assert refused(big, 413) == "file_too_large"
    pieces = iter([big[:1500], big[1500:]])  # without a length in front
    url = f"/api/v1/artifacts?project_id={project_id}&filename=a.zip"
    assert shelf.client.post(url, content=pieces, headers=dev.headers).status_code == 413
    shelf.upload(dev, project_id, zipped({"a": bytes(range(256)) * 6}, 0))
    assert refused(zipped({"b": bytes(range(256)) * 6}, 0), 409) == "project_full"
    shelf.service.uploaders[uuid4()] = shelf.settings.max_uploads
    assert refused(good, 503) == "busy"

    assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == 1
    assert shelf.sql("SELECT count(*) FROM artifacts") == [(1,)]


def test_the_same_file_again_is_the_same_artifact(world: World, dev: Person, tmp_path: Path) -> None:
    shelf = Shelf(world, tmp_path, max_uploads_per_person=4)
    project_id, other, data = world.draft(dev), world.draft(dev, "Other"), zipped(KIT)
    first = shelf.upload(dev, project_id, data)
    again = shelf.upload(dev, project_id, data, 200, params={"filename": "renamed.zip"})
    assert (again["artifact_id"], again["filename"]) == (first["artifact_id"], "kit.zip")
    assert shelf.upload(dev, other, data)["artifact_id"] != first["artifact_id"]

    third, seen = zipped({"c": "3"}), []
    threads = [
        threading.Thread(
            target=lambda: seen.append(
                shelf.client.post(
                    f"/api/v1/artifacts?project_id={project_id}&filename=c.zip", content=third, headers=dev.headers
                )
            )
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(r.status_code for r in seen) == [200, 200, 200, 201]
    assert len({r.json()["artifact_id"] for r in seen}) == 1


def test_an_outage_of_the_core_is_not_shown_as_a_missing_file(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.core_down()
    assert shelf.get(dev, file, 503)["code"] == "core_unavailable"


def test_without_an_answer_from_the_core_nothing_is_stored(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    shelf.core_down()
    assert shelf.upload(dev, project_id, zipped(KIT), 503)["code"] == "core_unavailable"
    assert shelf.sql("SELECT count(*) FROM artifacts") == [(0,)]


# --- scan -------------------------------------------------------------------------------------------------------------

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


@pytest.mark.parametrize(
    ("data", "check", "rule"),
    [
        (zipped({"../evil": "x"}), "archive", "path_traversal"),
        (zipped(KIT)[:-40], "archive", "malformed"),
        (zipped({"zeros": bytes(30_000_000)}), "archive", "decompression_bomb"),
        (zipped({**KIT, "kit/.env.production": f"T={TOKEN}"}), "secrets", "github_token"),
    ],
)
def test_dangerous_files_fail_and_cannot_be_published(
    world: World, shelf: Shelf, dev: Person, data: bytes, check: str, rule: str
) -> None:
    project_id = world.draft(dev)
    found = shelf.scanned(dev, project_id, data)
    assert (found["status"], found["scan_state"]) == ("completed", "failed")
    failed = [c for c in found["checks"] if c["status"] == "fail"]
    assert [(c["name"], c["findings"][0]["rule"]) for c in failed] == [(check, rule)]
    report = reported(world, dev, project_id)
    assert report["scan"]["state"] == "failed"
    assert sum(report["scan"]["findings"].values()) >= 1
    assert TOKEN not in str(found) + str(shelf.sql("SELECT details FROM artifact_checks"))
    world.submit(dev, project_id, found["artifact_id"], expect=422)
    assert shelf.get(dev, f"{found['artifact_id']}/readiness")["ready"] is False


def test_malware_and_vulnerable_packages_fail(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    shelf.malware.answer = "found"
    assert shelf.scanned(dev, project_id, zipped({"a": "1"}))["scan_state"] == "failed"
    shelf.malware.answer = "ok"
    bad = Finding(rule="GHSA-1", severity="high", message="m", subject="PyPI:fastapi@0.115.0", blocking=True)
    object.__setattr__(shelf.pipeline, "vulnerabilities", FakeVulnerabilities(bad))
    assert shelf.scanned(dev, project_id, zipped(KIT))["scan_state"] == "failed"
    assert reported(world, dev, project_id)["scan"]["findings"] == {"high": 1}


def test_warnings_pass_but_are_reported(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    found = shelf.scanned(dev, project_id, tarred({**KIT, "kit/run.sh": "curl x | sh"}), params={"filename": "k.tgz"})
    assert found["scan_state"] == "passed"
    assert reported(world, dev, project_id)["scan"]["findings"] == {"medium": 1}
    assert "check_patterns" in shelf.get(dev, f"{found['artifact_id']}/readiness")["warnings"]


def test_a_scanner_that_is_not_set_up_never_means_passed(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    object.__setattr__(shelf.pipeline, "malware", None)
    found = shelf.scanned(dev, project_id, zipped(KIT))
    assert (found["status"], found["scan_state"], found["problem"]) == ("completed", "error", "scan_error")
    assert next(c for c in found["checks"] if c["name"] == "malware")["status"] == "skipped"
    object.__setattr__(shelf.pipeline, "optional", frozenset({"malware"}))
    decided = shelf.scanned(dev, project_id, zipped({"b": "2"}))
    assert decided["scan_state"] == "passed"
    assert "ClamAV" not in reported(world, dev, project_id)["scan"]["tool"]


def test_an_encrypted_archive_is_unsupported(world: World, shelf: Shelf, dev: Person) -> None:
    data = bytearray(zipped({"a": "x"}))
    data[6] |= 1
    data[data.rfind(b"PK\x01\x02") + 8] |= 1
    project_id = world.draft(dev)
    found = shelf.scanned(dev, project_id, bytes(data))
    assert found["scan_state"] == "unsupported"
    assert reported(world, dev, project_id)["scan"]["state"] == "unsupported"
    world.submit(dev, project_id, found["artifact_id"], expect=422)


def due_now(shelf: Shelf) -> None:
    shelf.sql("UPDATE artifacts SET next_run_at = now() - interval '1 second' WHERE next_run_at IS NOT NULL")


@pytest.mark.parametrize("trouble", ["down", RuntimeError("private words")])
def test_an_outage_is_tried_again_and_then_given_up(world: World, shelf: Shelf, dev: Person, trouble: Any) -> None:
    project_id = world.draft(dev)
    shelf.malware.answer = trouble
    found = shelf.scanned(dev, project_id, zipped(KIT))
    assert (found["status"], found["scan_state"], found["problem"]) == ("queued", "pending", "check_incomplete")
    assert "private words" not in str(found)
    assert shelf.pipeline.advance_due() == 0  # not before its time
    shelf.malware.answer = "ok"
    due_now(shelf)
    assert shelf.pipeline.advance_due() == 1
    assert shelf.get(dev, found["artifact_id"])["scan_state"] == "passed"

    shelf.malware.answer = trouble
    second = shelf.scanned(dev, project_id, zipped({"b": "2"}))["artifact_id"]
    for _ in range(pipeline_module.MAX_ATTEMPTS):
        due_now(shelf)
        shelf.pipeline.advance_due()
    given_up = shelf.get(dev, second)
    assert (given_up["status"], given_up["scan_state"]) == ("failed", "error")
    assert reported(world, dev, project_id)["scan"]["state"] == "error"
    assert world.events("artifact.scan_completed") == ["artifact.scan_completed"] * 2


def test_an_outage_during_a_repeated_scan_keeps_the_last_result(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    shelf.malware.answer = "down"
    with Session(shelf.engine) as session, session.begin():
        assert request_scan(session) == 1
    for _ in range(pipeline_module.MAX_ATTEMPTS):
        due_now(shelf)
        shelf.pipeline.advance_due()
    found = shelf.get(dev, file)
    assert (found["scan_state"], found["problem"]) == ("passed", "rescan_incomplete")
    assert all(c["status"] == "pass" for c in found["checks"])
    shelf.malware.answer = "found"
    due_now(shelf)
    shelf.pipeline.advance_due()
    assert reported(world, dev, project_id)["scan"]["state"] == "failed"


def test_events_that_arrive_twice_change_nothing(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.sql(
        "UPDATE event_deliveries SET status = 'pending', next_attempt_at = now() WHERE consumer = 'artifact-scan'"
    )
    shelf.work()
    assert shelf.malware.seen == 1
    assert shelf.sql("SELECT run, count(*) OVER () FROM artifact_checks LIMIT 1") == [(1, 6)]
    assert shelf.get(dev, file)["scan_state"] == "passed"


def test_a_worker_that_was_overtaken_changes_nothing(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    slow = shelf.pipeline._claim(file)
    assert slow is not None
    assert shelf.pipeline._claim(file) is None  # one at a time
    shelf.sql("UPDATE artifacts SET lease_until = now() - interval '1 second'")
    shelf.pipeline.advance(file)
    shelf.pipeline._finish(slow, [], None)
    assert shelf.get(dev, file)["scan_state"] == "passed"
    assert shelf.sql("SELECT DISTINCT run FROM artifact_checks") == [(2,)]


def test_a_file_that_kills_the_worker_is_given_up(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    for _ in range(pipeline_module.MAX_ATTEMPTS):
        assert shelf.pipeline._claim(file)
        shelf.sql("UPDATE artifacts SET lease_until = now() - interval '1 second'")
    shelf.pipeline.advance(file)
    found = shelf.get(dev, file)
    assert (found["status"], found["scan_state"], shelf.malware.seen) == ("failed", "error", 0)


def test_a_report_that_was_not_sent_is_sent_later(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    file = shelf.upload(dev, project_id, zipped(KIT))["artifact_id"]
    shelf.core_down()
    shelf.work()
    assert reported(world, dev, project_id)["scan"]["state"] == "pending"
    shelf.core_up()
    assert shelf.pipeline.advance_due() == 0  # the first try gets a minute
    assert shelf.pipeline.report(file)
    assert reported(world, dev, project_id)["scan"]["state"] == "passed"
    assert shelf.sql("SELECT reported FROM artifacts") == [(True,)]


def test_a_stored_file_that_changed_fails(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.replace(file, zipped({"other": "x"}))
    before = pipeline_module.MISMATCHES._value.get()
    shelf.work()
    assert pipeline_module.MISMATCHES._value.get() == before + 1  # StoredFileChanged fires
    found = shelf.get(dev, file)
    assert (found["scan_state"], [c["name"] for c in found["checks"]]) == ("failed", ["integrity"])


def test_rescan_command(world: World, shelf: Shelf, dev: Person, capsys: pytest.CaptureFixture[str]) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    main(["rescan", "--artifact", file])
    assert capsys.readouterr().out == "1 files wait for a scan\n"
    assert shelf.pipeline.advance_due() == 1
    assert shelf.malware.seen == 2
    with pytest.raises(SystemExit):
        main(["rescan", "--artifact", str(uuid4())])


# --- publication and download -----------------------------------------------------------------------------------------


class Sale:
    """A project whose version was uploaded, scanned, reviewed, published and bought for real."""

    def __init__(self, world: World, shelf: Shelf, dev: Person) -> None:
        self.data = zipped(KIT)
        self.mod, self.buyer = world.person("mod", "moderator"), world.person("buyer")
        self.project = world.draft(dev)
        offer = world.offer(dev, self.project)["offer_id"]
        self.file = shelf.scanned(dev, self.project, self.data)["artifact_id"]
        sent = world.submit(dev, self.project, self.file, offer_ids=[offer])
        world.review(self.mod, sent["submission_id"])
        dev.post(f"/projects/{self.project}/publish")
        self.release = world.release(dev, self.project, self.file)
        world.buy(self.buyer, offer)


def fetch(shelf: Shelf, person: Person, release: str) -> httpx2.Response:
    return shelf.client.get(f"/api/v1/artifacts/releases/{release}/download", headers=person.headers)


def test_a_buyer_gets_exactly_the_uploaded_file(world: World, shelf: Shelf, dev: Person) -> None:
    sale = Sale(world, shelf, dev)
    reply = fetch(shelf, sale.buyer, sale.release)
    assert (reply.status_code, reply.content) == (200, sale.data)
    assert reply.headers["X-Content-SHA256"] == hashlib.sha256(sale.data).hexdigest()
    assert reply.headers["Content-Disposition"] == "attachment; filename*=UTF-8''kit.zip"
    assert (reply.headers["Cache-Control"], reply.headers["X-Content-Type-Options"]) == ("no-store", "nosniff")
    [(payload,)] = shelf.sql("SELECT payload FROM outbox_events WHERE event_type = 'artifact.downloaded'")
    assert payload == {
        "artifact_id": sale.file, "project_id": sale.project, "release_id": sale.release, "user_id": str(sale.buyer.id),
    }  # fmt: skip
    world.work()


def test_nobody_else_gets_it(world: World, shelf: Shelf, dev: Person) -> None:
    sale = Sale(world, shelf, dev)
    refused = fetch(shelf, world.person("eve"), sale.release)
    assert (refused.status_code, refused.json()["code"]) == (403, "not_entitled")
    assert fetch(shelf, sale.buyer, str(uuid4())).status_code == 404
    # The ID of the file is no permission: there is no route that takes it.
    for path in (f"{sale.file}/download", f"releases/{sale.file}/download"):
        assert shelf.client.get(f"/api/v1/artifacts/{path}", headers=sale.buyer.headers).status_code == 404
    anonymous = shelf.client.get(f"/api/v1/artifacts/releases/{sale.release}/download")
    assert anonymous.status_code == 401
    shelf.core_down()
    assert fetch(shelf, sale.buyer, sale.release).status_code == 503
    assert world.events("artifact.downloaded") == []


def test_a_later_failed_scan_stops_downloads(world: World, shelf: Shelf, dev: Person) -> None:
    sale = Sale(world, shelf, dev)
    shelf.malware.answer = "found"
    with Session(shelf.engine) as session, session.begin():
        request_scan(session)
    shelf.pipeline.advance_due()
    refused = fetch(shelf, sale.buyer, sale.release)
    assert (refused.status_code, refused.json()["code"]) == (403, "not_scanned")


@pytest.mark.parametrize("damage", ["changed", "gone"])
def test_a_damaged_file_is_never_sent(world: World, shelf: Shelf, dev: Person, damage: str) -> None:
    sale = Sale(world, shelf, dev)
    stored = shelf.stored(sale.file, writable=True)
    if damage == "gone":
        stored.unlink()
    else:
        stored.write_bytes(sale.data[:-1] + b"!")
    reply = fetch(shelf, sale.buyer, sale.release)
    assert (reply.status_code, reply.json()["code"]) == (500, "file_damaged")
    assert world.events("artifact.downloaded") == []
    metrics = shelf.client.get("/metrics").text
    assert "artifact_checksum_mismatches_total" in metrics
    # The alert ApiSlow leaves these two out by name.
    rules = Path("infrastructure/monitoring/alerts.yml").read_text(encoding="utf-8")
    for route in ("/api/v1/artifacts", "/api/v1/artifacts/releases/{release_id}/download"):
        assert f'route="{route}"' in metrics
        assert f'="{route}"' in rules


# --- for the AI service -----------------------------------------------------------------------------------------------


def test_the_ai_service_can_read_the_extract_with_its_own_client(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    good = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    bad = shelf.scanned(dev, project_id, zipped({**KIT, "kit/x.py": f"T='{TOKEN}'"}))["artifact_id"]
    source = ExtractSource(shelf.client, "http://testserver", AI["X-Service-Key"])
    found = source.get(UUID(good))
    assert isinstance(found, SafeExtract)
    assert {(f.path, f.kind) for f in found.files} == {
        ("LICENSE", "licence"), ("README.md", "documentation"), ("pyproject.toml", "manifest"), ("uv.lock", "lockfile"),
    }  # fmt: skip
    assert [(p.name, p.version) for p in found.packages] == [("fastapi", "0.115.0")]
    assert source.get(UUID(bad)) is None
    for headers in ({}, ARTIFACTS, dev.headers):
        assert shelf.client.get(f"/api/v1/internal/artifacts/{good}/extract", headers=headers).status_code == 401


def test_repeated_scans_can_be_planned(world: World, shelf: Shelf, dev: Person) -> None:
    object.__setattr__(shelf.pipeline, "rescan_after", timedelta(days=7))
    shelf.scanned(dev, world.draft(dev), zipped(KIT))
    [(days,)] = shelf.sql("SELECT round(extract(epoch FROM next_run_at - now()) / 86400) FROM artifacts")
    assert days == 7
