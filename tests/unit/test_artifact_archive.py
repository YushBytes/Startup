import contextlib
import io
import os
import struct
import tarfile
import warnings
import zipfile
import zlib

import pytest
from artifact_processing.archive import Limits, RefusedError, TooSlowError, UnsupportedError, detect, format_of_name
from artifact_processing.storage import checksum

from tests.artifacts import KIT, LIMITS, look, tarred, zipped


def refused(data: bytes, form: str = "zip", limits: Limits = LIMITS) -> str:
    with pytest.raises(RefusedError) as caught:
        look(data, form, limits)  # type: ignore[arg-type]
    return caught.value.rule


@pytest.mark.parametrize("form", ["zip", "tar.gz", "tar"])
def test_inventory_is_complete_and_the_same_each_time(form: str) -> None:
    data = zipped(KIT) if form == "zip" else tarred(KIT, mode="w" if form == "tar" else "w:gz")
    assert detect(data[:512]) == form
    first, second = look(data, form).facts, look(data, form).facts  # type: ignore[arg-type]
    assert first.model_dump(exclude={"artifact_id"}) == second.model_dump(exclude={"artifact_id"})
    assert (first.root, [f.path for f in first.files]) == (
        "kit",
        ["LICENSE", "README.md", "main.py", "pyproject.toml", "uv.lock"],
    )
    assert first.files[2].sha256 == checksum(io.BytesIO(KIT["kit/main.py"].encode()))
    assert (first.languages, first.manifests, first.lockfiles) == ({"Python": 15}, ["pyproject.toml"], ["uv.lock"])


BAD_NAMES = [
    ("../evil", "path_traversal"),
    ("a/../../evil", "path_traversal"),
    ("/etc/passwd", "unsafe_path"),
    ("C:/Windows/evil", "unsafe_path"),
    ("a\\..\\evil", "unsafe_path"),
    ("a\nb", "control_characters"),
    ("a\u202etxt.exe", "misleading_name"),
    ("d/" * 60 + "f", "unsafe_path"),
    ("n" * 1100, "unsafe_path"),
]


@pytest.mark.parametrize(("name", "rule"), BAD_NAMES)
def test_dangerous_names_are_refused(name: str, rule: str) -> None:
    raw = bytearray(zipped({name.replace("\\", "/"): "x"}))
    if "\\" in name:  # zipfile cannot write one on Windows
        raw = bytearray(bytes(raw).replace(b"a/../evil", b"a\\..\\evil"))
    assert refused(bytes(raw)) == rule
    assert refused(tarred({name: "x"}), "tar.gz") == rule


def link(name: str, target: str, kind: bytes = tarfile.SYMTYPE) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return info


@pytest.mark.parametrize(
    "target", ["/etc/passwd", "../outside", "a/../../outside", "inner/../..", "..\\outside", "C:/x", ""]
)
def test_links_that_leave_the_archive_are_refused(target: str) -> None:
    assert refused(tarred({}, link("l", target)), "tar.gz") == "link_outside"
    info = zipfile.ZipInfo("l")
    info.create_system, info.external_attr = 3, 0o120777 << 16
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as made:
        made.writestr(info, target)
    assert refused(data.getvalue()) == "link_outside"


def test_links_inside_are_listed_and_nothing_goes_through_them() -> None:
    assert look(tarred({"a/b": "x"}, link("a/l", "b"), link("h", "a/b", tarfile.LNKTYPE)), "tar.gz").facts.links == [
        "a/l",
        "h",
    ]
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as made:
        made.addfile(link("l", "a"))
        made.addfile(tarfile.TarInfo("l/evil"))
    assert refused(data.getvalue(), "tar.gz") == "path_through_link"
    assert refused(tarred({}, link("h", "missing", tarfile.LNKTYPE)), "tar.gz") == "link_outside"


@pytest.mark.parametrize("kind", [tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE])
def test_devices_are_refused(kind: bytes) -> None:
    assert refused(tarred({}, link("dev", "", kind)), "tar.gz") == "special_file"


def test_two_files_with_one_name_are_refused() -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as made, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        made.writestr("a", "harmless")
        made.writestr("a", "other")
    assert refused(data.getvalue()) == "duplicate_path"
    assert [n.subject for n in look(zipped({"Read": "1", "read": "2"})).notes] == ["read"]


