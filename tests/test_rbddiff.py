"""rbddiff: parse and structure-check rbd diff v1 files."""

import struct

import pytest

from nc_backup import rbddiff


def _name(tag, name):
    return tag + struct.pack("<I", len(name)) + name


def _write(offset, data):
    return b"w" + struct.pack("<QQ", offset, len(data)) + data


def _zero(offset, length):
    return b"z" + struct.pack("<QQ", offset, length)


def _size(n):
    return b"s" + struct.pack("<Q", n)


def _file(tmp_path, *records, magic=rbddiff.MAGIC):
    path = tmp_path / "vda.inc.ncbackup.1.data"
    path.write_bytes(magic + b"".join(records))
    return path


def test_read_incremental(tmp_path):
    path = _file(
        tmp_path,
        _name(b"f", b"ncbackup-c-0"),
        _name(b"t", b"ncbackup-c-1"),
        _size(1 << 20),
        _write(4096, b"A" * 512),
        _zero(8192, 4096),
        _write(65536, b"B" * 100),
        b"e",
    )
    diff = rbddiff.read(path)
    assert (diff.from_snap, diff.to_snap, diff.size) == (
        "ncbackup-c-0",
        "ncbackup-c-1",
        1 << 20,
    )
    assert diff.data_bytes == 612
    first, zero, last = diff.extents
    assert (zero.offset, zero.length, zero.data) == (8192, 4096, None)
    raw = path.read_bytes()
    assert raw[first.data : first.data + first.length] == b"A" * 512
    assert raw[last.data : last.data + last.length] == b"B" * 100


def test_read_full_has_no_from_snap(tmp_path):
    diff = rbddiff.read(_file(tmp_path, _name(b"t", b"s"), _size(10), b"e"))
    assert diff.from_snap is None and diff.extents == () and diff.data_bytes == 0


@pytest.mark.parametrize(
    "records, magic, message",
    [
        ([_size(10), b"e"], b"rbd diff v2\n", "not an rbd diff"),
        ([_size(10)], rbddiff.MAGIC, "no end record"),
        ([_size(100), _write(0, b"x" * 50)[:-10], b""], rbddiff.MAGIC, "truncated"),
        ([_size(100), b"w" + b"\x00" * 5], rbddiff.MAGIC, "truncated"),
        ([_size(10), b"q", b"e"], rbddiff.MAGIC, "unknown record"),
        ([_size(10), b"e", b"x"], rbddiff.MAGIC, "after the end"),
        ([b"e"], rbddiff.MAGIC, "no image size"),
        ([_size(10), _write(8, b"abcd"), b"e"], rbddiff.MAGIC, "beyond the image"),
        ([b"f" + struct.pack("<I", 1 << 30), b"e"], rbddiff.MAGIC, "name too long"),
    ],
)
def test_read_rejects_malformed(tmp_path, records, magic, message):
    with pytest.raises(rbddiff.DiffError, match=message):
        rbddiff.read(_file(tmp_path, *records, magic=magic))
