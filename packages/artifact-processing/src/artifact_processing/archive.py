"""Reads an archive from a stranger. Nothing is ever unpacked to disk, and nothing in it is run.

Members are read one after the other, in pieces, within limits for number, size, ratio and time. What an unpacker could
be tricked with is refused: paths that leave the folder, links that point outside, devices, two files with one name, and
data that some programs would see and others not. A refusal is a finding about the file, not an error of ours.

Tar headers are read here and not by `tarfile`, because that one loads extended headers of any size into memory. Zip
content is unpacked here and not by `zipfile`, because that one stops at the size the archive claims and says nothing
when there is more.
"""

import gzip
import re
import stat
import struct
import tarfile
import time
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import IO, Literal, cast

Format = Literal["zip", "tar", "tar.gz"]
Kind = Literal["file", "folder", "link"]

PIECE = 256 * 1024
MAX_PATH = 1000
MAX_DEPTH = 50
MAX_TAR_HEADER = 256 * 1024
BYTES_PER_ZIP_ENTRY = 400  # in the directory at the end of a zip: 46, the path and extra fields
SMALL = 10 * 1024 * 1024  # below this, no ratio is suspicious

# Marks that change the direction of writing make "exe.txt" out of "txt.exe". Others cannot be seen at all.
_MISLEADING = re.compile("[\u200b\u200e\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff]")
_EXTENSIONS: dict[Format, tuple[str, ...]] = {"zip": (".zip",), "tar.gz": (".tar.gz", ".tgz"), "tar": (".tar",)}


class RefusedError(Exception):
    """The archive is broken or dangerous. The message is ours and quotes nothing from it."""

    def __init__(self, rule: str, message: str, subject: str = "") -> None:
        super().__init__(rule)
        self.rule, self.message, self.subject = rule, message, subject


class UnsupportedError(Exception):
    """The archive may be fine, but we cannot look inside."""


class TooSlowError(Exception):
    """The time for reading is over."""


@dataclass(frozen=True)
class Limits:
    expanded_bytes: int
    entries: int
    ratio: int
    seconds: float


@dataclass(frozen=True)
class Entry:
    path: str
    kind: Kind
    size: int = 0
    executable: bool = False


@dataclass
class _Budget:
    limits: Limits
    packed: int
    spent: int = 0
    entries: int = 0
    deadline: float = field(init=False)

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.limits.seconds

    def spend(self, count: int) -> None:
        self.spent += count
        if self.spent > self.limits.expanded_bytes:
            raise RefusedError("too_large_unpacked", f"It unpacks to more than {self.limits.expanded_bytes} bytes.")
        if self.spent > SMALL and self.spent > self.packed * self.limits.ratio:
            raise RefusedError("decompression_bomb", f"It unpacks to more than {self.limits.ratio} times its size.")
        self.check_time()

    def entry(self) -> None:
        self.entries += 1
        if self.entries > self.limits.entries:
            raise RefusedError("too_many_files", f"It has more than {self.limits.entries} files and folders.")
        self.check_time()

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise TooSlowError


def detect(head: bytes) -> Format | None:
    """The format by its content. The name of a file proves nothing."""
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(b"\x1f\x8b\x08"):
        return "tar.gz"
    if head[257:262] == b"ustar":
        return "tar"
    return None


def format_of_name(filename: str) -> Format | None:
    lower = filename.lower()
    return next((form for form, endings in _EXTENSIONS.items() if lower.endswith(endings)), None)


# --- paths ------------------------------------------------------------------------------------------------------------


