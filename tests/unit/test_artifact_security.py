"""Ways around the checks that the security review found."""

import gzip
import io
import json
import os
import struct
import subprocess
import tarfile
import time
import tracemalloc
import zipfile
import zlib
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from artifact_processing import inspector
from artifact_processing.archive import Limits, RefusedError, TooSlowError, UnsupportedError
from artifact_processing.compatibility import SystemProfile, evaluate, read
from artifact_processing.dependencies import Dependencies, Package
from artifact_processing.inspector import InspectionError, inspect_apart
from artifact_processing.scanners import Osv

from tests.artifacts import KIT, LIMITS, look, tarred, zipped

WIDE = Limits(expanded_bytes=10**9, entries=20_000, ratio=10**6, seconds=300)
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def rule(data: bytes, form: Any = "zip", limits: Limits = LIMITS) -> str:
    with pytest.raises(RefusedError) as caught:
        look(data, form, limits)
    return caught.value.rule


# --- zip: what one program sees and another does not ------------------------------------------------------------------


@pytest.mark.parametrize("system", [0, 3, 10, 19])
def test_a_link_is_a_link_whoever_made_the_archive(system: int) -> None:
    info = zipfile.ZipInfo("l")
    info.create_system, info.external_attr = system, 0o120777 << 16
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as made:
        made.writestr(info, "../../etc/passwd")
    assert rule(data.getvalue()) == "link_outside"


def test_a_folder_cannot_carry_hidden_bytes() -> None:
    raw, payload, header = zipped({"d/": b"", "a": b"x"}, zipfile.ZIP_STORED), b"HIDDEN" * 1000, 30 + 2
    data = bytearray(raw[:header] + payload + raw[header:])
    first = data.find(b"PK\x01\x02")
    second, end = data.find(b"PK\x01\x02", first + 4), data.rfind(b"PK\x05\x06")
    struct.pack_into("<L", data, 18, len(payload))
    struct.pack_into("<L", data, first + 20, len(payload))
    struct.pack_into("<L", data, second + 42, header + len(payload))
    struct.pack_into("<L", data, end + 16, first)
    assert rule(bytes(data)) == "hidden_data"


def test_the_end_of_a_zip_can_be_read_in_one_way_only() -> None:
    whole = zipped({"a": "1", "evil": "2"})
    end = whole.rfind(b"PK\x05\x06")

    def changed(place: int, form: str, *values: int) -> bytes:
        data = bytearray(whole)
        struct.pack_into(form, data, end + place, *values)
        return bytes(data)

    assert rule(changed(8, "<HH", 1, 1)) == "hidden_data"  # names one file of two
    assert rule(changed(20, "<H", 9)) == "hidden_data"  # a comment that is not there
    assert rule(changed(4, "<H", 1)) == "hidden_data"  # another disk
    assert rule(changed(16, "<L", 0)) == "hidden_data"  # the directory is somewhere else
    with_comment = whole[:end] + whole[end:-2] + struct.pack("<H", 40) + b"c" * 40
    assert len(look(with_comment).facts.files) == 2  # GitHub puts the commit here


def test_a_zip64_record_that_python_prefers_is_refused() -> None:
    whole = zipped({"a": "1"})
    first, end = whole.find(b"PK\x01\x02"), whole.rfind(b"PK\x05\x06")
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 1)
    data = bytearray(whole[:end] + locator + whole[end:])
    struct.pack_into("<H", data, first + 32, len(locator))  # it pretends to be the comment of the last file
    struct.pack_into("<L", data, end + len(locator) + 12, end + len(locator) - first)
    assert rule(bytes(data)) == "hidden_data"


def test_bytes_between_files_must_be_their_checksum() -> None:
    whole = zipped({"a": "1"}, zipfile.ZIP_STORED)
    at, truth = whole.find(b"PK\x01\x02"), struct.pack("<LLL", zlib.crc32(b"1"), 1, 1)

    def between(extra: bytes, flags: int) -> bytes:
        data = bytearray(whole[:at] + extra + whole[at:])
        struct.pack_into("<L", data, data.rfind(b"PK\x05\x06") + 16, at + len(extra))
        struct.pack_into("<H", data, 6, flags)
        struct.pack_into("<H", data, at + len(extra) + 8, flags)
        return bytes(data)

    assert rule(between(b"24 bytes nobody mentions", 0)) == "hidden_data"
    assert rule(between(b"PK\x07\x08" + truth, 0)) == "hidden_data"
    assert rule(between(b"PK\x07\x08" + b"x" * 12, 8)) == "hidden_data"
    for extra in (truth, b"PK\x07\x08" + truth):
        assert look(between(extra, 8)).facts.files[0].size == 1


