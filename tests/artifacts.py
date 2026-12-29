"""Archives made in memory, stand-ins for the scanners, and the artifact service beside the real core API."""

import hashlib
import io
import json
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from uuid import UUID, uuid4

import httpx2
from artifact_processing.app import Artifacts, build
from artifact_processing.archive import Format, Limits
from artifact_processing.checks import Check, Finding, finished, unfinished
from artifact_processing.core_client import CoreClient
from artifact_processing.dependencies import Dependencies
from artifact_processing.execution import Execution
from artifact_processing.facts import Inspection, inspect
from artifact_processing.pipeline import Pipeline
from artifact_processing.sandbox import Image, Isolation, Job, MachineGoneError, Observation
from artifact_processing.settings import ArtifactSettings
from artifact_processing.storage import Key, LocalStorage, Storage
from fastapi.testclient import TestClient
from platform_ops.worker import drain, register

from tests.core import ARTIFACTS, Person, World

LIMITS = Limits(expanded_bytes=50_000_000, entries=1000, ratio=200, seconds=30)
KIT = {
    "kit/README.md": "# Invoice Kit\n",
    "kit/LICENSE": "MIT\n",
    "kit/pyproject.toml": '[project]\nname = "kit"\nrequires-python = ">=3.12"\ndependencies = ["fastapi>=0.1"]\n',
    "kit/uv.lock": '[[package]]\nname = "fastapi"\nversion = "0.115.0"\n'
    'source = { registry = "https://pypi.org/simple" }\n',
    "kit/main.py": "print('hello')\n",
}


def zipped(files: Mapping[str, str | bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", method) as target:
        for name, content in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = method
            target.writestr(info, content)
    return data.getvalue()


def tarred(files: Mapping[str, str | bytes], *extra: tarfile.TarInfo, mode: str = "w:gz") -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode=mode) as target:  # type: ignore[call-overload]
        for name, content in files.items():
            raw = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            target.addfile(info, io.BytesIO(raw))
        for info in extra:
            target.addfile(info)
    return data.getvalue()


def look(data: bytes, form: Format = "zip", limits: Limits = LIMITS) -> Inspection:
    return inspect(io.BytesIO(data), form, len(data), limits, uuid4(), "ab" * 32)


class FakeMalware:
    """`answer` is ok, found, down, or an exception that is raised."""

    def __init__(self, answer: str | Exception = "ok") -> None:
        self.answer, self.seen = answer, 0

    def scan(self, file: IO[bytes]) -> Check:
        self.seen += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer == "down":
            return unfinished("malware", "error", "ClamAV did not answer.", tool="ClamAV")
        found = Finding(rule="malware", severity="critical", message="Malware was found", subject="", blocking=True)
        return finished("malware", "ClamAV", "test", [found] if self.answer == "found" else [])

    def signatures(self) -> tuple[str, datetime]:
        return "test", datetime.now(UTC)


class FakeVulnerabilities:
    def __init__(self, *findings: Finding) -> None:
        self.findings = findings

    def scan(self, found: Dependencies) -> Check:
        return finished("vulnerabilities", "OSV", "test", self.findings)


PYTHON_IMAGE = Image(ref="images.invalid/python@sha256:" + "a" * 64, architecture="x86_64", version="3.13.1")


class FakeMachines:
    """Runs nothing. The test says what a machine would have answered (`ends`) and what does not work (`broken`)."""

    isolation: Isolation = "test_double"

    def __init__(self) -> None:
        self.jobs: dict[UUID, Job] = {}
        self.files: dict[UUID, bytes] = {}
        self.answers: dict[UUID, Observation] = {}
        self.destroyed: list[UUID] = []
        self.broken: set[str] = set()

    def _may_break(self, name: str) -> None:
        if name in self.broken:
            raise OSError("the host does not answer")

    def start(self, job: Job, file: IO[bytes]) -> None:
        self._may_break("start")
        self.jobs.setdefault(job.run_id, job)
        self.files.setdefault(job.run_id, file.read())

    def observe(self, run_id: UUID) -> Observation:
        self._may_break("observe")
        if run_id not in self.jobs:
            raise MachineGoneError
        return self.answers.get(run_id, Observation(finished=False))

    def destroy(self, run_id: UUID) -> None:
        self._may_break("destroy")
        self.jobs.pop(run_id, None)
        self.destroyed.append(run_id)

    def machines(self) -> list[UUID]:
        return list(self.jobs)

    def ends(self, run_id: UUID, *codes: int, log: bytes = b"") -> None:
        steps = [
            {"name": s.name, "exit_code": c, "seconds": 1}
            for s, c in zip(self.jobs[run_id].recipe.steps, codes, strict=False)
        ]
        result = json.dumps({"schema_version": 1, "run_id": str(run_id), "steps": steps}).encode()
        self.answers[run_id] = Observation(finished=True, exit_code=max(codes), result=result, log=log)


class MemoryStorage:
    """A second adapter that shares no code with the first one, to show that the service depends on neither."""

    def __init__(self) -> None:
        self.files: dict[tuple[Key, str], bytes] = {}
        self.open_uploads: list[MemoryIncoming] = []

    def incoming(self) -> "MemoryIncoming":
        self.open_uploads.append(MemoryIncoming(self))
        return self.open_uploads[-1]

    def open(self, key: Key) -> IO[bytes]:
        if (key, "file") not in self.files:
            raise FileNotFoundError(str(key))
        copy = tempfile.TemporaryFile()  # noqa: SIM115 - the caller closes it
        copy.write(self.files[key, "file"])
        copy.seek(0)
        return copy

    def exists(self, key: Key) -> bool:
        return (key, "file") in self.files

    def free_bytes(self) -> int | None:
        return None

    def remove(self, key: Key) -> None:
        for kind in ("file", "facts"):
            self.files.pop((key, kind), None)

    def write_facts(self, key: Key, data: bytes) -> None:
        self.files[key, "facts"] = data

    def read_facts(self, key: Key) -> bytes | None:
        return self.files.get((key, "facts"))

    def clear_incoming(self, older_than_seconds: float = 86_400) -> int:
        old = [u for u in self.open_uploads if time.time() - u.made > older_than_seconds]
        self.open_uploads = [u for u in self.open_uploads if u not in old]
        return len(old)

    def stored(self, older_than_seconds: float = 86_400) -> Iterator[Key]:
        yield from [key for key, kind in self.files if kind == "file" and older_than_seconds <= 0]


class MemoryIncoming:
    def __init__(self, storage: MemoryStorage) -> None:
        self._storage, self._data, self.made = storage, bytearray(), time.time()

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self._data).hexdigest()

    def write(self, chunk: bytes) -> None:
        self._data += chunk

    def head(self, size: int) -> bytes:
        return bytes(self._data[:size])

    def keep(self, key: Key) -> None:
        if key.sha256 != self.sha256:
            raise ValueError("these bytes belong to another key")
        if self._storage.exists(key):
            raise FileExistsError(str(key))
        self._storage.files[key, "file"] = bytes(self._data)
        self.discard()

    def discard(self) -> None:
        if self in self._storage.open_uploads:
            self._storage.open_uploads.remove(self)


