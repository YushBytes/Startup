"""The rules of the sandbox. Nothing is run here: the observations are made up."""

import json
from typing import Any
from uuid import uuid4

import pytest
from artifact_processing.execution import Execution
from artifact_processing.sandbox import (
    _MOVES,
    ACTIVE,
    MAX_RESULT,
    RECIPES,
    IllegalMoveError,
    Image,
    Job,
    Observation,
    Outcome,
    SandboxLimits,
    State,
    Step,
    check_move,
    choose,
    evidence,
    normalise,
)
from pydantic import ValidationError
from sqlalchemy import create_engine

from tests.artifacts import KIT, PYTHON_IMAGE, FakeMachines, MemoryStorage, look, zipped

JOB = Job(
    run_id=uuid4(),
    sha256="a" * 64,
    archive_format="zip",
    image=PYTHON_IMAGE,
    recipe=RECIPES["python-project"],
    limits=SandboxLimits(seconds=60, output_bytes=1000),
)
TOKEN = "ghp_" + "a1B2" * 9


def report(*steps: tuple[str, int], **changes: Any) -> bytes:
    made = [{"name": name, "exit_code": code, "seconds": 1.5} for name, code in steps]
    return json.dumps({"schema_version": 1, "run_id": str(JOB.run_id), "steps": made} | changes).encode()


GOOD = report(("install", 0), ("check", 0))


@pytest.mark.parametrize(
    ("seen", "state"),
    [
        ({"exit_code": 0, "result": GOOD}, "succeeded"),
        ({"exit_code": 1, "result": report(("install", 1))}, "failed"),
        ({"exit_code": 0, "result": report(("install", 0), ("check", 2))}, "failed"),
        ({"stopped_by": "time"}, "timed_out"),
        ({"stopped_by": "memory", "exit_code": 137}, "out_of_resources"),
        # What the host saw comes before what the machine says.
        ({"stopped_by": "time", "exit_code": 0, "result": GOOD}, "timed_out"),
        ({"stopped_by": "output", "exit_code": 0, "result": GOOD}, "out_of_resources"),
        ({"exit_code": 1, "result": GOOD}, "error"),
        ({"exit_code": None, "result": GOOD}, "error"),
        # Nonsense and forgeries are never a success, and never the fault of the project.
        ({"exit_code": 0}, "error"),
        ({"exit_code": 0, "result": b"{"}, "error"),
        ({"exit_code": 0, "result": b"\xff\xfe"}, "error"),
        ({"exit_code": 0, "result": GOOD + b" " * MAX_RESULT}, "error"),
        ({"exit_code": 0, "result": report()}, "error"),
        ({"exit_code": 0, "result": report(("install", 0))}, "error"),
        ({"exit_code": 0, "result": report(("check", 0), ("install", 0))}, "error"),
        ({"exit_code": 0, "result": report(("install", 1), ("check", 0))}, "error"),
        ({"exit_code": 0, "result": report(("install", 0), ("check", 0), ("more", 0))}, "error"),
        ({"exit_code": 0, "result": report(("install", 0), ("check", 0), run_id=str(uuid4()))}, "error"),
        ({"exit_code": 0, "result": report(("install", 0), ("check", 0), verdict="compatible")}, "error"),
        ({"exit_code": 0, "result": report(("install", 0), ("check", 0), schema_version=2)}, "error"),
    ],
)
def test_what_an_observation_is_worth(seen: dict[str, Any], state: State) -> None:
    observation = Observation(finished=True, **seen)
    assert normalise(JOB, observation).state == state
    assert normalise(JOB, observation) == normalise(JOB, observation)


def test_a_recipe_without_steps_never_succeeds() -> None:
    """A run gets one when its recipe changed while it was going on."""
    job = JOB.model_copy(update={"recipe": JOB.recipe.model_copy(update={"steps": ()})})
    for result in (report(), GOOD):
        assert normalise(job, Observation(finished=True, exit_code=0, result=result)).state == "error"