def test_a_second_name_in_front_of_a_file_is_refused() -> None:
    whole = zipped({"a": "1"}, zipfile.ZIP_STORED)
    extra = struct.pack("<HHBL", 0x7075, 9, 1, zlib.crc32(b"a")) + b"evil"
    data = bytearray(whole[:31] + extra + whole[31:])
    struct.pack_into("<H", data, 28, len(extra))
    struct.pack_into("<L", data, data.rfind(b"PK\x05\x06") + 16, data.find(b"PK\x01\x02"))
    assert rule(bytes(data)) == "hidden_data"


# --- tar --------------------------------------------------------------------------------------------------------------


def block(name: str, prefix: bytes = b"", kind: bytes = tarfile.REGTYPE, size: int = 0) -> bytes:
    info = tarfile.TarInfo(name)
    info.type, info.size = kind, size
    data = bytearray(info.tobuf(tarfile.GNU_FORMAT)[:512])
    data[345 : 345 + len(prefix)] = prefix
    data[148:156] = b" " * 8
    data[148:156] = b"%06o\0 " % sum(data)
    return bytes(data)


def test_a_path_that_only_python_would_change_is_not_read() -> None:
    with pytest.raises(UnsupportedError):
        look(block("/etc/evil", b"safe") + bytes(1024), "tar")


def test_two_names_for_one_file_are_refused() -> None:
    def long(name: str) -> bytes:
        return block("././@LongLink", kind=b"L", size=len(name) + 1) + name.encode().ljust(512, b"\0")

    assert rule(long("one") + long("two") + block("x") + bytes(1024), "tar") == "hidden_data"
    record = b"9 path=a\n" + b"9 path=b\n"
    pax = block("p", kind=tarfile.XHDTYPE, size=len(record)) + record.ljust(512, b"\0")
    assert rule(pax + block("x") + bytes(1024), "tar") == "hidden_data"


def test_a_link_cannot_be_reached_by_another_spelling() -> None:
    def link(name: str, target: str) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name)
        info.type, info.linkname = tarfile.SYMTYPE, target
        return info

    # On macOS "a/b/c" goes through the link "A", so three steps up leave the folder.
    assert rule(tarred({"x/k": "1"}, link("A", "x"), link("a/b/c/l", "../../../y")), "tar.gz") == "path_through_link"
    assert rule(tarred({"a/k": "1"}, link("A", "a")), "tar.gz") == "path_through_link"
    assert rule(tarred({"cafe\u0301/k": "1"}, link("caf\u00e9", "x")), "tar.gz") == "path_through_link"


@pytest.mark.parametrize("name", [".. /evil", "a/.../evil", "a/. ./evil"])
def test_names_that_windows_shortens_to_dots_are_refused(name: str) -> None:
    assert rule(tarred({name: "1"}), "tar.gz") == "path_traversal"


@pytest.mark.parametrize("mark", ["\u200b", "\u2060", "\ufeff", "\u2028"])
def test_marks_that_nobody_sees_are_refused(mark: str) -> None:
    assert rule(zipped({f"a{mark}b": "1"})) == "misleading_name"


# --- floods -----------------------------------------------------------------------------------------------------------


def test_folders_that_are_only_named_count_as_well() -> None:
    files = {"/".join([f"{i:04d}" + "a" * 14] * 49 + ["f"]): "" for i in range(200)}
    limits = Limits(expanded_bytes=10**9, entries=2000, ratio=10**6, seconds=60)
    assert rule(tarred(files), "tar.gz", limits) == "too_many_files"


def test_one_requirement_a_million_times_needs_no_memory() -> None:
    tracemalloc.start()
    found = look(zipped({"requirements.txt": "x\n" * 50_000}), "zip", WIDE).facts.dependencies
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert [p.name for p in found.packages] == ["x"]
    assert peak < 20_000_000


@pytest.mark.parametrize("kind", ["nested", "repeated"])
def test_hostile_lock_files_do_not_take_quadratic_time(kind: str) -> None:
    if kind == "nested":
        place = "node_modules/" + "/node_modules/".join(["a"] * 5000)
        row = {"version": "1.0.0", "dependencies": {f"d{i}": "1" for i in range(5000)}}
        files = {"package-lock.json": json.dumps({"packages": {"": {}, place: row}})}
    else:
        row_of = '[[package]]\nname = "a"\nversion = "1.0.0"\ndependencies = [{{ name = "d{}" }}]\n'
        files = {"uv.lock": "".join(row_of.format(i) for i in range(5000))}
    start = time.process_time()
    look(zipped(files), "zip", WIDE)
    assert time.process_time() - start < 10