class _Tree:
    """Every path so far. An entry must not go through a link or replace something that was already read."""

    def __init__(self, count: Callable[[], None]) -> None:
        self._count = count
        self.kinds: dict[str, Kind] = {}
        self.folded: dict[str, str] = {}
        self.collisions: list[str] = []

    def clean(self, name: str) -> str:
        if "\x00" in name or any(unicodedata.category(c) == "Cc" for c in name):
            raise RefusedError("control_characters", "A path contains control characters.")
        if _MISLEADING.search(name):
            raise RefusedError("misleading_name", "A path contains characters that hide its real name.")
        if "\\" in name:
            raise RefusedError("unsafe_path", "A path contains a backslash, which some systems read as a folder.")
        if name.startswith("/") or re.match(r"[A-Za-z]:", name):
            raise RefusedError("unsafe_path", "A path is absolute, so it would be written outside the folder.")
        parts = [part for part in name.split("/") if part not in ("", ".")]
        # Windows drops dots and spaces at the end of a name, so ".. " and "..." could lead out as well.
        if any(not part.rstrip(". ") for part in parts):
            raise RefusedError("path_traversal", "A path leads out of the folder that it is unpacked to.")
        path = "/".join(parts)
        if len(path) > MAX_PATH or len(parts) > MAX_DEPTH:
            raise RefusedError("unsafe_path", "A path is too long or too deep.")
        return path

    def add(self, path: str, kind: Kind) -> None:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent not in self.kinds:
                self._count()  # a long path makes many folders, and each one needs memory
                self._new(parent, "folder")
            elif self.kinds[parent] != "folder":
                raise RefusedError("path_through_link", "A path leads through a link or a file.", path)
        known = self.kinds.get(path)
        if known and not (known == kind == "folder"):
            raise RefusedError(
                "duplicate_path", "Two entries have the same path, so programs see different files.", path
            )
        if not known:
            self._new(path, kind)

    def _new(self, path: str, kind: Kind) -> None:
        self.kinds[path] = kind
        parts = (part.rstrip(". ") for part in unicodedata.normalize("NFC", path).casefold().split("/"))
        other = self.folded.setdefault("/".join(parts), path)
        if other != path:
            if "link" in (kind, self.kinds[other]):
                # There, "A" is a link and "a/b" goes through it. Then its dots lead further up than we counted.
                raise RefusedError("path_through_link", "On Windows and macOS, a path leads through a link.", path)
            self.collisions.append(path)

    def check_link(self, path: str, target: str) -> None:
        """Dots may only come first. Later ones could follow another link to somewhere else."""
        parts = [part for part in target.split("/") if part not in ("", ".")]
        up = 0
        while up < len(parts) and parts[up] == "..":
            up += 1
        outside = target.startswith("/") or "\\" in target or "\x00" in target or re.match(r"[A-Za-z]:", target)
        if outside or not target or ".." in parts[up:] or up > path.count("/"):
            raise RefusedError("link_outside", "A link points outside the archive.", path)


# --- reading ----------------------------------------------------------------------------------------------------------


Pieces = Iterator[bytes]
# ValueError: numbers and names that cannot be right, for example a name that is not UTF-8.
_DAMAGE = (
    zipfile.BadZipFile, zlib.error, gzip.BadGzipFile, tarfile.HeaderError, EOFError, struct.error, ValueError,
)  # fmt: skip


@contextmanager
def _damage() -> Iterator[None]:
    """Around everything that reads. Content is read by the caller, outside of `walk`, so it needs its own."""
    try:
        yield
    except NotImplementedError:
        raise UnsupportedError("The archive needs a newer program.") from None
    except _DAMAGE as exc:
        raise RefusedError("malformed", f"The archive is damaged ({type(exc).__name__}).") from exc


class _Timed:
    """For `gzip`, which reads headers and empty parts without ever giving something back."""

    def __init__(self, file: IO[bytes], budget: _Budget) -> None:
        self._file, self._budget = file, budget

    def read(self, count: int = -1) -> bytes:
        self._budget.check_time()
        return self._file.read(count)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._file.seek(offset, whence)


