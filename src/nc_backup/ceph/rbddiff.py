"""Reader for the `rbd export-diff` file format (rbd diff v1).

A header line, then tagged records: `f`/`t` (from/to snapshot name), `s` (image
size), `w` (offset, length, data), `z` (offset, length: zeroed), `e` (end).
Integers are little-endian. `read` walks one file without loading its data, so
it doubles as the structure check: a truncated or malformed file raises.
`Indexer` parses the same from the bytes as they stream past, and its result is
kept next to the file as an index (`<file>.idx`); `load` uses that index when it
matches the file, so a large file need not be walked again. `ChainImage` reads a
chain of them as the disk they add up to.

A compressed file holds the same stream as zstd frames of `FRAME` stream bytes
each (the last one the rest), written by `Compressor`: `zstd -dc` gives the
stream back. Its index lists where each frame starts, so a read unpacks only
the frames it touches.

Standard library only: the nbdkit plugin loads this file by path.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import struct
import threading
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from compression import zstd
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

MAGIC = b"rbd diff v1\n"
INDEX_MAGIC = b"ncbackup rbd index v1\n"
_INDEX_EXTENT = struct.Struct("<QQq")  # offset, length, data position or -1
_INDEX_FRAME = struct.Struct("<Q")  # file offset of a zstd frame

FRAME = 1 << 20  # stream bytes per zstd frame
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
# Bound on a stored frame (zstd adds under 1% to data it cannot shrink), so a
# corrupt index can't drive a huge read.
_MAX_STORED = FRAME + (FRAME >> 6)
_CACHED_FRAMES = 32  # unpacked frames a ChainImage keeps

# Bound on a snapshot-name record, so a corrupt length can't drive a huge read.
_MAX_NAME = 4096


class DiffError(ValueError):
    """The file is not a complete, well-formed rbd diff."""


@dataclass(frozen=True)
class Extent:
    offset: int  # position in the image
    length: int
    data: int | None  # position of the bytes in the stream; None = zeroed


@dataclass(frozen=True)
class Diff:
    from_snap: str | None  # None = a full (diff since image creation)
    to_snap: str | None
    size: int  # image size at `to_snap`
    extents: tuple[Extent, ...]
    frames: tuple[int, ...] = ()  # compressed: file offset of each zstd frame

    @property
    def data_bytes(self) -> int:
        return sum(e.length for e in self.extents if e.data is not None)


def _exact(f: BinaryIO, n: int) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise DiffError("truncated record")
    return data


class Compressor:
    """Write a stream to `out` as zstd frames of FRAME bytes, each with a
    checksum and readable by itself. Data is compressed as it comes, not
    gathered into frames first."""

    def __init__(self, out: BinaryIO, level: int) -> None:
        self._out = out
        self._zstd = zstd.ZstdCompressor(
            options={
                zstd.CompressionParameter.compression_level: level,
                zstd.CompressionParameter.checksum_flag: 1,
            }
        )
        self._room = 0  # stream bytes the open frame still takes; 0: none open
        self._frames: list[int] = []

    def write(self, chunk: bytes | memoryview) -> None:
        view = memoryview(chunk)
        while view:
            if not self._room:
                self._frames.append(self._out.tell())
                self._room = FRAME
            n = min(self._room, len(view))
            self._out.write(self._zstd.compress(view[:n]))
            self._room -= n
            view = view[n:]
            if not self._room:
                self._out.write(self._zstd.flush(zstd.ZstdCompressor.FLUSH_FRAME))

    def finish(self) -> tuple[int, ...]:
        """End the open frame; returns the file offset of every frame."""
        if self._room:
            self._out.write(self._zstd.flush(zstd.ZstdCompressor.FLUSH_FRAME))
            self._room = 0
        return tuple(self._frames)


def _unpack(stored: bytes) -> tuple[bytes, int]:
    """The first zstd frame of `stored`: its stream bytes and its stored length."""
    unpacker = zstd.ZstdDecompressor()
    try:
        data = unpacker.decompress(stored, max_length=FRAME + 1)
    except zstd.ZstdError as exc:
        raise DiffError(f"damaged zstd frame: {exc}") from exc
    if not unpacker.eof:
        raise DiffError("truncated or oversized zstd frame")
    return data, len(stored) - len(unpacker.unused_data)


def is_compressed(f: BinaryIO) -> bool:
    """Whether the open diff file is a compressed one. Leaves its offset alone:
    a process handed the file reads from there."""
    return os.pread(f.fileno(), len(_ZSTD_MAGIC), 0) == _ZSTD_MAGIC


def stream(f: BinaryIO, frames: list[int] | None = None) -> Iterator[bytes]:
    """The stream held by the diff file open at its start, in pieces of up to
    FRAME bytes, unpacked when the file is compressed; `frames` then collects
    each frame's file offset."""
    if not is_compressed(f):
        while chunk := f.read(FRAME):
            yield chunk
        return
    stored, position, full = b"", 0, True
    while True:
        stored += f.read(_MAX_STORED - len(stored))
        if not stored:
            return
        if not full:
            raise DiffError("a zstd frame of the wrong size")
        data, used = _unpack(stored)
        full = len(data) == FRAME
        if frames is not None:
            frames.append(position)
        position += used
        stored = stored[used:]
        yield data


