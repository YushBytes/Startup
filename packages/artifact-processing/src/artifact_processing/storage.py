"""Where files are kept. Keys are made from our own IDs, never from what a person sent, and nothing here has an address
on the web: a file leaves only through the download route.

`Storage` is all that the rest of the service knows. `LocalStorage` is for development and tests, and shared
environments refuse it. tests/unit/test_artifact_storage.py has the tests that every
other adapter must pass.
"""

import hashlib
import os
import re
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol
from uuid import UUID, uuid4

CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Key:
    """An ID and the checksum of the bytes. Other bytes have another key, so nothing is ever stored over a file."""

    artifact_id: UUID
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_id, UUID) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("a key is made from an ID and a checksum")

    def __str__(self) -> str:
        return f"{self.artifact_id}/{self.sha256}"


class Incoming(Protocol):
    """A file that is still arriving. It is thrown away unless `keep` is called."""

    size: int

    def write(self, data: bytes) -> None: ...

    @property
    def sha256(self) -> str: ...

    def head(self, count: int) -> bytes: ...

    def keep(self, key: Key) -> None:
        """Raises ValueError when the bytes are not those of the key, and FileExistsError when it is taken."""

    def discard(self) -> None: ...


class Storage(Protocol):
    """Files are written once and never changed. An adapter for object storage has to refuse to write over a file on
    the side of the provider, keep everything private and encrypted, and never make a public address."""

    def incoming(self) -> Incoming: ...

    def open(self, key: Key) -> IO[bytes]:
        """A real file on this machine, because the reader of archives is another process. Object storage gives a
        private copy that is gone when it is closed. The caller compares the checksum. Raises FileNotFoundError."""

    def exists(self, key: Key) -> bool: ...

    def free_bytes(self) -> int | None:
        """None: there is no limit that we have to watch."""

    def remove(self, key: Key) -> None:
        """Only for an upload that was not recorded. A recorded file is never removed."""

    def write_facts(self, key: Key, data: bytes) -> None: ...

    def read_facts(self, key: Key) -> bytes | None: ...

    def clear_incoming(self, older_than_seconds: float = 86_400) -> int:
        """Removes uploads that were cut off by a crash."""

    def stored(self, older_than_seconds: float = 86_400) -> Iterator[Key]:
        """Every file, for finding those without a row."""


def checksum(file: IO[bytes]) -> str:
    """Reads from the start and goes back there."""
    file.seek(0)
    digest = hashlib.sha256()
    while chunk := file.read(CHUNK):
        digest.update(chunk)
    file.seek(0)
    return digest.hexdigest()


def _settle(folder: Path) -> None:
    """Writes down the new name as well, so that a power cut does not lose a file that the database knows."""
    if os.name == "posix":
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return float("-inf")  # another process was faster


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


class _LocalIncoming:
    def __init__(self, folder: "LocalStorage", path: Path) -> None:
        self._folder, self._path = folder, path
        self._file: IO[bytes] = open(path, "xb", opener=_private)  # noqa: SIM115  # closed by keep or discard
        self._digest, self._head, self.size = hashlib.sha256(), b"", 0

    def write(self, data: bytes) -> None:
        self._file.write(data)
        self._digest.update(data)
        if len(self._head) < 1024:
            self._head = (self._head + data)[:1024]
        self.size += len(data)

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()

    def head(self, count: int) -> bytes:
        return self._head[:count]

    def keep(self, key: Key) -> None:
        if key.sha256 != self.sha256:
            raise ValueError("these bytes belong to another key")
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        target = self._folder.path(key, "file")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.exists():
            raise FileExistsError(str(key))
        self._path.rename(target)
        if os.name == "posix":
            target.chmod(0o400)
        for folder in target.parents[:3]:  # two of them can be new as well
            _settle(folder)

    def discard(self) -> None:
        self._file.close()
        self._path.unlink(missing_ok=True)


class LocalStorage:
    """A private folder, for development only: no encryption, no copies, and service and worker need the same disk."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._incoming = self.root / "incoming"
        # One after the other: `mode` is only for the last folder that is made.
        for folder in (self.root, self._incoming, self.root / "files"):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    def path(self, key: Key, kind: str) -> Path:
        name = str(key.artifact_id)
        return self.root / "files" / name[:2] / name / f"{key.sha256}.{kind}"

    def incoming(self) -> _LocalIncoming:
        return _LocalIncoming(self, self._incoming / uuid4().hex)

    def open(self, key: Key) -> IO[bytes]:
        return open(self.path(key, "file"), "rb")

    def exists(self, key: Key) -> bool:
        return self.path(key, "file").is_file()

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free

    def remove(self, key: Key) -> None:
        for kind in ("file", "facts"):
            self.path(key, kind).unlink(missing_ok=True)

    def write_facts(self, key: Key, data: bytes) -> None:
        with self._replacing(self.path(key, "facts")) as file:
            file.write(data)

    def read_facts(self, key: Key) -> bytes | None:
        try:
            return self.path(key, "facts").read_bytes()
        except FileNotFoundError:
            return None

    @contextmanager
    def _replacing(self, target: Path) -> Iterator[IO[bytes]]:
        """Readers see the old content or the new one, never a part."""
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        draft = self._incoming / uuid4().hex
        try:
            with open(draft, "xb", opener=_private) as file:
                yield file
            draft.replace(target)
        finally:
            draft.unlink(missing_ok=True)

    def clear_incoming(self, older_than_seconds: float = 86_400) -> int:
        removed = 0
        for path in self._incoming.iterdir():
            if _age(path) > older_than_seconds:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def stored(self, older_than_seconds: float = 86_400) -> Iterator[Key]:
        for path in sorted((self.root / "files").glob("*/*/*.file")):
            if _age(path) > older_than_seconds:
                yield Key(UUID(path.parent.name), path.stem)