def test_empty_gzip_parts_do_not_escape_the_time_limit() -> None:
    data = gzip.compress(b"") * 100_000 + tarred({"a": "1"})
    start = time.monotonic()
    with pytest.raises(TooSlowError):
        look(data, "tar.gz", Limits(expanded_bytes=10**9, entries=9, ratio=10**6, seconds=0.2))
    assert time.monotonic() - start < 3


def test_a_million_secrets_do_not_fill_the_memory() -> None:
    line = "k = '" + TOKEN + "'\n"
    found = look(zipped({f"{i}.py": line * 3000 for i in range(15)}), "zip", WIDE).secrets
    assert 1000 <= len(found) <= 10_000
    assert found[0].blocking


def test_many_harmless_findings_do_not_hide_a_real_one() -> None:
    noise = "".join(f'password = "q{i}Zk8vT2mXw9LrB4n"\n' for i in range(6000))
    found = look(zipped({"a.py": noise, "b.py": noise + TOKEN}), "zip", WIDE).secrets
    assert [f.rule for f in found if f.blocking] == ["github_token"]
    assert len(found) < 10_000


# --- what was skipped without a word ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content", [f"$t='{TOKEN}'".encode("utf-16"), f"\0\nT={TOKEN}".encode(), f"T={TOKEN}".encode("utf-16-le")]
)
def test_a_nul_does_not_hide_a_secret(content: bytes) -> None:
    assert [f.rule for f in look(zipped({"s.ps1": content})).secrets] == ["github_token"]


def test_a_nul_does_not_hide_a_private_key() -> None:
    key = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + "MIIEowIBAAKCAQEA7bq3" * 4 + "\n"
    for content in (b"\0" + key.encode(), key.encode("utf-16-le")):
        assert [f.rule for f in look(zipped({"id": content})).secrets] == ["private_key"]


def test_a_program_that_reads_keys_is_no_leaked_key() -> None:
    program = b"\x7fELF\0\0-----BEGIN " + b"PRIVATE KEY-----\0"
    assert look(zipped({"lib.so": program})).secrets == []


def lock(row: dict[str, Any]) -> dict[str, str]:
    return {
        "package-lock.json": json.dumps({"packages": {"": {}, "node_modules/lodash": {"version": "4.17.21", **row}}})
    }


UV = '[[package]]\nname = "six"\nversion = "1.17.0"\nsource = {{ registry = "{}" }}\n'
CARGO = '[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "{}"\n'


@pytest.mark.parametrize(
    ("files", "gap"),
    [
        (lock({"resolved": "https://evil.invalid/lodash.tgz"}), True),
        (lock({"resolved": "https://registry.npmjs.org.evil.invalid/lodash.tgz"}), True),
        (lock({"resolved": "https://registry.npmjs.org/lodash/-/lodash-4.17.21.tgz"}), False),
        ({"uv.lock": UV.format("https://evil.invalid/simple")}, True),
        ({"uv.lock": UV.format("https://pypi.org/simple")}, False),
        ({"Cargo.lock": CARGO.format("registry+https://evil.invalid/index")}, True),
        ({"Cargo.lock": CARGO.format("registry+https://github.com/rust-lang/crates.io-index")}, False),
        ({"requirements.txt": "--index-url https://evil.invalid/simple\nsix==1.17.0"}, True),
        ({"requirements.txt": "-r https://evil.invalid/more.txt\nsix==1.17.0"}, True),
        ({"requirements.txt": "-r more.txt\nsix==1.17.0"}, False),
        ({"a.py": "1", "node_modules/x/package.json": "{}"}, True),
    ],
)
def test_packages_from_elsewhere_are_never_silently_fine(files: dict[str, str], gap: bool) -> None:
    assert bool(look(zipped(files)).facts.dependencies.gaps) is gap


def test_a_database_that_drips_its_answer_is_stopped() -> None:
    class Drip(httpx2.SyncByteStream):
        def __iter__(self) -> Any:
            while True:
                time.sleep(0.05)
                yield b" "

    http = httpx2.Client(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, stream=Drip())))
    package = Package(ecosystem="PyPI", name="six", version="1.0", sources=["uv.lock"])
    check = Osv(http, "https://osv.invalid", "high", seconds=0.5).scan(Dependencies(packages=[package]))
    assert (check.status, "too long" in check.reason) == ("error", True)


