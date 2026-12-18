"""resource.py (/proc + inet_diag samplers) and storage.filesystem_info."""

import io
import os
import socket

from nc_backup.metrics import resource
from nc_backup.repository import storage


def test_read_proc_io_self_and_vanished():
    io_counters = resource.read_proc_io(os.getpid())
    assert io_counters is not None
    assert set(io_counters) == {"rchar", "wchar", "read_bytes", "write_bytes"}
    assert all(isinstance(v, int) and v >= 0 for v in io_counters.values())
    # A pid that cannot exist → None, not an exception.
    assert resource.read_proc_io(2**30) is None


def test_socket_totals_count_a_connections_bytes():
    """inet_diag sees what this process sent and received over loopback TCP."""
    n = 256 * 1024
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname()) as a:
            b, _ = server.accept()
            with b:
                a.sendall(b"x" * n)
                got = 0
                while got < n:
                    got += len(b.recv(65536))
                rx, tx = resource.socket_totals(os.getpid())
    assert rx >= n and tx >= n
    assert resource.socket_totals(2**30) == (0, 0)


def test_sample_self_and_vanished():
    s = resource.sample(os.getpid())
    assert s is not None and s.rchar >= 0 and s.sock_rx >= 0
    assert s.cpu_seconds >= 0.0 and s.rss_bytes > 0
    assert resource.sample(2**30) is None


def _fake_files(monkeypatch, files):
    """Serve `files` (path -> text) from open(); everything else is real."""
    real_open = open

    def fake_open(path, *a, **k):
        if str(path) in files:
            return io.StringIO(files[str(path)])
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)


def test_read_proc_stat_reads_past_a_comm_with_parens(monkeypatch):
    # Fields 3..24 after the comm; utime 300, stime 200 (14, 15), rss 10 (24).
    fields = ["S"] + ["0"] * 21
    fields[11], fields[12], fields[21] = "300", "200", "10"
    _fake_files(monkeypatch, {"/proc/77/stat": "77 (a) b) " + " ".join(fields)})
    assert resource.read_proc_stat(77) == (
        500 / resource._CLK_TCK,
        10 * resource._PAGE_SIZE,
    )
    assert resource.read_proc_stat(2**30) is None


def test_unescape_mountinfo():
    assert storage._unescape_mountinfo(r"/mnt/with\040space") == "/mnt/with space"
    assert storage._unescape_mountinfo("/plain") == "/plain"


_FAKE_MOUNTINFO = (
    "25 0 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
    "40 25 0:38 / /mnt/share rw,relatime - nfs4 server:/export rw\n"
    "50 25 0:39 / /mnt/fuse rw - fuse.sshfs alice@host:/ rw\n"
)


def test_filesystem_info_classifies_block_vs_share(monkeypatch):
    _fake_files(monkeypatch, {"/proc/self/mountinfo": _FAKE_MOUNTINFO})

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


# ---- host collectors (/proc parsing) ----------------------------------------


def test_read_stat_full_splits_idle_and_iowait(monkeypatch):
    _fake_files(
        monkeypatch,
        {
            "/proc/stat": "cpu  100 0 50 800 50 0 0 0 0 0\n"
            "cpu0 60 0 20 400 20 0 0 0 0 0\n"
            "cpu1 40 0 30 400 30 0 0 0 0 0\n"
            "intr 1 2 3\n"
            "ctxt 12345\n"
            "procs_running 3\n"
            "procs_blocked 1\n"
        },
    )
    # Aggregate idle excludes iowait; per-core idle includes it.
    assert resource.read_stat_full() == {
        "total": 1000,
        "idle": 800,
        "iowait": 50,
        "cores": [(500, 420), (500, 430)],
        "ctxt": 12345,
        "procs_running": 3,
        "procs_blocked": 1,
    }


def test_read_loadavg_and_meminfo(monkeypatch):
    _fake_files(
        monkeypatch,
        {
            "/proc/loadavg": "0.50 0.40 0.30 2/345 6789\n",
            "/proc/meminfo": "MemTotal: 1000 kB\n"
            "MemFree: 100 kB\n"
            "MemAvailable: 600 kB\n"
            "Buffers: 50 kB\n"
            "Cached: 150 kB\n"
            "SwapTotal: 200 kB\n"
            "SwapFree: 150 kB\n"
            "HugePages_Total: 0\n",
        },
    )
    assert resource.read_loadavg() == (0.5, 0.4, 0.3)
    k = 1024
    assert resource.read_meminfo_full() == {
        "mem_total": 1000 * k,
        "mem_available": 600 * k,
        "mem_used": 400 * k,  # total - available
        "mem_cached": 200 * k,  # cached + buffers
        "swap_total": 200 * k,
        "swap_used": 50 * k,
    }


def test_read_diskstats_and_netdev(monkeypatch):
    _fake_files(
        monkeypatch,
        {
            "/proc/diskstats": "8 0 sda 10 0 8 5 20 0 16 7 1 30 40 0 0 0 0\n"
            "8 1 sda1 1 0 2 1 1 0 2 1 0 1 1 0 0 0 0\n"
            "7 0 loop0 1 0 2 1 1 0 2 1 0 1 1\n",
            "/proc/net/dev": "Inter-| Receive | Transmit\n"
            " face |bytes packets errs drop ...|bytes packets errs drop ...\n"
            "    lo: 999 9 0 0 0 0 0 0 999 9 0 0 0 0 0 0\n"
            "  eth0: 1000 10 1 2 0 0 0 0 2000 20 3 4 0 0 0 0\n",
        },
    )
    real_listdir = os.listdir
    monkeypatch.setattr(
        os,
        "listdir",
        lambda p: ["sda", "loop0"] if p == "/sys/block" else real_listdir(p),
    )
    # Whole disks only (no partitions, no pseudo devices); sectors x 512.
    assert resource.read_diskstats() == [
        {
            "device": "sda",
            "reads": 10,
            "read_bytes": 8 * 512,
            "read_time_ms": 5,
            "writes": 20,
            "write_bytes": 16 * 512,
            "write_time_ms": 7,
            "in_flight": 1,
            "io_time_ms": 30,
            "weighted_io_time_ms": 40,
        }
    ]
    assert resource.read_netdev() == [
        {
            "iface": "eth0",
            "rx_bytes": 1000,
            "rx_packets": 10,
            "rx_errs": 1,
            "rx_drop": 2,
            "tx_bytes": 2000,
            "tx_packets": 20,
            "tx_errs": 3,
            "tx_drop": 4,
        }
    ]


def test_read_fs_usage_and_service_stats(tmp_path):
    usage = resource.read_fs_usage("/")
    assert usage is not None
    assert usage["total_bytes"] >= usage["used_bytes"] >= 0
    assert usage["inodes_total"] >= 0
    assert resource.read_fs_usage(tmp_path / "missing") is None
    svc = resource.service_stats()
    assert svc is not None and svc["rss_bytes"] > 0 and svc["fds"] > 0