class Archive:
    """`walk` gives each entry and its content. `collisions` is complete after the walk."""

    def __init__(self, file: IO[bytes], form: Format, size: int, limits: Limits) -> None:
        self._file, self._form = file, form
        self._budget = _Budget(limits, max(size, 1))
        self._tree = _Tree(self._budget.entry)

    @property
    def collisions(self) -> list[str]:
        """Paths that are the same file on Windows and macOS."""
        return self._tree.collisions

    @property
    def expanded_bytes(self) -> int:
        return self._budget.spent

    def walk(self) -> Iterator[tuple[Entry, Pieces]]:
        self._file.seek(0)
        with _damage():
            yield from self._zip() if self._form == "zip" else self._tar()

    # --- zip ---

    def _zip(self) -> Iterator[tuple[Entry, Pieces]]:
        count = self._check_directory()
        with zipfile.ZipFile(self._file) as source:
            infos = source.infolist()
            if len(infos) != count:
                raise RefusedError("hidden_data", "The archive says that it has another number of files.")
            starts = self._check_layout(infos, source.start_dir)
            for info in infos:
                self._budget.entry()
                # `filename` stops at a NUL and depends on the system this runs on.
                path = self._tree.clean(info.orig_filename)
                if info.filename != info.orig_filename:
                    raise RefusedError("hidden_data", "A file has two names, so programs see different files.")
                if info.flag_bits & 0x1:
                    raise UnsupportedError("The archive is encrypted.")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise UnsupportedError("The archive uses a compression that is not supported.")
                # Also when the archive says that it was made on Windows: some programs look at the mode all the same.
                mode = info.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                    raise RefusedError("special_file", "The archive contains a device or a pipe.", path)
                named, marked = (
                    info.orig_filename.endswith("/"),
                    kind == stat.S_IFDIR or bool(info.external_attr & 0x10),
                )
                if named or marked:
                    if info.file_size or info.compress_size > 2 or kind not in (0, stat.S_IFDIR):  # 2: deflated nothing
                        raise RefusedError("hidden_data", "A folder has content.", path)
                    if path:
                        self._tree.add(path, "folder")
                        yield Entry(path, "folder"), iter(())
                    continue
                if not path:
                    raise RefusedError("unsafe_path", "A file has no name.")
                pieces = _careful(self._unzipped(info, starts[info.header_offset]))
                if kind == stat.S_IFLNK:
                    if info.file_size > MAX_PATH:
                        raise RefusedError("malformed", "The target of a link is too long.", path)
                    self._link(path, _text(b"".join(pieces)))
                    yield Entry(path, "link"), iter(())
                    continue
                self._tree.add(path, "file")
                yield Entry(path, "file", info.file_size, bool(mode & 0o111)), pieces
                for _ in pieces:  # the checksum is compared at the end, so everything is read
                    pass

    def _check_directory(self) -> int:
        """Before `zipfile` loads the directory: is it the only one that a program can find, and how large is it?

        Returns how many files it says it has.
        """
        size = self._file.seek(0, 2)
        self._file.seek(max(0, size - 65_557))
        tail = self._file.read()
        at = len(tail) - 22
        if at < 0 or tail[at : at + 4] != b"PK\x05\x06" or tail[-2:] != b"\x00\x00":
            at = tail.rfind(b"PK\x05\x06")
        if at < 0 or len(tail) - at < 22:
            raise RefusedError("malformed", "The archive has no directory, so it is probably cut off.")
        disk, first, here, count, length, start, comment = struct.unpack("<HHHHLLH", tail[at + 4 : at + 22])
        if count == 0xFFFF or 0xFFFFFFFF in (length, start):
            raise UnsupportedError("The archive uses zip64.")
        # Where a program looks for the end differs, so the end must be the same for all of them.
        exact = start + length == size - len(tail) + at and at + 22 + comment == len(tail)
        if not exact or (disk, first, here) != (0, 0, count) or tail[max(0, at - 20) : at].startswith(b"PK\x06\x07"):
            raise RefusedError("hidden_data", "The end of the archive can be read in different ways.")
        if count > self._budget.limits.entries:
            raise RefusedError("too_many_files", f"It has more than {self._budget.limits.entries} files and folders.")
        if length > max(1000, self._budget.limits.entries) * BYTES_PER_ZIP_ENTRY:
            raise RefusedError("too_many_files", "The directory of the archive is too large.")
        self._file.seek(0)
        return int(count)

    def _check_layout(self, infos: list[zipfile.ZipInfo], directory: int) -> dict[int, int]:
        """Every byte belongs to a listed file. Otherwise a program that reads from the start sees something else.

        Returns where the content of each file starts, by the place of its header.
        """
        position, starts = 0, {}
        ordered = sorted(infos, key=lambda i: i.header_offset)
        for info, following in zip(ordered, [i.header_offset for i in ordered[1:]] + [directory], strict=True):
            if info.header_offset != position:
                raise RefusedError("hidden_data", "The archive contains data that its directory does not list.")
            self._file.seek(info.header_offset)
            header = self._file.read(30)
            if len(header) < 30 or header[:4] != b"PK\x03\x04":
                raise RefusedError("malformed", "The directory of the archive is wrong.")
            flags, method = struct.unpack("<HH", header[6:10])
            crc, packed, size, name, extra = struct.unpack("<LLLHH", header[14:30])
            known = info.orig_filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")
            same = (flags, method, self._file.read(name)) == (info.flag_bits, info.compress_type, known)
            truth = (info.CRC, info.compress_size, info.file_size)
            # With flag 3, checksum and sizes can stand after the content instead.
            later = bool(flags & 0x8) and (crc, packed, size) == (0, 0, 0)
            if not same or not (later or (crc, packed, size) == truth) or _has_other_name(self._file.read(extra)):
                raise RefusedError("hidden_data", "The archive describes a file in two different ways.")
            starts[info.header_offset] = info.header_offset + 30 + name + extra
            end = starts[info.header_offset] + info.compress_size
            self._file.seek(end)
            between = self._file.read(following - end) if 0 <= following - end <= 24 else b"?"
            forms = [struct.pack(sizes, *truth) for sizes in ("<LLL", "<LQQ")]
            if between not in ([*forms, *(b"PK\x07\x08" + f for f in forms)] if flags & 0x8 else [b""]):
                raise RefusedError("hidden_data", "The archive contains data that its directory does not list.")
            position = following
        if not ordered and directory:
            raise RefusedError("hidden_data", "The archive contains data that its directory does not list.")
        return starts

    def _unzipped(self, info: zipfile.ZipInfo, start: int) -> Pieces:
        """The content, which must have exactly the size and checksum that the directory names."""
        position, left, size, crc = start, info.compress_size, 0, 0
        unpack = None if info.compress_type == zipfile.ZIP_STORED else zlib.decompressobj(-zlib.MAX_WBITS)
        waiting = b""
        while True:
            if not waiting and left:
                self._file.seek(position)
                waiting = self._file.read(min(PIECE, left))
                if not waiting:
                    raise EOFError
                position, left = position + len(waiting), left - len(waiting)
            if unpack is None:
                piece, waiting = waiting, b""
            else:
                piece = unpack.decompress(waiting, PIECE)
                waiting = unpack.unconsumed_tail
                if unpack.eof and (waiting or unpack.unused_data or left):
                    raise RefusedError("hidden_data", "The archive contains data after the end of a file.")
                if not piece and not waiting and not left and not unpack.eof:
                    raise EOFError
            if piece:
                size, crc = size + len(piece), zlib.crc32(piece, crc)
                self._budget.spend(len(piece))
                if size > info.file_size:
                    raise RefusedError("hidden_data", "A file is larger than the archive says.")
                yield piece
            elif not waiting and not left:
                break
        if (size, crc) != (info.file_size, info.CRC):
            raise RefusedError("malformed", "A file does not have the size or checksum that the archive says.")

    # --- tar ---

    def _tar(self) -> Iterator[tuple[Entry, Pieces]]:
        if self._form == "tar":
            yield from self._tar_entries(self._file.read)
            return
        with gzip.GzipFile(fileobj=cast(IO[bytes], _Timed(self._file, self._budget))) as source:
            yield from self._tar_entries(source.read)

    def _tar_entries(self, read: Callable[[int], bytes]) -> Iterator[tuple[Entry, Pieces]]:
        long_name = long_target = None
        while True:
            block = _exactly(read, 512, or_end=True)
            if not block:
                return
            if not any(block):
                self._only_zeros(read)
                return
            self._budget.spend(512)
            self._budget.entry()
            magic, prefix = block[257:263], block[345:500]
            if magic not in (b"ustar\0", b"ustar "):
                raise RefusedError("malformed", "A header of the archive is not readable.")
            if magic == b"ustar " and any(prefix):
                # GNU tar keeps times here, and Python reads it as the start of the path.
                raise UnsupportedError("The archive uses an extension of tar that is not supported.")
            header = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
            if header.size < 0:
                raise RefusedError("malformed", "A size is negative.")
            padding = -header.size % 512
            if header.type in (b"x", b"g", b"L", b"K", b"X"):
                if header.size > MAX_TAR_HEADER:
                    raise RefusedError("malformed", "A header of the archive is too large.")
                self._budget.spend(header.size + padding)
                content = _exactly(read, header.size + padding)[: header.size]
                if header.type == b"L":
                    long_name = _only(long_name, _text(content.rstrip(b"\0")))
                elif header.type == b"K":
                    long_target = _only(long_target, _text(content.rstrip(b"\0")))
                else:
                    records = _pax(content)
                    if header.type == b"g" and {"path", "linkpath"} & records.keys():
                        raise RefusedError("malformed", "One name is given to all files.")
                    long_name = _only(long_name, records.get("path"))
                    long_target = _only(long_target, records.get("linkpath"))
                continue
            name = long_name if long_name is not None else _printable(header.name)
            path = self._tree.clean(name)
            target = long_target if long_target is not None else _printable(header.linkname)
            long_name = long_target = None
            if header.isreg() and header.type != tarfile.GNUTYPE_SPARSE:
                if not path or name.endswith("/"):
                    raise RefusedError("unsafe_path", "A file has no name, or the name of a folder.")
                self._tree.add(path, "file")
                pieces = _careful(self._pieces(read, header.size))
                yield Entry(path, "file", header.size, bool(header.mode & 0o111)), pieces
                for _ in pieces:
                    pass
                _exactly(read, padding)
                self._budget.spend(padding)
                continue
            if header.size:
                raise RefusedError("malformed", "An entry that is not a file has content.", path)
            if header.isdir():
                if path:
                    self._tree.add(path, "folder")
                    yield Entry(path, "folder"), iter(())
            elif header.issym():
                self._link(path, target)
                yield Entry(path, "link"), iter(())
            elif header.islnk():
                if self._tree.kinds.get(self._tree.clean(target)) != "file":
                    raise RefusedError("link_outside", "A link points to something that is not in the archive.", path)
                self._tree.add(path, "link")
                yield Entry(path, "link"), iter(())
            else:
                raise RefusedError("special_file", "The archive contains a device, a pipe or a sparse file.", path)

    def _only_zeros(self, read: Callable[[int], bytes]) -> None:
        """Some programs go on reading after the end mark, so nothing may be there."""
        while piece := read(PIECE):
            self._budget.spend(len(piece))
            if any(piece):
                raise RefusedError("hidden_data", "The archive contains data after its end.")

    # --- both ---

    def _link(self, path: str, target: str) -> None:
        if not path:
            raise RefusedError("unsafe_path", "A link has no name.")
        self._tree.check_link(path, target)
        self._tree.add(path, "link")

    def _pieces(self, read: Callable[[int], bytes], size: int) -> Pieces:
        left = size
        while left:
            piece = read(min(PIECE, left))
            if not piece:
                raise EOFError
            left -= len(piece)
            self._budget.spend(len(piece))
            yield piece


