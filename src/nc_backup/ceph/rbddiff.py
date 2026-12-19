"""Reader for the `rbd export-diff` file format (rbd diff v1).

A header line, then tagged records: `f`/`t` (from/to snapshot name), `s` (image
size), `w` (offset, length, data), `z` (offset, length: zeroed), `e` (end).
Integers are little-endian. `read` walks one file without loading its data, so
it doubles as the structure check: a truncated or malformed file raises.
`Indexer` parses the same from the bytes as they stream past, and its result is
kept next to the file as an index (`<file>.idx`); `load` uses that index when it
matches the file, so a large file need not be walked again. `ChainImage` reads a
chain of them as the disk they add up to.

A compressed file holds the same stream as zstd frames of equal size (the last
one the rest), written by `Compressor` at `FRAME` stream bytes: `zstd -dc` gives
the stream back. Its index records the frame size and where each frame starts,
so a read unpacks only the frames it touches. A v1 index describes frames of
1 MiB.

Standard library only: the nbdkit plugin loads this file by path.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import json
import os
import struct
import sys
import threading
from array import array
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from compression import zstd
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

MAGIC = b"rbd diff v1\n"
INDEX_MAGIC = b"ncbackup rbd index v2\n"
_INDEX_V1 = b"ncbackup rbd index v1\n"  # no frame size: frames of 1 MiB
_INDEX_EXTENT = struct.Struct("<QQq")  # offset, length, data position or -1
_INDEX_FRAME = struct.Struct("<Q")  # file offset of a zstd frame

# Stream bytes per zstd frame written. A random read unpacks a whole frame:
# 128 KiB serves random reads about 3x faster than 1 MiB, for files about 7%
# bigger.
FRAME = 128 << 10
_MAX_FRAME = 1 << 20  # largest frame read
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_CHUNK = 1 << 20  # read size for a file stored as it is
_CACHE_BYTES = 64 << 20  # unpacked frames a ChainImage keeps
_ZEROS = memoryview(bytes(1 << 20))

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
    # Compressed: file offset of each zstd frame, and stream bytes per frame
    # (1 MiB when there is only one). Else empty and 0.
    frames: array[int] = field(default_factory=lambda: array("Q"))
    frame: int = 0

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


def _stored_most(frame: int) -> int:
    """Bound on a stored frame of `frame` stream bytes (zstd adds under 1% to
    data it cannot shrink), so a corrupt file or index can't drive a huge read."""
    return frame + (frame >> 6) + 64


def _unpack(stored: bytes, most: int) -> tuple[bytes, int]:
    """The first zstd frame of `stored`, of at most `most` stream bytes: its
    stream bytes and its stored length."""
    unpacker = zstd.ZstdDecompressor()
    try:
        data = unpacker.decompress(stored, max_length=most + 1)
    except zstd.ZstdError as exc:
        raise DiffError(f"damaged zstd frame: {exc}") from exc
    if not unpacker.eof:
        raise DiffError("truncated or oversized zstd frame")
    if not data:
        raise DiffError("empty zstd frame")
    return data, len(stored) - len(unpacker.unused_data)


def is_compressed(f: BinaryIO) -> bool:
    """Whether the open diff file is a compressed one. Leaves its offset alone:
    a process handed the file reads from there."""
    return os.pread(f.fileno(), len(_ZSTD_MAGIC), 0) == _ZSTD_MAGIC


def stream(f: BinaryIO, frames: list[int] | None = None) -> Iterator[bytes]:
    """The stream held by the diff file open at its start, in pieces: one per
    frame when the file is compressed, and `frames` then collects each frame's
    file offset. The first frame gives the frame size; only the last may be
    shorter."""
    if not is_compressed(f):
        while chunk := f.read(_CHUNK):
            yield chunk
        return
    stored, position, frame, ended = b"", 0, 0, False
    while True:
        most = frame or _MAX_FRAME
        stored += f.read(max(_stored_most(most) - len(stored), 0))
        if not stored:
            return
        if ended:
            raise DiffError("a zstd frame of the wrong size")
        data, used = _unpack(stored, most)
        frame = frame or len(data)
        ended = len(data) < frame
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
            indexer, frames, frame = Indexer(), [], 0
            for chunk in stream(f, frames):
                frame = frame or len(chunk)
                indexer.feed(chunk)
                if header_only:
                    return indexer.header()
            return indexer.finish(frames, frame)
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

    def finish(self, frames: Sequence[int] = (), frame: int = 0) -> Diff:
        """The Diff of the stream fed, stored in zstd frames of `frame` stream
        bytes at `frames`."""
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
            array("Q", frames),
            (_MAX_FRAME if len(frames) == 1 else frame) if frames else 0,
        )


