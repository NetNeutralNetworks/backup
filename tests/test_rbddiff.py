"""rbddiff: parse and structure-check rbd diff v1 files."""

import os
import struct
from compression import zstd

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


def _read(image, offset, length):
    buf = bytearray(length)
    image.pread(buf, offset)
    return bytes(buf)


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
        whole = _read(image, 0, 32)
        assert whole == (
            b"AAAAccdd" + bytes(8) + bytes(4) + b"BBBB" + bytes(4) + b"eeee"
        )
        # Any window reads the same bytes; past the end it reads zeros.
        padded = whole + bytes(40)
        for offset in range(33):
            for length in (1, 3, 9, 40):
                assert _read(image, offset, length) == padded[offset : offset + length]
    finally:
        image.close()
    # The chain up to an earlier point is an earlier state of the disk.
    earlier = rbddiff.ChainImage([full, inc1])
    assert (
        _read(earlier, 0, 8) == b"AAAAcccc"
        and _read(earlier, 16, 8) == bytes(4) + b"BBBB"
    )
    earlier.close()


def test_chain_image_shrink_then_grow_reads_zero(tmp_path):
    full = _layer(tmp_path, "full", 16, _write(0, b"A" * 16))
    shrunk = _layer(tmp_path, "inc1", 8)
    grown = _layer(tmp_path, "inc2", 16, _write(12, b"zz"))
    image = rbddiff.ChainImage([full, shrunk, grown])
    assert _read(image, 0, 16) == b"A" * 8 + bytes(4) + b"zz" + bytes(2)
    image.close()


def test_chain_image_rejects_a_broken_file(tmp_path):
    full = _layer(tmp_path, "full", 16, _write(0, b"A" * 16))
    torn = tmp_path / "inc"
    torn.write_bytes(rbddiff.MAGIC + _size(16))
    with pytest.raises(rbddiff.DiffError):
        rbddiff.ChainImage([full, torn])
    overlapping = _layer(tmp_path, "inc2", 16, _write(0, b"BB"), _write(1, b"CC"))
    with pytest.raises(rbddiff.DiffError, match="overlapping"):
        rbddiff.ChainImage([full, overlapping])


def _sample(tmp_path):
    return _file(
        tmp_path,
        _name(b"f", b"ncbackup-c-0"),
        _name(b"t", b"ncbackup-c-1"),
        _size(1 << 20),
        _write(4096, b"A" * 4000),
        _zero(8192, 4096),
        _write(65536, b"B" * 100),
        b"e",
    )


@pytest.mark.parametrize("chunk", [1, 3, 17, 4096, 1 << 20])
def test_indexer_parses_a_stream_like_read(tmp_path, chunk):
    path = _sample(tmp_path)
    raw = path.read_bytes()
    indexer = rbddiff.Indexer()
    for i in range(0, len(raw), chunk):
        indexer.feed(raw[i : i + chunk])
    assert indexer.finish() == rbddiff.read(path)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"rbd diff v2\n", "not an rbd diff"),
        (rbddiff.MAGIC + _size(10) + _write(0, b"A")[:20], "truncated"),
        (rbddiff.MAGIC + _size(10) + b"e" + b"x", "after the end"),
        (rbddiff.MAGIC + b"e", "no image size"),
        (rbddiff.MAGIC + _size(10) + b"q", "unknown record"),
    ],
)
def test_indexer_rejects_what_read_rejects(raw, error):
    indexer = rbddiff.Indexer()
    with pytest.raises(rbddiff.DiffError, match=error):
        indexer.feed(raw)
        indexer.finish()


def test_index_round_trip_and_load(tmp_path):
    path = _sample(tmp_path)
    diff = rbddiff.read(path)
    rbddiff.write_index(rbddiff.index_path(path), diff, path.stat().st_size)
    assert rbddiff.read_index(path) == diff
    assert rbddiff.load(path) == diff


def test_load_walks_when_the_index_is_missing_or_unsound(tmp_path, monkeypatch):
    path = _sample(tmp_path)
    diff = rbddiff.read(path)
    index = rbddiff.index_path(path)
    size = path.stat().st_size
    assert rbddiff.load(path) == diff  # no index
    bad = [
        rbddiff.Diff(None, "x", 10, (rbddiff.Extent(0, 20, None),)),  # past size
        rbddiff.Diff(None, "x", 1 << 20, (rbddiff.Extent(0, 10, size),)),  # past file
        rbddiff.Diff(None, "x", 1 << 20, (rbddiff.Extent(0, 10, 0),)),  # in header
    ]
    for wrong in bad:
        rbddiff.write_index(index, wrong, size)
        with pytest.raises(rbddiff.DiffError):
            rbddiff.read_index(path)
        assert rbddiff.load(path) == diff
    rbddiff.write_index(index, diff, size + 1)  # another file's
    with pytest.raises(rbddiff.DiffError, match="another file"):
        rbddiff.read_index(path)
    index.write_bytes(rbddiff.INDEX_MAGIC + b"{not json\n")
    assert rbddiff.load(path) == diff
    index.write_bytes(index.read_bytes()[:5])
    assert rbddiff.load(path) == diff

    walked = []
    monkeypatch.setattr(rbddiff, "read", lambda p: walked.append(p) or diff)
    rbddiff.write_index(index, diff, size)
    rbddiff.ChainImage([path]).close()
    assert walked == []  # a sound index: no walk