def read(path: Path | str, *, header_only: bool = False) -> Diff:
    """Parse one diff file; raises DiffError unless it is complete and valid.
    `header_only` stops at the first extent: snapshot names and image size
    without a walk of the file, no structure check and no extents. A
    compressed file is unpacked as far as it is read."""
    names: dict[bytes, str] = {}
    size: int | None = None
    extents: list[Extent] = []
    with open(path, "rb") as f:
        if is_compressed(f):
            indexer, frames = Indexer(), []
            for chunk in stream(f, frames):
                indexer.feed(chunk)
                if header_only:
                    return indexer.header()
            return indexer.finish(frames)
        end = os.fstat(f.fileno()).st_size
        if f.read(len(MAGIC)) != MAGIC:
            raise DiffError("not an rbd diff v1 file")
        while (tag := f.read(1)) != b"e":
            if tag in (b"f", b"t"):
                (n,) = struct.unpack("<I", _exact(f, 4))
                if n > _MAX_NAME:
                    raise DiffError("snapshot name too long")
                names[tag] = _exact(f, n).decode("utf-8", errors="replace")
            elif tag == b"s":
                (size,) = struct.unpack("<Q", _exact(f, 8))
            elif header_only:
                break
            elif tag in (b"w", b"z"):
                offset, length = struct.unpack("<QQ", _exact(f, 16))
                position = None
                if tag == b"w":
                    position = f.tell()
                    if position + length > end:
                        raise DiffError("truncated data")
                    f.seek(length, os.SEEK_CUR)
                extents.append(Extent(offset, length, position))
            elif not tag:
                raise DiffError("no end record (truncated)")
            else:
                raise DiffError(f"unknown record {tag!r} at offset {f.tell() - 1}")
        else:
            if f.read(1):
                raise DiffError("data after the end record")
    if size is None:
        raise DiffError("no image size record")
    if any(e.offset + e.length > size for e in extents):
        raise DiffError("extent beyond the image size")
    return Diff(names.get(b"f"), names.get(b"t"), size, tuple(extents))


