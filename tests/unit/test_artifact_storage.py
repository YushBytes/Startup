"""What every storage adapter has to do. A new one is added to `storage` below and must pass all of it unchanged."""

import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from artifact_processing.storage import Key, LocalStorage, Storage

from tests.artifacts import MemoryStorage


@pytest.fixture(params=["local", "memory"])
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> Storage:
    return LocalStorage(tmp_path) if request.param == "local" else MemoryStorage()


def key_of(data: bytes, artifact_id: UUID | None = None) -> Key:
    return Key(artifact_id or uuid4(), hashlib.sha256(data).hexdigest())


def store(storage: Storage, data: bytes, key: Key | None = None) -> Key:
    incoming, key = storage.incoming(), key or key_of(data)
    incoming.write(data)
    try:
        incoming.keep(key)
    finally:
        incoming.discard()
    return key


def test_a_file_comes_back_as_it_was(storage: Storage) -> None:
    key = store(storage, b"one")
    with storage.open(key) as file:
        assert file.fileno() >= 0  # the reader of archives gets the file itself, not a path
        assert file.read() == b"one"
    assert storage.exists(key)


def test_nothing_is_stored_over_a_file(storage: Storage) -> None:
    key = store(storage, b"one")
    with pytest.raises(FileExistsError):
        store(storage, b"one", key)
    with pytest.raises(ValueError, match="another key"):
        store(storage, b"two", key)
    other = store(storage, b"two", key_of(b"two", key.artifact_id))
    for known, data in ((key, b"one"), (other, b"two")):
        with storage.open(known) as file:
            assert file.read() == data


def test_an_upload_is_not_a_file_before_it_is_kept(storage: Storage) -> None:
    incoming, key = storage.incoming(), key_of(b"half")
    incoming.write(b"half")
    assert not storage.exists(key)
    incoming.discard()
    incoming.discard()
    assert not storage.exists(key)
    with pytest.raises(FileNotFoundError):
        storage.open(key)
    assert list(storage.stored(-10)) == []


def test_uploads_that_were_cut_off_are_removed_and_files_are_not(storage: Storage) -> None:
    key, left = store(storage, b"one"), storage.incoming()
    left.write(b"cut off")
    if isinstance(storage, LocalStorage):
        left._file.close()  # type: ignore[attr-defined]
    assert (storage.clear_incoming(), storage.clear_incoming(-10), storage.clear_incoming(-10)) == (0, 1, 0)
    assert storage.exists(key)


def test_facts_belong_to_exactly_one_file(storage: Storage) -> None:
    key = store(storage, b"one")
    assert storage.read_facts(key) is None
    storage.write_facts(key, b"old")
    storage.write_facts(key, b"new")
    assert storage.read_facts(key) == b"new"
    assert storage.read_facts(key_of(b"two", key.artifact_id)) is None


def test_removed_with_everything_that_belongs_to_it(storage: Storage) -> None:
    key, other = store(storage, b"one"), store(storage, b"one")
    storage.write_facts(key, b"x")
    storage.remove(key)
    storage.remove(key)
    assert (storage.exists(key), storage.read_facts(key), storage.exists(other)) == (False, None, True)


def test_every_file_can_be_listed(storage: Storage) -> None:
    keys = {store(storage, b"one"), store(storage, b"two")}
    storage.write_facts(next(iter(keys)), b"x")
    assert set(storage.stored(-10)) == keys
    assert list(storage.stored()) == []  # an upload that is just being recorded is not listed


def test_space(storage: Storage) -> None:
    free = storage.free_bytes()
    assert free is None or free > 0


@pytest.mark.parametrize("sha256", ["", "../../etc/passwd", "A" * 64, "a" * 63, "a" * 64 + "\n", "a" * 64 + "/.."])
def test_a_key_is_never_a_path(sha256: str) -> None:
    with pytest.raises(ValueError, match="made from an ID"):
        Key(uuid4(), sha256)
    with pytest.raises(ValueError, match="made from an ID"):
        Key("../../etc", "a" * 64)  # type: ignore[arg-type]


@pytest.mark.skipif(os.name != "posix", reason="Windows has no such modes")
def test_local_files_are_private_and_cannot_be_changed(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    key = store(storage, b"one")
    assert storage.path(key, "file").stat().st_mode & 0o777 == 0o400