# --- the process of its own -------------------------------------------------------------------------------------------


def apart(data: bytes, tmp_path: Any, limits: Limits = LIMITS, **more: Any) -> Any:
    path = tmp_path / "file"
    path.write_bytes(data)
    with open(path, "rb") as file:
        assert file.read(3) == data[:3]  # so that a buffer is in use
        try:
            return inspect_apart(file, "zip", len(data), limits, uuid4(), "ab" * 32, **more)
        finally:
            assert file.read() == data[3:]


def test_the_reader_apart_gives_the_same_answers(tmp_path: Any) -> None:
    data = zipped({**KIT, "kit/t.py": TOKEN})
    here, there = look(data), apart(data, tmp_path)
    same = {"facts": {"artifact_id"}}
    assert there.model_dump(exclude=same) == here.model_dump(exclude=same)
    with pytest.raises(RefusedError) as caught:
        apart(zipped({"../x": "1"}), tmp_path)
    assert caught.value.rule == "path_traversal"
    with pytest.raises(UnsupportedError):
        apart(zipped({"a": "x"}, zipfile.ZIP_LZMA), tmp_path)
    with pytest.raises(TooSlowError):
        apart(data, tmp_path, Limits(expanded_bytes=10**9, entries=100, ratio=200, seconds=-1))


def test_a_reader_that_hangs_is_stopped(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    real = subprocess.run

    def hang(command: list[str], **options: Any) -> Any:
        seen.update(options["env"])
        return real([command[0], "-I", "-c", "import time; time.sleep(60)"], **options)

    monkeypatch.setenv("ARTIFACTS_SERVICE_KEY", "secret")
    monkeypatch.setattr(inspector.subprocess, "run", hang)
    start = time.monotonic()
    with pytest.raises(TooSlowError):
        apart(zipped(KIT), tmp_path, Limits(expanded_bytes=10**9, entries=100, ratio=200, seconds=0.5), grace=0.5)
    assert time.monotonic() - start < 20
    assert set(seen) <= {"SYSTEMROOT"}


@pytest.mark.parametrize("code", ["raise SystemExit(3)", "print('done\\n{}')", "print('nonsense')", ""])
def test_a_reader_that_breaks_is_never_a_result(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    real = subprocess.run
    monkeypatch.setattr(inspector.subprocess, "run", lambda c, **o: real([c[0], "-I", "-c", code], **o))
    with pytest.raises(InspectionError):
        apart(zipped(KIT), tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="Windows has no such limit")
def test_a_reader_that_needs_too_much_memory_is_stopped(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    code = "from artifact_processing import inspector as i; i._limit_resources(9); bytes(2 * i.MEMORY)"
    real = subprocess.run
    monkeypatch.setattr(inspector.subprocess, "run", lambda c, **o: real([c[0], "-I", "-c", code], **o))
    with pytest.raises(InspectionError):
        apart(zipped(KIT), tmp_path)


# --- declared, inferred, verified -------------------------------------------------------------------------------------


def test_only_declared_needs_make_something_incompatible() -> None:
    files = {
        "pyproject.toml": '[project]\nrequires-python = ">=3.11"\n',
        ".python-version": "3.11\n",
        "Dockerfile": "FROM --platform=linux/amd64 python:3.11-slim AS build\nFROM node:20\n",
    }
    needs = read(files, list(files), [])
    assert {(r.name, r.spec, r.evidence) for r in needs.requirements} == {
        ("python", ">=3.11", "declared"), ("python", "3.11", "inferred"), ("node", "20", "inferred"),
    }  # fmt: skip
    answer = evaluate(needs, SystemProfile(runtimes={"python": "3.13", "node": "20"}))
    assert (answer.verdict, answer.basis) == ("unknown", "inferred")
    assert evaluate(needs, SystemProfile(runtimes={"python": "3.11", "node": "20"})).verdict == "likely_compatible"
    assert evaluate(needs, SystemProfile(runtimes={"python": "3.9", "node": "20"})).verdict == "incompatible"
    guessed = read({"Dockerfile": "FROM python:3.11\n"}, ["Dockerfile"], [])
    assert evaluate(guessed, SystemProfile(runtimes={"python": "3.11"})).verdict == "unknown"