def test_bombs_and_floods_are_refused() -> None:
    bomb = {"zeros": bytes(30_000_000)}
    assert refused(zipped(bomb)) == "decompression_bomb"
    assert refused(tarred(bomb), "tar.gz") == "decompression_bomb"
    small = Limits(expanded_bytes=100_000, entries=5, ratio=200, seconds=30)
    assert refused(zipped({"r": os.urandom(100_001)}), "zip", small) == "too_large_unpacked"
    assert refused(tarred({"r": os.urandom(100_001)}), "tar.gz", small) == "too_large_unpacked"
    many = {f"f{i}": "" for i in range(6)}
    assert refused(zipped(many), "zip", small) == "too_many_files"
    assert refused(tarred(many), "tar.gz", small) == "too_many_files"
    # Refused by its size alone, before the directory is loaded.
    assert refused(zipped({f"{i:0>200}": "" for i in range(3000)}), "zip", small) == "too_many_files"


def test_reading_ends_when_the_time_is_over() -> None:
    with pytest.raises(TooSlowError):
        look(zipped(KIT), limits=Limits(expanded_bytes=10**9, entries=100, ratio=200, seconds=-1))


@pytest.mark.parametrize("form", ["zip", "tar.gz", "tar"])
def test_damaged_archives_are_refused_and_never_crash(form: str) -> None:
    whole = zipped(KIT) if form == "zip" else tarred(KIT, mode="w" if form == "tar" else "w:gz")
    for end in range(4, len(whole) - (10_240 if form == "tar" else 1), max(1, len(whole) // 60)):
        try:
            look(whole[:end], form)  # type: ignore[arg-type]
        except RefusedError:
            continue
        assert form == "tar" and end % 512 == 0  # cut between two files, which cannot be told from a whole one
    for at in range(0, len(whole), max(1, len(whole) // 200)):
        changed = bytearray(whole)
        changed[at] ^= 0xFF
        with contextlib.suppress(RefusedError, UnsupportedError):
            look(bytes(changed), form)  # type: ignore[arg-type]


def test_what_only_some_programs_would_see_is_refused() -> None:
    good = zipped({"a": "harmless"})
    assert refused(b"PK\x03\x04 a program before the archive" + good) in ("hidden_data", "malformed")
    # A second archive in front, whose files the last directory does not name.
    assert refused(zipped({"evil": "x"}) + good) == "hidden_data"
    # The directory says less than there is.
    text = b"harmless" + b" and more" * 10
    data = bytearray(zipped({"a": text}))
    directory = data.rfind(b"PK\x01\x02")
    for place in (14, directory + 16):
        struct.pack_into("<L", data, place, zlib.crc32(b"harmless"))
    for place in (22, directory + 24):
        struct.pack_into("<L", data, place, 8)
    assert zipfile.ZipFile(io.BytesIO(bytes(data))).read("a") == b"harmless"  # what a scanner would have seen
    assert refused(bytes(data)) == "hidden_data"
    # Two names for one file.
    renamed = bytearray(good)
    renamed[30:31] = b"b"
    assert refused(bytes(renamed)) == "hidden_data"
    # Something after the end mark.
    assert refused(tarred({"a": "x"}, mode="w") + tarred({"evil": "x"}, mode="w"), "tar") == "hidden_data"


def test_what_cannot_be_read_is_unsupported_and_not_safe() -> None:
    encrypted = bytearray(zipped({"a": "x"}))
    directory = encrypted.rfind(b"PK\x01\x02")
    encrypted[6] |= 1
    encrypted[directory + 8] |= 1
    for data in (bytes(encrypted), zipped({"a": "x"}, zipfile.ZIP_LZMA)):
        with pytest.raises(UnsupportedError):
            look(data)


def test_a_huge_tar_header_is_not_loaded() -> None:
    header = tarfile.TarInfo("x")
    header.type, header.size = tarfile.XHDTYPE, 5_000_000_000
    assert refused(header.tobuf(tarfile.GNU_FORMAT) + bytes(1024), "tar") == "malformed"
    sized = tarfile.TarInfo("a")
    sized.pax_headers = {"size": "1"}
    data = sized.tobuf(tarfile.PAX_FORMAT)
    with pytest.raises(UnsupportedError):
        look(data + bytes(1024), "tar")


def test_long_and_unusual_names_are_read() -> None:
    names = ["d/" + "long" * 60, "d/größe.txt"]
    for kind in (tarfile.GNU_FORMAT, tarfile.PAX_FORMAT):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=kind) as made:
            for name in names:
                made.addfile(tarfile.TarInfo(name))
        assert [f.path for f in look(data.getvalue(), "tar").facts.files] == sorted(n[2:] for n in names)
    assert [f.path for f in look(zipped(dict.fromkeys(names, "x"))).facts.files] == sorted(n[2:] for n in names)


def test_type_by_name_and_by_content() -> None:
    assert [format_of_name(n) for n in ("a.ZIP", "a.tar.gz", "a.tgz", "a.tar", "a.exe", "zip")] == [
        "zip", "tar.gz", "tar.gz", "tar", None, None,
    ]  # fmt: skip
    assert detect(b"MZ\x90\x00") is None