class Indexer:
    """Parse a diff from its bytes as they are written (`feed`), so the stream a
    backup saves is indexed without reading the file back. `finish` checks it
    ended like `read` does and returns the same Diff."""

    def __init__(self) -> None:
        self._pending = bytearray()  # bytes not parsed yet
        self._pos = 0  # file offset of _pending[0]
        self._skip = 0  # data bytes of the current write still to pass
        self._started = False
        self._ended = False
        self._names: dict[bytes, str] = {}
        self._size: int | None = None
        self._extents: list[Extent] = []

    def feed(self, chunk: bytes) -> None:
        view = memoryview(chunk)
        if self._skip:
            n = min(self._skip, len(view))
            self._skip -= n
            self._pos += n
            view = view[n:]
        if len(view):
            if self._ended:
                raise DiffError("data after the end record")
            self._pending += view
            self._parse()

    def _take(self, n: int) -> None:
        del self._pending[:n]
        self._pos += n

    def _parse(self) -> None:
        p = self._pending
        while p:
            if not self._started:
                if len(p) < len(MAGIC):
                    return
                if p[: len(MAGIC)] != MAGIC:
                    raise DiffError("not an rbd diff v1 file")
                self._take(len(MAGIC))
                self._started = True
                continue
            if self._ended:
                raise DiffError("data after the end record")
            tag = bytes(p[:1])
            if tag in (b"f", b"t"):
                if len(p) < 5:
                    return
                (n,) = struct.unpack_from("<I", p, 1)
                if n > _MAX_NAME:
                    raise DiffError("snapshot name too long")
                if len(p) < 5 + n:
                    return
                self._names[tag] = bytes(p[5 : 5 + n]).decode("utf-8", "replace")
                self._take(5 + n)
            elif tag == b"s":
                if len(p) < 9:
                    return
                (self._size,) = struct.unpack_from("<Q", p, 1)
                self._take(9)
            elif tag in (b"w", b"z"):
                if len(p) < 17:
                    return
                offset, length = struct.unpack_from("<QQ", p, 1)
                self._take(17)
                position = None
                if tag == b"w":
                    position = self._pos
                    n = min(length, len(p))
                    self._take(n)
                    self._skip = length - n
                self._extents.append(Extent(offset, length, position))
            elif tag == b"e":
                self._take(1)
                self._ended = True
            else:
                raise DiffError(f"unknown record {tag!r} at offset {self._pos}")

    def header(self) -> Diff:
        """Snapshot names and image size as parsed so far, without extents."""
        if self._size is None:
            raise DiffError("no image size record")
        return Diff(self._names.get(b"f"), self._names.get(b"t"), self._size, ())

    def finish(self, frames: Sequence[int] = ()) -> Diff:
        """The Diff of the stream fed, stored in zstd frames at `frames`."""
        if not self._ended:
            raise DiffError("no end record (truncated)")
        if self._size is None:
            raise DiffError("no image size record")
        if any(e.offset + e.length > self._size for e in self._extents):
            raise DiffError("extent beyond the image size")
        return Diff(
            self._names.get(b"f"),
            self._names.get(b"t"),
            self._size,
            tuple(self._extents),
            tuple(frames),
        )


def index_path(path: Path | str) -> Path:
    return Path(f"{path}.idx")


