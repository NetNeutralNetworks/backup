"""resource.py (/proc + inet_diag samplers) and storage.filesystem_info."""

import io
import os

from nc_backup import resource, storage


def test_read_proc_io_self_and_vanished():
    io_counters = resource.read_proc_io(os.getpid())
    assert io_counters is not None
    assert set(io_counters) == {"rchar", "wchar", "read_bytes", "write_bytes"}
    assert all(isinstance(v, int) and v >= 0 for v in io_counters.values())
    # A pid that cannot exist → None, not an exception.
    assert resource.read_proc_io(2**30) is None


def test_socket_totals_never_raises():
    rx, tx = resource.socket_totals(os.getpid())
    assert isinstance(rx, int) and isinstance(tx, int) and rx >= 0 and tx >= 0
    assert resource.socket_totals(2**30) == (0, 0)


def test_sample_self_and_vanished():
    s = resource.sample(os.getpid())
    assert s is not None and s.rchar >= 0 and s.sock_rx >= 0
    assert resource.sample(2**30) is None


def test_read_proc_stat_self_and_vanished():
    stat = resource.read_proc_stat(os.getpid())
    assert stat is not None
    cpu_seconds, rss_bytes = stat
    assert cpu_seconds >= 0.0 and rss_bytes > 0
    assert resource.read_proc_stat(2**30) is None


def test_read_cpu_times():
    cpu = resource.read_cpu_times()
    assert cpu is not None
    total, idle = cpu
    assert total >= idle >= 0 and total > 0


def test_read_meminfo():
    mem = resource.read_meminfo()
    assert mem is not None
    total, used = mem
    assert total > 0 and 0 <= used <= total


def test_sample_includes_cpu_and_rss():
    s = resource.sample(os.getpid())
    assert s is not None and s.cpu_seconds >= 0.0 and s.rss_bytes > 0


def test_unescape_mountinfo():
    assert storage._unescape_mountinfo(r"/mnt/with\040space") == "/mnt/with space"
    assert storage._unescape_mountinfo("/plain") == "/plain"


_FAKE_MOUNTINFO = (
    "25 0 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
    "40 25 0:38 / /mnt/share rw,relatime - nfs4 server:/export rw\n"
    "50 25 0:39 / /mnt/fuse rw - fuse.sshfs alice@host:/ rw\n"
)


def test_filesystem_info_classifies_block_vs_share(monkeypatch):
    real_open = open

    def fake_open(path, *a, **k):
        if str(path) == "/proc/self/mountinfo":
            return io.StringIO(_FAKE_MOUNTINFO)
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)

    local = storage.filesystem_info("/var/backups/x")
    assert local.fstype == "ext4" and local.block_io is True  # longest prefix "/"

    nfs = storage.filesystem_info("/mnt/share/vm/u1")
    assert nfs.fstype == "nfs4" and nfs.block_io is False

    fuse = storage.filesystem_info("/mnt/fuse/data")
    assert fuse.fstype == "fuse.sshfs" and fuse.block_io is False


def test_filesystem_info_unreadable_defaults_non_block(monkeypatch):
    def boom(path, *a, **k):
        if str(path) == "/proc/self/mountinfo":
            raise OSError("no proc")
        raise AssertionError

    monkeypatch.setattr("builtins.open", boom)
    info = storage.filesystem_info("/anything")
    assert info.fstype == "unknown" and info.block_io is False