def _careful(pieces: Pieces) -> Pieces:
    with _damage():
        yield from pieces


def _exactly(read: Callable[[int], bytes], count: int, *, or_end: bool = False) -> bytes:
    data = b""
    while len(data) < count:
        piece = read(count - len(data))
        if not piece:
            if or_end and not data:
                return b""
            raise EOFError
        data += piece
    return data


def _only(known: str | None, new: str | None) -> str | None:
    if known is not None and new is not None and known != new:
        raise RefusedError("hidden_data", "A file has two names, so programs see different files.")
    return known if new is None else new


def _has_other_name(extra: bytes) -> bool:
    """Whether the header in front of a file has a second name for it, which only some programs read."""
    while len(extra) >= 4:
        kind, length = struct.unpack("<HH", extra[:4])
        if kind == 0x7075:
            return True
        extra = extra[4 + length :]
    return False


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def _printable(name: str) -> str:
    """Names that are not UTF-8 cannot be stored, so the unreadable part is replaced."""
    return _text(name.encode("utf-8", "surrogateescape"))


def _pax(content: bytes) -> dict[str, str]:
    """Records of the form "27 path=some/file\\n", where the number counts the whole record."""
    records: dict[str, str] = {}
    while content:
        length_text, _, _ = content[:20].partition(b" ")
        if not length_text.isdigit():
            raise RefusedError("malformed", "A header of the archive is not readable.")
        length = int(length_text)
        record = content[len(length_text) + 1 : length]
        key, separator, value = record.rstrip(b"\n").partition(b"=")
        if length <= len(length_text) + 1 or length > len(content) or not separator or not record.endswith(b"\n"):
            raise RefusedError("malformed", "A header of the archive is not readable.")
        name = _text(key)
        if name == "size" or name.startswith("GNU.sparse"):
            # It would change where the next file begins. Only files over 8 GB need it.
            raise UnsupportedError("The archive uses an extension of tar that is not supported.")
        if name in records:
            raise RefusedError("hidden_data", "A file has two names, so programs see different files.")
        records[name] = _text(value)
        content = content[length:]
    return records
