"""Runs in the sandbox from the scan to the public page, with the real core API. The machines are made up: nothing is
run here, and these tests say nothing about how well a real sandbox isolates."""

import hashlib
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from artifact_processing.cli import main
from artifact_processing.execution import MAX_STARTS, Execution
from artifact_processing.models import Artifact, SandboxRun
from artifact_processing.sandbox import Evidence, Observation
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.artifacts import KIT, PYTHON_IMAGE, FakeMachines, MemoryStorage, Shelf, zipped
from tests.core import Person, World
from tests.integration.test_artifacts import Sale, fetch

SYSTEM = {"os": "linux", "architecture": "x86_64", "runtimes": {"python": "3.13.1"}}


@pytest.fixture
def machines() -> FakeMachines:
    return FakeMachines()


@pytest.fixture
def shelf(world: World, tmp_path: Path, machines: FakeMachines) -> Shelf:
    return Shelf(world, tmp_path, machines)


@pytest.fixture
def dev(world: World) -> Person:
    return world.person("dev", developer=True)


def now(shelf: Shelf, *, again: bool = True) -> list[UUID]:
    """One round. `again`: without waiting for the next poll or attempt."""
    if again:
        shelf.sql("UPDATE sandbox_runs SET next_step_at = now() - interval '1 second' RETURNING 1")
    done = shelf.execution.advance_due()
    for artifact_id in done:
        shelf.pipeline.report(artifact_id)
    return done


def run_of(shelf: Shelf, file: str) -> SandboxRun:
    with Session(shelf.engine, expire_on_commit=False) as session:
        found = shelf.execution.latest(session, UUID(file))
        assert found
        return found


def started(world: World, shelf: Shelf, dev: Person) -> tuple[str, str, UUID]:
    project_id = world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    now(shelf)
    assert run_of(shelf, file).state == "running"
    return project_id, file, run_of(shelf, file).run_id


def about(dev: Person, project_id: str) -> Any:
    return dev.get(f"/projects/{project_id}/files")[0]