def index_path(path: Path | str) -> Path:
    return Path(f"{path}.idx")


def write_index(target: Path | str, diff: Diff, file_size: int) -> None:
    """Write `diff`, parsed from a diff file of `file_size` bytes, to `target`."""
    pack = _INDEX_EXTENT.pack
    body = (
        b"".join(
            pack(e.offset, e.length, -1 if e.data is None else e.data)
            for e in diff.extents
        )
        + _little(array("Q", diff.frames)).tobytes()
    )
    head = {
        "file_size": file_size,
        "size": diff.size,
        "from_snap": diff.from_snap,
        "to_snap": diff.to_snap,
        "extents": len(diff.extents),
        "frames": len(diff.frames),
        "frame": diff.frame,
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
            magic = f.readline(len(INDEX_MAGIC))
            if magic not in (INDEX_MAGIC, _INDEX_V1):
                raise DiffError("not an rbd index")
            head = json.loads(f.readline(1 << 16))
            body = f.read()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DiffError(f"unreadable index header: {exc}") from exc
    if not isinstance(head, dict):
        raise DiffError("unreadable index header")
    size, count = head.get("size"), head.get("extents")
    frame_count = head.get("frames", 0)
    frame = (
        head.get("frame") if magic == INDEX_MAGIC else _MAX_FRAME * bool(frame_count)
    )
    names = head.get("from_snap"), head.get("to_snap")
    if head.get("file_size") != file_size:
        raise DiffError("the index belongs to another file")
    if not all(
        isinstance(v, int) and v >= 0 for v in (size, count, frame_count, frame)
    ) or not (0 < frame <= _MAX_FRAME if frame_count else frame == 0):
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
    frames = array("Q")
    frames.frombytes(body[split:])
    frames = _little(frames)
    # Each frame ends where the next starts, the last at the end of the file.
    most = _stored_most(frame)
    ends = itertools.chain(itertools.islice(frames, 1, None), (file_size,))
    if frames and not (
        frames[0] == 0 and all(0 < e - s <= most for s, e in zip(frames, ends))
    ):
        raise DiffError("bad frame offsets in the index")
    stream_size = len(frames) * frame if frames else file_size
    extents = []
    for offset, length, data in _INDEX_EXTENT.iter_unpack(body[:split]):
        if offset + length > size:
            raise DiffError("extent beyond the image size")
        if data != -1 and not (len(MAGIC) <= data and data + length <= stream_size):
            raise DiffError("extent outside the diff file")
        extents.append(Extent(offset, length, None if data == -1 else data))
    return Diff(names[0], names[1], size, tuple(extents), frames, frame)


def _little(frames: array[int]) -> array[int]:
    """`frames` in the index's byte order (little-endian), swapped in place."""
    if sys.byteorder == "big":
        frames.byteswap()
    return frames


def load(path: Path | str) -> Diff:
    """The Diff of `path`: from its index when that is sound, else by `read`."""
    try:
        return read_index(path)
    except Exception:  # any damage to the index: the file itself still serves
        return read(path)


# start, end (in the image), file of the chain, stream position or None: zeroed
_Piece = tuple[int, int, int, int | None]


def _overlay(old: list[_Piece], new: list[_Piece]) -> list[_Piece]:
    """Two sorted lists of non-overlapping pieces as one; `new` wins where they
    overlap."""

    def cut(piece: _Piece, at: int) -> _Piece:  # the part of `piece` from `at` on
        start, end, layer, data = piece
        return (at, end, layer, None if data is None else data + at - start)

    out: list[_Piece] = []
    rest, i = list(old), 0
    for piece in new:
        start, end = piece[0], piece[1]
        while i < len(rest) and rest[i][1] <= start:
            out.append(rest[i])
            i += 1
        if i < len(rest) and rest[i][0] < start:
            out.append((rest[i][0], start, rest[i][2], rest[i][3]))
            rest[i] = cut(rest[i], start)
        out.append(piece)
        while i < len(rest) and rest[i][1] <= end:
            i += 1
        if i < len(rest) and rest[i][0] < end:
            rest[i] = cut(rest[i], end)
    out.extend(rest[i:])
    return out


class ChainImage:
    """One disk as of the newest of its diff files (the full first). The files'
    extents are merged up front into one map of where each byte's latest write
    lies; a read copies from there into the caller's buffer, zeros elsewhere."""

    def __init__(self, paths: Sequence[Path | str]) -> None:
        self.size = 0
        self._fds: list[int] = []
        self._diffs: list[Diff] = []
        self._ends: list[int] = []  # file sizes
        # Unpacked frames by (file, frame number), least recently used first.
        self._frames: OrderedDict[tuple[int, int], bytes] = OrderedDict()
        self._cached = 0  # bytes in _frames
        self._lock = threading.Lock()  # nbdkit may read in parallel
        merged: list[_Piece] = []
        try:
            for layer, path in enumerate(paths):
                diff = load(path)
                new: list[_Piece] = [
                    (e.offset, e.offset + e.length, layer, e.data)
                    for e in sorted(diff.extents, key=lambda e: e.offset)
                    if e.length
                ]
                if any(a[1] > b[0] for a, b in zip(new, new[1:])):
                    raise DiffError(f"overlapping extents in {path}")
                if diff.size < self.size:  # shrunk: what lay beyond is gone
                    new.append((diff.size, self.size, layer, None))
                self._fds.append(os.open(path, os.O_RDONLY))
                self._diffs.append(diff)
                self._ends.append(os.fstat(self._fds[-1]).st_size)
                merged = _overlay(merged, new)
                self.size = diff.size
        except BaseException:
            self.close()
            raise
        self._map = [p for p in merged if p[3] is not None]  # gaps read as zero
        self._starts = [p[0] for p in self._map]

    def pread(self, buf: bytearray | memoryview, offset: int) -> None:
        """Fill `buf` with the disk's bytes from `offset`; zeros past its end."""
        view = memoryview(buf).cast("B")
        end = min(offset + len(view), self.size)
        pos = offset
        i = max(bisect.bisect_right(self._starts, offset) - 1, 0)
        while pos < end:
            if i < len(self._map) and self._map[i][1] <= pos:
                i += 1
                continue
            start, stop, layer, data = (
                self._map[i] if i < len(self._map) else (end, end, 0, None)
            )
            if start > pos:
                start = min(start, end)
                _zero(view[pos - offset : start - offset])
                pos = start
                continue
            assert data is not None
            target = view[pos - offset : min(stop, end) - offset]
            at = data + pos - start
            if self._diffs[layer].frames:
                self._unpacked_into(layer, at, target)
            elif os.preadv(self._fds[layer], [target], at) != len(target):
                raise DiffError("short read from a diff file")
            pos += len(target)
            i += 1
        _zero(view[max(end - offset, 0) :])

    def _unpacked_into(self, layer: int, at: int, target: memoryview) -> None:
        """Fill `target` from `at` in a compressed file's stream."""
        frame = self._diffs[layer].frame
        done = 0
        while done < len(target):
            number, skip = divmod(at + done, frame)
            data = self._frame(layer, number)
            n = min(len(target) - done, len(data) - skip)
            if n <= 0:
                raise DiffError("short read from a diff file")
            target[done : done + n] = data[skip : skip + n]
            done += n

    def _frame(self, layer: int, number: int) -> bytes:
        key = (layer, number)
        with self._lock:
            data = self._frames.get(key)
            if data is not None:
                self._frames.move_to_end(key)
                return data
        diff = self._diffs[layer]
        frames = diff.frames
        if number >= len(frames):
            raise DiffError("short read from a diff file")
        start = frames[number]
        end = frames[number + 1] if number + 1 < len(frames) else self._ends[layer]
        data, _ = _unpack(os.pread(self._fds[layer], end - start, start), diff.frame)
        if len(data) != diff.frame and number + 1 < len(frames):
            raise DiffError("a zstd frame of the wrong size")
        with self._lock:
            if key not in self._frames:
                self._frames[key] = data
                self._cached += len(data)
            while self._cached > _CACHE_BYTES:
                self._cached -= len(self._frames.popitem(last=False)[1])
        return data

    def close(self) -> None:
        for fd in self._fds:
            os.close(fd)
        self._fds = []
        self._frames.clear()
        self._cached = 0


def _zero(view: memoryview) -> None:
    for lo in range(0, len(view), len(_ZEROS)):
        n = min(len(view) - lo, len(_ZEROS))
        view[lo : lo + n] = _ZEROS[:n]