class Shelf:
    """The artifact service, connected to the core API of a `World` as in production."""

    def __init__(
        self,
        world: World,
        folder: Path,
        machines: FakeMachines | None = None,
        storage: Storage | None = None,
        **changes: Any,
    ) -> None:
        self.world, self.engine, self.machines = world, world.engine, machines
        self.storage: Storage = storage or LocalStorage(folder)
        self.settings = ArtifactSettings.model_validate(
            {"database_url": "unused", "artifacts_storage_dir": folder} | changes
        )
        self.malware = FakeMalware()
        self.client = self._start(world.client)

    def _start(self, http: httpx2.Client) -> TestClient:
        core = CoreClient(http, "http://testserver", ARTIFACTS["X-Service-Key"])
        optional = frozenset(self.settings.optional_checks)
        images = {"python": PYTHON_IMAGE}
        self.execution = Execution(
            self.engine,
            self.storage,
            self.machines,
            images,  # type: ignore[arg-type]
            testing=True,
        )
        self.pipeline = Pipeline(
            self.engine,
            self.storage,
            core,
            LIMITS,
            self.malware,
            FakeVulnerabilities(),
            optional,
            execution=self.execution,
            systems=tuple(self.settings.compatibility_systems),
        )
        self.consumer = self.pipeline.consumer()
        register(self.engine, [self.consumer])
        self.service = Artifacts(self.settings, self.engine, self.storage, core, self.pipeline)
        return TestClient(build(self.service))

    def core_down(self) -> None:
        self.client = self._start(httpx2.Client(transport=httpx2.MockTransport(lambda _: httpx2.Response(502))))

    def core_up(self) -> None:
        self.client = self._start(self.world.client)

    def upload(self, person: Person, project_id: str, data: bytes, expect: int = 201, **changes: Any) -> Any:
        params = {"project_id": project_id, "filename": "kit.zip"} | changes.pop("params", {})
        headers = person.headers | changes.pop("headers", {})
        reply = self.client.post("/api/v1/artifacts", params=params, headers=headers, content=data)
        assert reply.status_code == expect, reply.text
        return reply.json()

    def get(self, person: Person, path: str, expect: int = 200) -> Any:
        reply = self.client.get(f"/api/v1/artifacts/{path}", headers=person.headers)
        assert reply.status_code == expect, (path, reply.status_code, reply.text)
        return reply.json()

    def work(self) -> None:
        drain(self.engine, [self.consumer])
        while self.pipeline.wake.is_set():
            self.pipeline.wake.clear()
            for _ in range(3):
                self.pipeline.advance_due()

    def scanned(self, person: Person, project_id: str, data: bytes, **changes: Any) -> Any:
        made = self.upload(person, project_id, data, **changes)
        self.work()
        return self.get(person, made["artifact_id"])

    def stored(self, artifact_id: str, *, writable: bool = False) -> Path:
        """Where the local adapter keeps a file, for tests that damage it."""
        assert isinstance(self.storage, LocalStorage)
        [(sha256,)] = self.sql(f"SELECT sha256 FROM artifacts WHERE artifact_id = '{artifact_id}'")  # noqa: S608
        path = self.storage.path(Key(UUID(artifact_id), sha256), "file")
        if writable:
            path.chmod(0o600)
        return path

    def replace(self, artifact_id: str, data: bytes) -> None:
        self.stored(artifact_id, writable=True).write_bytes(data)

    def sql(self, query: str) -> Any:
        with self.engine.begin() as conn:
            result = conn.exec_driver_sql(query)
            return result.all() if result.returns_rows else None
