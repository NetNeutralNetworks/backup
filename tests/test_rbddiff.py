"""rbddiff: parse and structure-check rbd diff v1 files."""

import struct

import pytest

from nc_backup.ceph import rbddiff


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


def test_read_header_only_stops_at_the_first_extent(tmp_path):
    # Truncated data: a walk fails, the header is still read.
    path = _file(
        tmp_path,
        _name(b"f", b"ncbackup-c-0"),
        _name(b"t", b"ncbackup-c-1"),
        _size(1 << 20),
        b"w" + struct.pack("<QQ", 0, 1 << 30),
    )
    with pytest.raises(rbddiff.DiffError):
        rbddiff.read(path)
    diff = rbddiff.read(path, header_only=True)
    assert (diff.from_snap, diff.to_snap, diff.size, diff.extents) == (
        "ncbackup-c-0",
        "ncbackup-c-1",
        1 << 20,
        (),
    )
    with pytest.raises(rbddiff.DiffError, match="no image size"):
        rbddiff.read(_file(tmp_path, _write(0, b"A")), header_only=True)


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


# ---- ChainImage ---------------------------------------------------------------


def _layer(tmp_path, name, size, *records):
    path = tmp_path / name
    path.write_bytes(rbddiff.MAGIC + _size(size) + b"".join(records) + b"e")
    return path


def test_chain_image_latest_write_or_zero_wins(tmp_path):
    full = _layer(tmp_path, "full", 32, _write(0, b"AAAAAAAA"), _write(16, b"BBBBBBBB"))
    inc1 = _layer(tmp_path, "inc1", 32, _write(4, b"cccc"), _zero(16, 4))
    inc2 = _layer(tmp_path, "inc2", 32, _write(6, b"dd"), _write(28, b"eeee"))
    image = rbddiff.ChainImage([full, inc1, inc2])
    try:
        assert image.size == 32
        whole = image.pread(0, 32)
        assert whole == (
            b"AAAAccdd" + bytes(8) + bytes(4) + b"BBBB" + bytes(4) + b"eeee"
        )
        # Any window reads the same bytes; a read past the end is cut short.
        for offset in range(33):
            for length in (1, 3, 9, 40):
                assert image.pread(offset, length) == whole[offset : offset + length]
    finally:
        image.close()
    # The chain up to an earlier point is an earlier state of the disk.
    earlier = rbddiff.ChainImage([full, inc1])
    assert (
        earlier.pread(0, 8) == b"AAAAcccc"
        and earlier.pread(16, 8) == bytes(4) + b"BBBB"
    )
    earlier.close()


def test_chain_image_shrink_then_grow_reads_zero(tmp_path):
    full = _layer(tmp_path, "full", 16, _write(0, b"A" * 16))
    shrunk = _layer(tmp_path, "inc1", 8)
    grown = _layer(tmp_path, "inc2", 16, _write(12, b"zz"))
    image = rbddiff.ChainImage([full, shrunk, grown])
    assert image.pread(0, 16) == b"A" * 8 + bytes(4) + b"zz" + bytes(2)
    image.close()


def test_chain_image_rejects_a_broken_file(tmp_path):
    full = _layer(tmp_path, "full", 16, _write(0, b"A" * 16))
    torn = tmp_path / "inc"
    torn.write_bytes(rbddiff.MAGIC + _size(16))
    with pytest.raises(rbddiff.DiffError):
        rbddiff.ChainImage([full, torn])
