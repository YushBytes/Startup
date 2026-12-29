"""Defects that the security review found in the service and the pipeline."""

import threading
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from artifact_processing import app as app_module
from artifact_processing.pipeline import request_scan
from platform_ops.worker import drain
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests.artifacts import KIT, Shelf, zipped
from tests.core import Person, World
from tests.integration.test_artifacts import Sale, due_now, fetch, reported


@pytest.fixture
def shelf(world: World, tmp_path: Path) -> Shelf:
    return Shelf(world, tmp_path)


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


def test_a_failed_scan_stops_downloads_also_before_person_1_knows(world: World, shelf: Shelf, dev: Person) -> None:
    sale = Sale(world, shelf, dev)
    shelf.malware.answer = "found"
    with Session(shelf.engine) as session, session.begin():
        request_scan(session)
    shelf.core_down()
    shelf.pipeline.advance_due()
    shelf.core_up()
    assert reported(world, dev, sale.project)["scan"]["state"] == "passed"  # the outage kept the news from them
    refused = fetch(shelf, sale.buyer, sale.release)
    assert (refused.status_code, refused.json()["code"]) == (403, "not_scanned")


def test_a_lost_answer_to_the_commit_does_not_delete_a_recorded_file(
    world: World, shelf: Shelf, dev: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = world.draft(dev)
    commit = Session.commit

    real = app_module.outbox.publish

    def publish_and_cut(session: Session, *args: Any) -> Any:
        made = real(session, *args)
        if args[0] == "artifact.uploaded":
            commit(session)
            raise OperationalError("COMMIT", {}, Exception("connection lost"))
        return made

    monkeypatch.setattr(app_module.outbox, "publish", publish_and_cut)
    url = f"/api/v1/artifacts?project_id={project_id}&filename=k.zip"
    assert shelf.client.post(url, content=zipped(KIT), headers=dev.headers).status_code == 500
    monkeypatch.undo()
    again = shelf.upload(dev, project_id, zipped(KIT), 200)
    shelf.pipeline.advance_due()
    assert shelf.get(dev, again["artifact_id"])["scan_state"] == "passed"


def test_uploading_again_heals_a_lost_file_and_an_abandoned_scan(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    made = shelf.upload(dev, project_id, zipped(KIT))["artifact_id"]
    shelf.stored(made, writable=True).unlink()
    shelf.work()
    for _ in range(5):
        due_now(shelf)
        shelf.pipeline.advance_due()
    assert shelf.get(dev, made)["status"] == "failed"
    assert shelf.upload(dev, project_id, zipped(KIT), 200)["artifact_id"] == made
    due_now(shelf)
    shelf.pipeline.advance_due()
    assert shelf.get(dev, made)["scan_state"] == "passed"


def test_reports_that_never_arrive_do_not_hold_up_others(
    world: World, shelf: Shelf, dev: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = world.draft(dev)
    stuck = {shelf.upload(dev, project_id, zipped({"n": str(i)}))["artifact_id"] for i in range(6)}
    shelf.sql("UPDATE artifacts SET reported = false, next_run_at = NULL, changed_at = now() - interval '1 hour'")
    waiting = shelf.upload(dev, project_id, zipped(KIT))["artifact_id"]
    due_now(shelf)
    report = type(shelf.pipeline.core).report

    def refuse_some(core: Any, project: Any, artifact: Any, body: Any) -> None:
        if str(artifact) in stuck:
            raise app_module.CoreUnavailableError
        report(core, project, artifact, body)

    monkeypatch.setattr(type(shelf.pipeline.core), "report", refuse_some)
    shelf.pipeline.advance_due()
    assert shelf.get(dev, waiting)["scan_state"] == "passed"


def test_no_transaction_is_open_during_a_scan(world: World, shelf: Shelf, dev: Person) -> None:
    """It would keep the database from cleaning up, for as long as a hostile file can make a scan last."""
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    scan, seen = shelf.malware.scan, []

    def look_around(content: Any) -> Any:
        open_ones = (
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND starts_with(state, 'idle in')"
        )
        seen.append(shelf.sql(open_ones)[0][0])
        return scan(content)

    shelf.malware.scan = look_around  # type: ignore[method-assign]
    shelf.work()
    assert shelf.get(dev, file)["scan_state"] == "passed"
    assert seen == [0]


def test_a_worker_that_was_replaced_does_not_overwrite_the_facts(world: World, shelf: Shelf, dev: Person) -> None:
    file = UUID(shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"])
    pipeline = shelf.pipeline
    slow = pipeline._claim(file)
    assert slow is not None
    old = pipeline._scan(slow)
    shelf.sql("UPDATE artifacts SET lease_until = now() - interval '1 minute'")
    pipeline.advance(file)
    shelf.storage.write_facts(slow.key, b"newer")
    pipeline._finish(slow, *old)
    assert shelf.storage.read_facts(slow.key) == b"newer"


def test_only_the_upload_accepts_a_large_body(world: World, shelf: Shelf, dev: Person) -> None:
    file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    body = b'{"runtimes": {"python": "' + b"3" * 200_000 + b'"}}'
    headers = {"Content-Type": "application/json"}
    reply = shelf.client.post(f"/api/v1/artifacts/{file}/compatibility", content=body, headers=headers)
    assert reply.status_code == 413  # and that without an account
    shelf.work()
    long = {"runtimes": {"python": "3" * 5000}}
    url = f"/api/v1/artifacts/{file}/compatibility"
    assert shelf.client.post(url, json=long, headers=dev.headers).status_code == 422


def test_one_person_cannot_take_every_upload_slot(world: World, shelf: Shelf, dev: Person) -> None:
    project_id = world.draft(dev)
    shelf.service.uploaders[dev.id] = shelf.settings.max_uploads_per_person
    assert shelf.upload(dev, project_id, zipped(KIT), 429)["code"] == "too_many_uploads"
    shelf.service.uploaders.clear()
    shelf.upload(dev, project_id, zipped(KIT))
    assert not shelf.service.uploaders


def test_a_full_disk_refuses_uploads_before_it_is_full(
    world: World, shelf: Shelf, dev: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(shelf.storage), "free_bytes", lambda _: 1000)
    assert shelf.upload(dev, world.draft(dev), zipped(KIT), 507)["code"] == "storage_full"


def test_permission_is_asked_again_after_a_long_upload(world: World, shelf: Shelf, dev: Person) -> None:
    project_id, editor = world.draft(dev), world.person("edith", developer=True)
    invited = dev.post(f"/projects/{project_id}/invitations", {"username": "edith", "role": "editor"}, 201)
    editor.post(f"/invitations/{invited['invitation_id']}/accept", expect=204)

    url = f"/api/v1/artifacts?project_id={project_id}&filename=k.zip"
    access, calls = shelf.service.core.access, []

    def ask(project: Any, bearer: str) -> Any:
        calls.append(project)
        if len(calls) == 2:
            dev.call("DELETE", f"/projects/{project_id}/collaborators/{editor.id}", expect=204)
        return access(project, bearer)

    shelf.service.core.access = ask  # type: ignore[method-assign]
    assert shelf.client.post(url, content=zipped(KIT), headers=editor.headers).status_code == 404
    assert shelf.sql("SELECT count(*) FROM artifacts") == [(0,)]


def test_browsers_of_our_own_website_may_call_and_others_not(world: World, tmp_path: Path) -> None:
    shelf = Shelf(world, tmp_path, cors_origins=["https://startup.example"])
    for origin, allowed in (("https://startup.example", True), ("https://evil.example", False)):
        asked = {
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        }
        reply = shelf.client.options("/api/v1/artifacts", headers=asked)
        assert (reply.headers.get("access-control-allow-origin") == origin) is allowed
        assert "access-control-allow-credentials" not in reply.headers


def test_the_worker_scans_new_files_at_once_and_stops_when_told(world: World, shelf: Shelf, dev: Person) -> None:
    pipeline = shelf.pipeline
    thread = threading.Thread(target=pipeline.run)
    thread.start()
    try:
        time.sleep(0.5)  # so that the first round is over, and only the event can wake it
        file = shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"]
        drain(shelf.engine, [shelf.consumer])
        end = time.monotonic() + 20
        while shelf.get(dev, file)["scan_state"] == "pending" and time.monotonic() < end:
            time.sleep(0.1)
        assert shelf.get(dev, file)["scan_state"] == "passed"
    finally:
        pipeline.stop()
        thread.join(20)
    assert not thread.is_alive()