def write_index(target: Path | str, diff: Diff, file_size: int) -> None:
    """Write `diff`, parsed from a diff file of `file_size` bytes, to `target`."""
    pack = _INDEX_EXTENT.pack
    body = b"".join(
        pack(e.offset, e.length, -1 if e.data is None else e.data) for e in diff.extents
    ) + b"".join(map(_INDEX_FRAME.pack, diff.frames))
    head = {
        "file_size": file_size,
        "size": diff.size,
        "from_snap": diff.from_snap,
        "to_snap": diff.to_snap,
        "extents": len(diff.extents),
        "frames": len(diff.frames),
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    with open(target, "wb") as f:
        f.write(INDEX_MAGIC + json.dumps(head).encode() + b"\n" + body)


def read_index(path: Path | str) -> Diff:
    """The Diff of diff file `path` from its index; DiffError unless the index
    is well-formed, matches its checksum, belongs to a file of `path`'s size
    and stays inside it."""
    file_size = os.stat(path).st_size
    try:
        with open(index_path(path), "rb") as f:
            if f.readline(len(INDEX_MAGIC)) != INDEX_MAGIC:
                raise DiffError("not an rbd index")
            head = json.loads(f.readline(1 << 16))
            body = f.read()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DiffError(f"unreadable index header: {exc}") from exc
    if not isinstance(head, dict):
        raise DiffError("unreadable index header")
    size, count = head.get("size"), head.get("extents")
    frame_count = head.get("frames", 0)
    names = head.get("from_snap"), head.get("to_snap")
    if head.get("file_size") != file_size:
        raise DiffError("the index belongs to another file")
    if not all(isinstance(v, int) and v >= 0 for v in (size, count, frame_count)):
        raise DiffError("bad index header")
    if not all(
        n is None or (isinstance(n, str) and len(n) <= _MAX_NAME) for n in names
    ):
        raise DiffError("bad snapshot name in the index")
    split = count * _INDEX_EXTENT.size
    if len(body) != split + frame_count * _INDEX_FRAME.size:
        raise DiffError("index length does not match its extent and frame counts")
    if head.get("sha256") != hashlib.sha256(body).hexdigest():
        raise DiffError("index checksum mismatch")
    frames = tuple(f for (f,) in _INDEX_FRAME.iter_unpack(body[split:]))
    # Each frame ends where the next starts, the last at the end of the file.
    ends = (*frames[1:], file_size)
    if frames and not (
        frames[0] == 0
        and all(0 < e - s <= _MAX_STORED for s, e in zip(frames, ends, strict=True))
    ):
        raise DiffError("bad frame offsets in the index")
    stream_size = len(frames) * FRAME if frames else file_size
    extents = []
    for offset, length, data in _INDEX_EXTENT.iter_unpack(body[:split]):
        if offset + length > size:
            raise DiffError("extent beyond the image size")
        if data != -1 and not (len(MAGIC) <= data and data + length <= stream_size):
            raise DiffError("extent outside the diff file")
        extents.append(Extent(offset, length, None if data == -1 else data))
    return Diff(names[0], names[1], size, tuple(extents), frames)


def load(path: Path | str) -> Diff:
    """The Diff of `path`: from its index when that is sound, else by `read`."""
    try:
        return read_index(path)
    except Exception:  # any damage to the index: the file itself still serves
        return read(path)


class ChainImage:
    """One disk as of the newest of its diff files (the full first). A read
    resolves every byte to the latest write or zero record that covers it; no
    data is copied up front."""

    def __init__(self, paths: Sequence[Path | str]) -> None:
        self.size = 0
        # Per file, oldest first: (fd, extent start offsets, extents by offset,
        # the bounds of its zstd frames or () for a file stored as it is).
        self._layers: list[tuple[int, list[int], list[Extent], tuple[int, ...]]] = []
        # Unpacked frames by (fd, frame number), least recently used first.
        self._frames: OrderedDict[tuple[int, int], bytes] = OrderedDict()
        self._lock = threading.Lock()  # nbdkit reads in parallel
        for path in paths:
            diff = load(path)
            extents = sorted(diff.extents, key=lambda e: e.offset)
            if diff.size < self.size:  # shrunk: what lay beyond is gone
                extents.append(Extent(diff.size, self.size - diff.size, None))
            fd = os.open(path, os.O_RDONLY)
            bounds = (*diff.frames, os.fstat(fd).st_size) if diff.frames else ()
            self._layers.append((fd, [e.offset for e in extents], extents, bounds))
            self.size = diff.size

    def pread(self, offset: int, length: int) -> bytes:
        end = min(offset + length, self.size)
        buf = bytearray(max(0, end - offset))
        for fd, starts, extents, bounds in self._layers:
            i = max(bisect.bisect_right(starts, offset) - 1, 0)
            while i < len(extents) and extents[i].offset < end:
                extent = extents[i]
                i += 1
                lo = max(extent.offset, offset)
                hi = min(extent.offset + extent.length, end)
                if lo >= hi:
                    continue
                data = bytes(hi - lo)
                if extent.data is not None:
                    at = extent.data + lo - extent.offset
                    if bounds:
                        data = self._unpacked(fd, bounds, at, hi - lo)
                    else:
                        data = os.pread(fd, hi - lo, at)
                    if len(data) != hi - lo:
                        raise DiffError("short read from a diff file")
                buf[lo - offset : hi - offset] = data
        return bytes(buf)

    def _unpacked(self, fd: int, bounds: tuple[int, ...], at: int, n: int) -> bytes:
        """`n` bytes at `at` of a compressed file's stream."""
        out = bytearray()
        while len(out) < n:
            number, skip = divmod(at + len(out), FRAME)
            piece = self._frame(fd, bounds, number)[skip : skip + n - len(out)]
            if not piece:
                break
            out += piece
        return bytes(out)

    def _frame(self, fd: int, bounds: tuple[int, ...], number: int) -> bytes:
        if number >= len(bounds) - 1:
            return b""
        with self._lock:
            data = self._frames.get((fd, number))
            if data is not None:
                self._frames.move_to_end((fd, number))
                return data
        start, end = bounds[number], bounds[number + 1]
        data, _ = _unpack(os.pread(fd, end - start, start))
        with self._lock:
            self._frames[fd, number] = data
            while len(self._frames) > _CACHED_FRAMES:
                self._frames.popitem(last=False)
        return data

    def close(self) -> None:
        for fd, *_ in self._layers:
            os.close(fd)
        self._layers = []
        self._frames.clear()