def test_a_damaged_index_falls_back_to_a_walk(tmp_path):
    path = _sample(tmp_path)
    diff = rbddiff.read(path)
    index = rbddiff.index_path(path)
    rbddiff.write_index(index, diff, path.stat().st_size)
    raw = bytearray(index.read_bytes())
    raw[-3] ^= 0x01  # a flipped bit in an extent: still inside the file
    index.write_bytes(raw)
    with pytest.raises(rbddiff.DiffError, match="checksum"):
        rbddiff.read_index(path)
    assert rbddiff.load(path) == diff
    index.write_bytes(rbddiff.INDEX_MAGIC + b"[" * 60000 + b"\n")  # deep JSON
    assert rbddiff.load(path) == diff
    index.write_bytes(b"\xff" * 100)
    assert rbddiff.load(path) == diff


def _big(tmp_path):
    """A diff whose stream spans four frames, one write across a frame edge."""
    return _file(
        tmp_path,
        _name(b"t", b"ncbackup-c-0"),
        _size(8 << 20),
        _write(0, os.urandom(rbddiff.FRAME + 4096)),
        _zero(2 << 20, 4096),
        _write(3 << 20, b"C" * rbddiff.FRAME),
        _write(6 << 20, os.urandom(rbddiff.FRAME)),
        b"e",
    )


def _compressed(path, name="packed.data", piece=65536):
    packed = path.with_name(name)
    raw = path.read_bytes()
    with packed.open("wb") as out:
        packer = rbddiff.Compressor(out, 2)
        for i in range(0, len(raw), piece):  # as a pipe hands it over
            packer.write(memoryview(raw)[i : i + piece])
        frames = packer.finish()
    return packed, frames


def test_a_compressed_file_holds_the_same_stream(tmp_path):
    path = _big(tmp_path)
    raw = path.read_bytes()
    packed, frames = _compressed(path)
    assert len(frames) == 4 and frames[0] == 0
    assert packed.stat().st_size < len(raw)
    assert zstd.decompress(packed.read_bytes()) == raw  # what `zstd -dc` gives
    found: list[int] = []
    with packed.open("rb") as f:
        assert rbddiff.is_compressed(f)
        assert b"".join(rbddiff.stream(f, found)) == raw
    assert tuple(found) == frames
    # Its extents sit where they do in the stream.
    diff = rbddiff.read(packed)
    plain = rbddiff.read(path)
    assert (tuple(diff.frames), diff.frame, diff.extents) == (
        frames,
        rbddiff.FRAME,
        plain.extents,
    )
    # A backup indexes the stream as it passes: the same Diff as a walk.
    indexer = rbddiff.Indexer()
    indexer.feed(raw)
    assert indexer.finish(frames, rbddiff.FRAME) == diff
    assert rbddiff.read(packed, header_only=True) == rbddiff.read(
        path, header_only=True
    )
    with path.open("rb") as f:
        assert not rbddiff.is_compressed(f)
        assert b"".join(rbddiff.stream(f)) == raw
    # Pieces that straddle frames give frames of FRAME bytes all the same.
    odd, odd_frames = _compressed(path, "odd.data", piece=100_003)
    found.clear()
    with odd.open("rb") as f:
        assert b"".join(rbddiff.stream(f, found)) == raw
    assert tuple(found) == odd_frames and len(odd_frames) == 4
    # One frame: its size says nothing, a walk and a backup agree all the same.
    small = _sample(tmp_path)
    one, one_frames = _compressed(small, "one.data")
    indexer = rbddiff.Indexer()
    indexer.feed(small.read_bytes())
    assert len(one_frames) == 1 and indexer.finish(one_frames) == rbddiff.read(one)


