"""Reader for the `rbd export-diff` file format (rbd diff v1).

A header line, then tagged records: `f`/`t` (from/to snapshot name), `s` (image
size), `w` (offset, length, data), `z` (offset, length: zeroed), `e` (end).
Integers are little-endian. `read` walks one file without loading its data, so
it doubles as the structure check: a truncated or malformed file raises.
"""

from __future__ import annotations

import os
import struct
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


def read(path: Path | str) -> Diff:
    """Parse one diff file; raises DiffError unless it is complete and valid."""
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
        if f.read(1):
            raise DiffError("data after the end record")
    if size is None:
        raise DiffError("no image size record")
    if any(e.offset + e.length > size for e in extents):
        raise DiffError("extent beyond the image size")
    return Diff(names.get(b"f"), names.get(b"t"), size, tuple(extents))