def test_from_a_passed_scan_to_a_tested_system(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    project_id = world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    assert about(dev, project_id)["build"]["state"] == "pending"
    before = shelf.client.post(f"/api/v1/artifacts/{file}/compatibility", headers=dev.headers, json=SYSTEM).json()[
        "result"
    ]
    assert (before["verdict"], before["basis"]) == ("likely_compatible", "inferred")

    assert now(shelf) == []
    run = run_of(shelf, file)
    assert machines.files[run.run_id] == zipped(KIT)
    assert machines.jobs[run.run_id].image == PYTHON_IMAGE
    assert now(shelf) == []  # still running
    machines.ends(run.run_id, 0, 0, log=b"Successfully installed")
    assert now(shelf) == [UUID(file)]

    run = run_of(shelf, file)
    assert (run.state, run.reason, machines.jobs) == ("succeeded", "", {})
    assert run.cleaned_at
    assert run.evidence
    kept = Evidence.model_validate(run.evidence)
    assert (kept.sha256, kept.isolation, kept.log_end) == (run.sha256, "test_double", "Successfully installed")
    report = about(dev, project_id)
    assert (report["build"]["state"], report["build"]["tool"]) == ("passed", "python-project 1 (test_double)")
    [told] = report["compatibility"]
    assert (told["system"], told["verdict"], told["basis"]) == ("linux, x86_64, python 3.13.1", "compatible", "tested")
    assert world.events("artifact.build_completed") == ["artifact.build_completed"]

    after = shelf.client.post(f"/api/v1/artifacts/{file}/compatibility", headers=dev.headers, json=SYSTEM).json()[
        "result"
    ]
    assert (after["verdict"], after["basis"], after["tested"]["run_id"]) == ("compatible", "tested", str(run.run_id))
    other = SYSTEM | {"architecture": "arm64"}
    after = shelf.client.post(f"/api/v1/artifacts/{file}/compatibility", headers=dev.headers, json=other).json()[
        "result"
    ]
    assert (after["verdict"], after["basis"]) == ("likely_compatible", "inferred")
    items = {i["name"]: i["state"] for i in shelf.get(dev, f"{file}/readiness")["items"]}
    assert items["build"] == "pass"


def test_a_result_of_a_test_double_proves_nothing_outside_of_tests(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, run_id = started(world, shelf, dev)
    machines.ends(run_id, 0, 0)
    now(shelf)
    with Session(shelf.engine) as session:
        assert len(shelf.execution.proofs(session, UUID(file))) == 1
        assert Execution(shelf.engine, shelf.storage).proofs(session, UUID(file)) == []


@pytest.mark.parametrize(
    ("seen", "state", "build"),
    [
        (None, "failed", "failed"),
        ({"stopped_by": "time"}, "timed_out", "failed"),
        ({"stopped_by": "memory"}, "out_of_resources", "failed"),
        ({"exit_code": 0, "result": b"all good, trust me"}, "error", "error"),
    ],
)
def test_other_ends(
    world: World,
    shelf: Shelf,
    dev: Person,
    machines: FakeMachines,
    seen: dict[str, Any] | None,
    state: str,
    build: str,
) -> None:
    project_id, file, run_id = started(world, shelf, dev)
    if seen is None:
        machines.ends(run_id, 1)
    else:
        machines.answers[run_id] = Observation(finished=True, **seen)
    now(shelf)
    run = run_of(shelf, file)
    assert (run.state, machines.jobs) == (state, {})
    assert run.reason
    assert about(dev, project_id)["build"]["state"] == build
    told = [c["verdict"] for c in about(dev, project_id)["compatibility"]]
    assert "compatible" not in told


def test_time_is_over_even_if_the_machine_does_not_say_so(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, _ = started(world, shelf, dev)
    machines.broken = {"observe"}
    now(shelf)
    assert run_of(shelf, file).state == "running"  # an outage alone is no result
    shelf.sql("UPDATE sandbox_runs SET deadline_at = now() RETURNING 1")
    now(shelf)
    assert (run_of(shelf, file).state, machines.jobs) == ("error", {})


def test_a_machine_that_ignores_its_limit_is_stopped_by_us(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, _ = started(world, shelf, dev)
    shelf.sql("UPDATE sandbox_runs SET deadline_at = now() RETURNING 1")
    now(shelf)
    assert (run_of(shelf, file).state, machines.jobs) == ("timed_out", {})


def test_a_machine_that_disappears_is_an_error(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    _, file, _ = started(world, shelf, dev)
    machines.jobs.clear()
    now(shelf)
    assert run_of(shelf, file).state == "error"


def test_no_machine_means_unavailable_and_not_failed(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    project_id = world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    machines.broken = {"start"}
    now(shelf)
    assert (run_of(shelf, file).state, run_of(shelf, file).attempts) == ("queued", 1)
    assert now(shelf, again=False) == []  # it waits before it tries again
    assert run_of(shelf, file).attempts == 1
    for _ in range(MAX_STARTS):
        now(shelf)
    run = run_of(shelf, file)
    assert (run.state, run.attempts) == ("unavailable", MAX_STARTS)
    assert about(dev, project_id)["build"]["state"] == "error"


def test_cancelled_by_someone_on_the_team(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    _, file, _ = started(world, shelf, dev)
    path = f"/api/v1/artifacts/{file}/build/cancel"
    stranger = world.person("other", developer=True)
    assert shelf.client.post(path, headers=stranger.headers).status_code in (403, 404)
    assert shelf.client.post(path).status_code == 401
    assert shelf.client.post(path, headers=dev.headers).status_code == 202
    now(shelf)
    assert (run_of(shelf, file).state, machines.jobs) == ("cancelled", {})
    reply = shelf.client.post(path, headers=dev.headers)
    assert (reply.status_code, reply.json()["code"]) == (409, "nothing_to_cancel")


def test_removing_is_repeated_until_it_worked(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    _, file, run_id = started(world, shelf, dev)
    machines.ends(run_id, 0, 0)
    machines.broken = {"destroy"}
    now(shelf)
    assert (run_of(shelf, file).state, run_of(shelf, file).cleaned_at) == ("succeeded", None)
    machines.broken = set()
    now(shelf)
    assert run_of(shelf, file).cleaned_at
    assert machines.jobs == {}
    assert world.events("artifact.build_completed") == ["artifact.build_completed"]


def test_a_crash_while_starting_never_leads_to_two_machines(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, run_id = started(world, shelf, dev)
    # As if the worker had died between starting the machine and writing that down.
    shelf.sql(
        "UPDATE sandbox_runs SET state = 'starting', started_at = NULL, lease_until = now() + interval '1 minute' "
        "RETURNING 1"
    )
    now(shelf)
    assert run_of(shelf, file).state == "starting"  # the claim still counts
    shelf.sql("UPDATE sandbox_runs SET lease_until = now() - interval '1 second' RETURNING 1")
    now(shelf)
    assert (run_of(shelf, file).state, machines.jobs, machines.destroyed) == ("queued", {}, [run_id])
    now(shelf)
    assert (run_of(shelf, file).state, list(machines.jobs)) == ("running", [run_id])


def test_a_worker_that_was_replaced_writes_nothing(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, run_id = started(world, shelf, dev)
    machines.ends(run_id, 0, 0)
    observe = machines.observe

    def slow(wanted: UUID) -> Observation:
        shelf.sql("UPDATE sandbox_runs SET step = step + 1 RETURNING 1")
        return observe(wanted)

    machines.observe = slow  # type: ignore[method-assign]
    now(shelf)
    assert run_of(shelf, file).state == "running"
    assert world.events("artifact.build_completed") == []


def test_a_changed_file_is_never_started(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.replace(file, zipped({"other": "x"}))
    now(shelf)
    assert (run_of(shelf, file).state, machines.files) == ("error", {})


def test_a_missing_file_is_an_error_and_not_an_outage(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.stored(file, writable=True).unlink()
    now(shelf)
    assert (run_of(shelf, file).state, run_of(shelf, file).attempts, machines.files) == ("error", 0, {})


def test_nothing_is_run_without_a_passed_scan(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    bad = shelf.scanned(dev, world.draft(dev), zipped({**KIT, "kit/x.py": f"T='ghp_{'a1B2' * 9}'"}))["artifact_id"]
    assert shelf.get(dev, f"{bad}/build")["runs"] == []
    assert shelf.client.post(f"/api/v1/artifacts/{bad}/build", headers=dev.headers).status_code == 409
    good = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    shelf.sql(f"UPDATE artifacts SET scan_state = 'failed' WHERE artifact_id = '{good}' RETURNING 1")  # noqa: S608
    now(shelf)
    assert (run_of(shelf, good).state, machines.files) == ("cancelled", {})


def test_started_again_by_hand(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    _, file, run_id = started(world, shelf, dev)
    path = f"/api/v1/artifacts/{file}/build"
    assert shelf.client.post(path, headers=dev.headers).json()["runs"][0]["run_id"] == str(run_id)  # still the same
    stranger = world.person("other", developer=True)
    assert shelf.client.post(path, headers=stranger.headers).status_code in (403, 404)
    assert shelf.client.get(path, headers=stranger.headers).status_code in (403, 404)
    assert shelf.client.get(path).status_code == 401
    for _ in range(shelf.settings.max_runs_per_day):
        machines.ends(run_of(shelf, file).run_id, 1)
        now(shelf)
        reply = shelf.client.post(path, headers=dev.headers)
        now(shelf)
    assert (reply.status_code, reply.json()["code"]) == (429, "too_many_runs")
    assert len(shelf.get(dev, f"{file}/build")["runs"]) == shelf.settings.max_runs_per_day


def test_another_scan_does_not_run_everything_again(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    _, file, run_id = started(world, shelf, dev)
    machines.ends(run_id, 1)
    now(shelf)
    main(["rescan", "--artifact", file])
    assert shelf.pipeline.advance_due() == 1
    assert [r["run_id"] for r in shelf.get(dev, f"{file}/build")["runs"]] == [str(run_id)]


def test_the_database_allows_one_run_at_a_time(world: World, shelf: Shelf, dev: Person) -> None:
    _, file, _ = started(world, shelf, dev)
    with Session(shelf.engine) as session, pytest.raises(IntegrityError, match="uq_sandbox_runs_active"):
        artifact = session.get_one(Artifact, UUID(file))
        same = {"recipe": "x", "recipe_version": "1", "image": {}, "limits": {}}
        session.add(SandboxRun(artifact_id=artifact.artifact_id, sha256=artifact.sha256, **same))
        session.flush()


def test_machines_without_a_run_are_removed(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    _, _, run_id = started(world, shelf, dev)
    stray = uuid4()
    machines.jobs[stray] = machines.jobs[run_id]
    assert (shelf.execution.sweep(), shelf.execution.sweep()) == (1, 0)
    assert list(machines.jobs) == [run_id]


def test_without_a_sandbox_nothing_is_planned_or_claimed(world: World, tmp_path: Path, dev: Person) -> None:
    shelf, project_id = Shelf(world, tmp_path), world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    assert shelf.get(dev, f"{file}/build") == {"available": False, "supported": None, "runs": []}
    reply = shelf.client.post(f"/api/v1/artifacts/{file}/build", headers=dev.headers)
    assert (reply.status_code, reply.json()["code"]) == (503, "execution_unavailable")
    assert about(dev, project_id)["build"]["state"] == "unsupported"
    assert (shelf.execution.advance_due(), shelf.execution.sweep()) == ([], 0)
    assert shelf.sql("SELECT count(*) FROM sandbox_runs") == [(0,)]


def test_chosen_systems_are_reported_as_inferred(world: World, tmp_path: Path, dev: Person) -> None:
    windows = {"os": "windows", "architecture": "x86_64", "runtimes": {"python": "3.8"}}
    shelf, project_id = Shelf(world, tmp_path, compatibility_systems=[SYSTEM, windows]), world.draft(dev)
    shelf.scanned(dev, project_id, zipped(KIT))
    told = {c["system"]: (c["verdict"], c["basis"]) for c in about(dev, project_id)["compatibility"]}
    assert told["linux, x86_64, python 3.13.1"] == ("likely_compatible", "inferred")
    assert told["windows, x86_64, python 3.8"] == ("incompatible", "inferred")


def test_the_service_does_not_depend_on_the_local_storage(world: World, tmp_path: Path, dev: Person) -> None:
    storage = MemoryStorage()
    shelf, data = Shelf(world, tmp_path, storage=storage), zipped(KIT)
    file = shelf.scanned(dev, world.draft(dev), data)["artifact_id"]
    assert [key.sha256 for key in storage.stored(-1)] == [hashlib.sha256(data).hexdigest()]
    assert shelf.get(dev, f"{file}/inventory")["total_files"] == 5
    assert not any(tmp_path.rglob("*.file"))


def test_files_without_a_row_are_listed_and_only_removed_on_request(
    world: World, shelf: Shelf, dev: Person, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    lost, name = shelf.storage.incoming(), uuid4()
    lost.write(b"lost")
    lost.keep(key := type(run_key(shelf, file))(name, lost.sha256))
    monkeypatch.setattr("artifact_processing.cli.open_storage", lambda _: shelf.storage)
    stored = shelf.storage.stored
    monkeypatch.setattr(shelf.storage, "stored", lambda: stored(-10))
    main(["orphans"])
    assert capsys.readouterr().out == f"{key}\n1 files without a row\n"
    assert shelf.storage.exists(key)
    main(["orphans", "--delete"])
    assert not shelf.storage.exists(key)
    assert shelf.storage.exists(run_key(shelf, file))


def run_key(shelf: Shelf, file: str) -> Any:
    with Session(shelf.engine) as session:
        return session.get_one(Artifact, UUID(file)).key


def test_waiting_grows_with_every_attempt(world: World, shelf: Shelf, dev: Person, machines: FakeMachines) -> None:
    file = shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"]
    machines.broken = {"start"}
    waits = []
    for _ in range(2):
        now(shelf)
        [(wait,)] = shelf.sql("SELECT next_step_at - now() FROM sandbox_runs")
        waits.append(wait)
    assert timedelta(seconds=50) < waits[0] < waits[1] < timedelta(minutes=3)
    assert run_of(shelf, file).state == "queued"


def test_facts_that_are_not_readable_do_not_stop_anything(
    world: World, tmp_path: Path, dev: Person, machines: FakeMachines
) -> None:
    shelf, project_id = Shelf(world, tmp_path, machines, compatibility_systems=[SYSTEM]), world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    shelf.storage.write_facts(run_key(shelf, file), b'{"schema_version": "0"}')
    shelf.sql("UPDATE artifacts SET reported = false, changed_at = clock_timestamp() RETURNING 1")
    assert shelf.pipeline.report(UUID(file))
    assert about(dev, project_id)["compatibility"] == []
    assert shelf.get(dev, f"{file}/inventory", 409)["code"] == "not_inspected"
    assert shelf.get(dev, f"{file}/readiness")["ready"] is False


def test_one_broken_run_does_not_hold_up_the_others(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    files = [shelf.scanned(dev, world.draft(dev), zipped(KIT))["artifact_id"] for _ in range(2)]
    broken = str(run_of(shelf, files[0]).run_id)
    shelf.sql(f"UPDATE sandbox_runs SET limits = '[]' WHERE run_id = '{broken}' RETURNING 1")  # noqa: S608
    now(shelf)
    assert run_of(shelf, files[1]).state == "running"


def test_one_broken_file_does_not_hold_up_the_others(
    world: World, shelf: Shelf, dev: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (shelf.upload(dev, world.draft(dev), zipped(KIT))["artifact_id"] for _ in range(2))
    scan = type(shelf.pipeline)._scan

    def fragile(pipeline: Any, artifact: Artifact) -> Any:
        if str(artifact.artifact_id) == first:
            raise RuntimeError
        return scan(pipeline, artifact)

    monkeypatch.setattr(type(shelf.pipeline), "_scan", fragile)
    shelf.pipeline.advance_due()
    assert shelf.get(dev, first)["status"] == "processing"  # until its claim ends
    assert shelf.get(dev, second)["scan_state"] == "passed"


def test_a_run_that_never_started_has_no_evidence(
    world: World, shelf: Shelf, dev: Person, machines: FakeMachines
) -> None:
    project_id = world.draft(dev)
    file = shelf.scanned(dev, project_id, zipped(KIT))["artifact_id"]
    assert shelf.client.post(f"/api/v1/artifacts/{file}/build/cancel", headers=dev.headers).status_code == 202
    now(shelf)
    assert (run_of(shelf, file).state, run_of(shelf, file).evidence) == ("cancelled", None)
    assert about(dev, project_id)["build"] | {"state": "error", "tool": ""} == about(dev, project_id)["build"]


def test_a_sold_file_from_another_storage(world: World, tmp_path: Path, dev: Person) -> None:
    shelf, data = Shelf(world, tmp_path, storage=MemoryStorage()), zipped(KIT)
    sale = Sale(world, shelf, dev)
    reply = fetch(shelf, sale.buyer, sale.release)
    assert (reply.status_code, reply.content) == (200, data)