def test_compressed_index_round_trip(tmp_path):
    packed, _ = _compressed(_big(tmp_path))
    diff, size = rbddiff.read(packed), packed.stat().st_size
    rbddiff.write_index(rbddiff.index_path(packed), diff, size)
    assert rbddiff.read_index(packed) == diff
    # Frames that do not tile the file are refused.
    for frames in (
        diff.frames[1:],
        (*diff.frames[:-1], size),
        (0, *(f + rbddiff.FRAME * 2 for f in diff.frames[1:])),
        (*diff.frames[:2], *diff.frames[:2]),
    ):
        bad = rbddiff.Diff(
            None, diff.to_snap, diff.size, diff.extents, frames, diff.frame
        )
        rbddiff.write_index(rbddiff.index_path(packed), bad, size)
        with pytest.raises(rbddiff.DiffError, match="frame offsets"):
            rbddiff.read_index(packed)
    # An extent past the frames' stream too.
    far = rbddiff.Extent(0, 4096, 5 * rbddiff.FRAME)
    bad = rbddiff.Diff(None, diff.to_snap, diff.size, (far,), diff.frames, diff.frame)
    rbddiff.write_index(rbddiff.index_path(packed), bad, size)
    with pytest.raises(rbddiff.DiffError, match="outside the diff file"):
        rbddiff.read_index(packed)
    assert rbddiff.load(packed) == diff  # walked instead
    # A frame size past the largest read, or none for a compressed file.
    for frame in (0, (1 << 20) + 1):
        bad = rbddiff.Diff(
            None, diff.to_snap, diff.size, diff.extents, diff.frames, frame
        )
        rbddiff.write_index(rbddiff.index_path(packed), bad, size)
        with pytest.raises(rbddiff.DiffError, match="bad index header"):
            rbddiff.read_index(packed)


def test_a_v1_index_describes_frames_of_1_mib(tmp_path, monkeypatch):
    monkeypatch.setattr(rbddiff, "FRAME", 1 << 20)
    path = _big(tmp_path)
    packed, frames = _compressed(path)
    monkeypatch.undo()
    diff = rbddiff.read(packed)
    assert diff.frame == 1 << 20 and len(frames) == 4
    index = rbddiff.index_path(packed)
    rbddiff.write_index(index, diff, packed.stat().st_size)
    index.write_bytes(
        index.read_bytes().replace(rbddiff.INDEX_MAGIC, b"ncbackup rbd index v1\n")
    )
    assert rbddiff.read_index(packed) == diff
    image, plain = rbddiff.ChainImage([packed]), rbddiff.ChainImage([path])
    assert _read(image, 0, 8 << 20) == _read(plain, 0, 8 << 20)
    image.close()
    plain.close()


@pytest.mark.parametrize("indexed", [True, False])
def test_chain_image_reads_compressed_and_plain_files_alike(tmp_path, indexed):
    full = _big(tmp_path)
    inc = _layer(tmp_path, "inc.data", 8 << 20, _write(rbddiff.FRAME - 10, b"D" * 20))
    packed, _ = _compressed(full)
    packed_inc, _ = _compressed(inc, "packed-inc.data")
    if indexed:
        for path in (packed, packed_inc):
            rbddiff.write_index(
                rbddiff.index_path(path), rbddiff.read(path), path.stat().st_size
            )
    plain = rbddiff.ChainImage([full, inc])
    for chain in ([packed, packed_inc], [packed, inc], [full, packed_inc]):
        image = rbddiff.ChainImage(chain)
        assert image.size == plain.size
        for offset, length in (
            (0, 4096),
            (rbddiff.FRAME - 100, 300),  # two frames, and the increment's write
            (rbddiff.FRAME, 8192),
            ((2 << 20) - 10, 5000),  # into a zeroed extent
            (3 << 20, rbddiff.FRAME),
            (0, 8 << 20),
        ):
            assert _read(image, offset, length) == _read(plain, offset, length)
        image.close()
    plain.close()


def test_damaged_compressed_files_are_refused(tmp_path):
    path = _big(tmp_path)
    packed, frames = _compressed(path)
    rbddiff.write_index(
        rbddiff.index_path(packed), rbddiff.read(packed), packed.stat().st_size
    )
    raw = bytearray(packed.read_bytes())
    raw[frames[1] + 100] ^= 1  # inside the second frame; the size is unchanged
    packed.write_bytes(raw)
    with pytest.raises(rbddiff.DiffError, match="zstd frame"):
        rbddiff.read(packed)
    image = rbddiff.ChainImage([packed])  # the index is sound
    assert _read(image, 0, 4096)
    with pytest.raises(rbddiff.DiffError, match="zstd frame"):
        _read(image, rbddiff.FRAME, 4096)
    image.close()
    # A frame past the largest read, or frames of unequal size, are refused.
    whole = tmp_path / "whole.data"
    whole.write_bytes(
        zstd.compress(rbddiff.MAGIC + _size(4 << 20) + _write(0, bytes(2 << 20)) + b"e")
    )
    with pytest.raises(rbddiff.DiffError, match="oversized"):
        rbddiff.read(whole)
    short = tmp_path / "short.data"
    short.write_bytes(
        zstd.compress(rbddiff.MAGIC) + zstd.compress(_size(16)) + zstd.compress(b"e")
    )
    with pytest.raises(rbddiff.DiffError, match="wrong size"):
        rbddiff.read(short)
    cut = tmp_path / "cut.data"
    cut.write_bytes(bytes(raw[: frames[1] - 5]))
    with pytest.raises(rbddiff.DiffError, match="zstd frame"):
        rbddiff.read(cut)