def test_states_only_move_forward() -> None:
    for old, allowed in _MOVES.items():
        for new in (*_MOVES, "succeeded", "failed", "timed_out", "out_of_resources", "cancelled", "error"):
            if new in allowed:
                check_move(old, new)
            else:
                with pytest.raises(IllegalMoveError):
                    check_move(old, new)
    assert set(_MOVES) == set(ACTIVE)  # so nothing leaves a final state
    with pytest.raises(IllegalMoveError):
        check_move("queued", "succeeded")
    with pytest.raises(IllegalMoveError):
        check_move("succeeded", "failed")
    with pytest.raises(ValidationError):
        Outcome(state="running")


@pytest.mark.parametrize(
    "change",
    [
        {"seconds": 0}, {"seconds": 3601}, {"memory_mb": 1}, {"memory_mb": 10**6}, {"cpus": 0}, {"cpus": 64},
        {"disk_mb": 0}, {"processes": 0}, {"output_bytes": -1}, {"network": True}, {"privileged": True},
    ],
)  # fmt: skip
def test_limits_have_limits(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SandboxLimits.model_validate(change)


@pytest.mark.parametrize("ref", ["python:3.13", "python@sha256:abc", "python:latest@sha256:" + "g" * 64, "; rm -rf /"])
def test_images_are_fixed_by_their_digest(ref: str) -> None:
    with pytest.raises(ValidationError):
        Image(ref=ref, architecture="x86_64", version="3.13.1")


def test_a_job_can_neither_be_changed_nor_extended() -> None:
    with pytest.raises(ValidationError):
        JOB.limits = SandboxLimits()
    with pytest.raises(ValidationError):
        Job.model_validate(JOB.model_dump() | {"env": {"KEY": "x"}})
    with pytest.raises(ValidationError):
        Step(name="x", argv=())
    with pytest.raises(ValidationError):
        Step.model_validate({"name": "x", "argv": ["a"], "network": "internet"})


def test_recipes_are_ours_alone() -> None:
    """Nothing from a project can become a command, and only installing reaches the registries."""
    for recipe in RECIPES.values():
        for step in recipe.steps:
            assert not set("".join(step.argv)) & set("${}`;&|<>*")
            assert (step.network == "registries") == (step.name == "install")


@pytest.mark.parametrize(
    ("files", "name"),
    [
        (KIT, "python-project"),
        ({"k/requirements.txt": "fastapi==0.115.0"}, "python-requirements"),
        ({"k/package.json": "{}", "k/package-lock.json": '{"lockfileVersion": 3, "packages": {}}'}, "node-npm"),
        ({"k/package.json": "{}"}, None),  # without a lock file every run would try something else
        ({"k/deep/pyproject.toml": "", "k/README.md": "x"}, None),
        ({"k/Cargo.toml": '[package]\nname = "x"'}, None),
    ],
)
def test_the_recipe_goes_by_the_files(files: dict[str, str], name: str | None) -> None:
    recipe = choose(look(zipped(files)).facts)
    assert (recipe.name if recipe else None) == name


def test_evidence_says_where_and_what() -> None:
    log = b"x" * 5000 + b"\x1b[31mred\x1b[0m \x00\xe2\x80\xaeturned\nend"
    seen = Observation(finished=True, exit_code=0, result=GOOD, log=log)
    kept = evidence(JOB, "microvm", seen, normalise(JOB, seen))
    assert (kept.image, kept.limits, kept.sha256) == (JOB.image, JOB.limits, JOB.sha256)
    assert (kept.tool, kept.exit_code, len(kept.steps)) == ("python-project 1 (microvm)", 0, 2)
    assert kept.log_bytes == JOB.limits.output_bytes  # also when an adapter gives more than it should
    assert kept.log_end.endswith("xred turned\nend")


def test_a_key_in_the_output_is_not_kept() -> None:
    seen = Observation(finished=True, exit_code=0, result=GOOD, log=f"token = {TOKEN}".encode())
    kept = evidence(JOB, "microvm", seen, normalise(JOB, seen))
    assert TOKEN not in kept.model_dump_json()
    assert "left out" in kept.log_end


def test_a_test_double_cannot_be_used_for_real() -> None:
    engine = create_engine("postgresql+psycopg://nobody@localhost/none")
    with pytest.raises(ValueError, match="isolates nothing"):
        Execution(engine, MemoryStorage(), FakeMachines())
    assert not Execution(engine, MemoryStorage()).available
