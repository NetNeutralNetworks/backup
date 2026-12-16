"""Reader for the `rbd export-diff` file format (rbd diff v1).

A header line, then tagged records: `f`/`t` (from/to snapshot name), `s` (image
size), `w` (offset, length, data), `z` (offset, length: zeroed), `e` (end).
Integers are little-endian. `read` walks one file without loading its data, so
it doubles as the structure check: a truncated or malformed file raises.
`ChainImage` reads a chain of them as the disk they add up to.

Standard library only: the nbdkit plugin loads this file by path.
"""

from __future__ import annotations

import bisect
import os
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

MAGIC = b"rbd diff v1\n"

# Bound on a snapshot-name record, so a corrupt length can't drive a huge read.
_MAX_NAME = 4096


class DiffError(ValueError):
    """The file is not a complete, well-formed rbd diff."""


@dataclass(frozen=True)
class Extent:
    offset: int  # position in the image
    length: int
    data: int | None  # file offset of the bytes; None = zeroed


@dataclass(frozen=True)
class Diff:
    from_snap: str | None  # None = a full (diff since image creation)
    to_snap: str | None
    size: int  # image size at `to_snap`
    extents: tuple[Extent, ...]

    @property
    def data_bytes(self) -> int:
        return sum(e.length for e in self.extents if e.data is not None)


def _exact(f: BinaryIO, n: int) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise DiffError("truncated record")
    return data


def read(path: Path | str, *, header_only: bool = False) -> Diff:
    """Parse one diff file; raises DiffError unless it is complete and valid.
    `header_only` stops at the first extent: snapshot names and image size
    without a walk of the file, no structure check and no extents."""
    names: dict[bytes, str] = {}
    size: int | None = None
    extents: list[Extent] = []
    with open(path, "rb") as f:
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


class ChainImage:
    """One disk as of the newest of its diff files (the full first). A read
    resolves every byte to the latest write or zero record that covers it; no
    data is copied up front."""

    def __init__(self, paths: Sequence[Path | str]) -> None:
        self.size = 0
        # Per file, oldest first: (fd, extent start offsets, extents by offset).
        self._layers: list[tuple[int, list[int], list[Extent]]] = []
        for path in paths:
            diff = read(path)
            extents = sorted(diff.extents, key=lambda e: e.offset)
            if diff.size < self.size:  # shrunk: what lay beyond is gone
                extents.append(Extent(diff.size, self.size - diff.size, None))
            fd = os.open(path, os.O_RDONLY)
            self._layers.append((fd, [e.offset for e in extents], extents))
            self.size = diff.size

    def pread(self, offset: int, length: int) -> bytes:
        end = min(offset + length, self.size)
        buf = bytearray(max(0, end - offset))
        for fd, starts, extents in self._layers:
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
                    data = os.pread(fd, hi - lo, extent.data + lo - extent.offset)
                    if len(data) != hi - lo:
                        raise DiffError("short read from a diff file")
                buf[lo - offset : hi - offset] = data
        return bytes(buf)

    def close(self) -> None:
        for fd, _, _ in self._layers:
            os.close(fd)
        self._layers = []
