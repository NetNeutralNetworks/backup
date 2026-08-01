"""Per-process resource sampling for backup/restore subprocesses (Linux only).

Two sources, sampled while a virtnbdbackup/virtnbdrestore process runs so a
job's Disk and Network throughput can be derived from deltas:

- `/proc/<pid>/io` — syscall (`rchar`/`wchar`) and block-device
  (`read_bytes`/`write_bytes`) byte counters.
- `SOCK_DIAG` (`inet_diag`) netlink — the process's own TCP sockets' cumulative
  `tcpi_bytes_received`/`tcpi_bytes_acked`, summed. For a backup these are the
  NBD connection(s) to the hypervisor; an NFS repo's storage traffic is
  kernel-side and is not counted here (see the metrics plan).

Everything is best-effort: a vanished process, unreadable file, or missing
kernel support yields zeros rather than raising, so sampling never disturbs a
running job.
"""

from __future__ import annotations

import logging
import os
import socket
import struct
from dataclasses import dataclass

logger = logging.getLogger(__name__)

try:
    _CLK_TCK = os.sysconf("SC_CLK_TCK") or 100
    _PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") or 4096
except (ValueError, OSError):  # pragma: no cover - non-Linux
    _CLK_TCK, _PAGE_SIZE = 100, 4096

# ---- /proc/<pid>/io --------------------------------------------------------

# The four counters we track from /proc/<pid>/io.
_IO_KEYS = ("rchar", "wchar", "read_bytes", "write_bytes")


@dataclass(frozen=True)
class Sample:
    """One per-process reading: syscall + block-device bytes, socket bytes,
    cumulative CPU seconds, and resident memory."""

    rchar: int = 0
    wchar: int = 0
    read_bytes: int = 0
    write_bytes: int = 0
    sock_rx: int = 0
    sock_tx: int = 0
    cpu_seconds: float = 0.0
    rss_bytes: int = 0


def read_proc_io(pid: int) -> dict[str, int] | None:
    """The four `/proc/<pid>/io` counters, or None if the process is gone."""
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as f:
            values = {}
            for line in f:
                key, _, val = line.partition(":")
                key = key.strip()
                if key in _IO_KEYS:
                    values[key] = int(val.strip())
        return {k: values.get(k, 0) for k in _IO_KEYS}
    except (OSError, ValueError):
        return None


def read_proc_stat(pid: int) -> tuple[float, int] | None:
    """(cumulative_cpu_seconds, rss_bytes) for `pid`, or None if it's gone.

    From `/proc/<pid>/stat`: utime+stime (fields 14/15, in clock ticks) and rss
    (field 24, in pages). The comm field (2) may contain spaces/parens, so the
    numeric fields are read after the final ')'.
    """
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            data = f.read()
    except OSError:
        return None
    rparen = data.rfind(")")
    if rparen == -1:
        return None
    fields = data[rparen + 2 :].split()  # fields[0] = state (stat field 3)
    try:
        utime = int(fields[11])  # field 14
        stime = int(fields[12])  # field 15
        rss_pages = int(fields[21])  # field 24
    except (IndexError, ValueError):
        return None
    return (utime + stime) / _CLK_TCK, rss_pages * _PAGE_SIZE


# ---- host-wide (/proc, /sys, statvfs) --------------------------------------

# Block devices whose stats are noise for a backup server (pseudo/removable).
_SKIP_BLOCK = ("loop", "ram", "zram", "fd", "sr")


def read_stat_full() -> dict[str, object] | None:
    """One /proc/stat pass: aggregate + per-core jiffies, ctxt, proc counts.

    Returns {"total", "idle", "iowait", "cores": [(total, idle), ...],
    "ctxt", "procs_running", "procs_blocked"}; idle excludes iowait here so
    both busy% and iowait% can be derived from deltas. None on failure.
    """
    try:
        with open("/proc/stat", encoding="ascii") as f:
            lines = f.readlines()
    except OSError:
        return None
    out: dict[str, object] = {}
    cores: list[tuple[int, int]] = []
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        key = parts[0]
        if key == "cpu" or (key.startswith("cpu") and key[3:].isdigit()):
            try:
                vals = [int(x) for x in parts[1:]]
            except ValueError:
                continue
            if len(vals) < 5:
                continue
            total, idle, iowait = sum(vals), vals[3], vals[4]
            if key == "cpu":
                out["total"], out["idle"], out["iowait"] = total, idle, iowait
            else:
                cores.append((total, idle + iowait))  # busy% treats iowait as idle
        elif key == "ctxt" and len(parts) > 1 and parts[1].isdigit():
            out["ctxt"] = int(parts[1])
        elif key == "procs_running" and len(parts) > 1 and parts[1].isdigit():
            out["procs_running"] = int(parts[1])
        elif key == "procs_blocked" and len(parts) > 1 and parts[1].isdigit():
            out["procs_blocked"] = int(parts[1])
    out["cores"] = cores
    return out if "total" in out else None


def read_loadavg() -> tuple[float, float, float] | None:
    """(load1, load5, load15) from /proc/loadavg, or None."""
    try:
        with open("/proc/loadavg", encoding="ascii") as f:
            parts = f.read().split()
        return float(parts[0]), float(parts[1]), float(parts[2])
    except (OSError, IndexError, ValueError):
        return None


def read_meminfo_full() -> dict[str, int] | None:
    """Memory + swap detail from /proc/meminfo (bytes), or None.

    Keys: mem_total, mem_available, mem_used, mem_cached, swap_total,
    swap_used. Used = total − available (matches free(1)'s notion).
    """
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                key, _, val = line.partition(":")
                parts = val.split()
                if parts:
                    info[key.strip()] = int(parts[0]) * 1024  # kB → bytes
    except (OSError, ValueError):
        return None
    total, avail = info.get("MemTotal"), info.get("MemAvailable")
    if total is None or avail is None:
        return None
    swap_total = info.get("SwapTotal", 0)
    return {
        "mem_total": total,
        "mem_available": avail,
        "mem_used": max(0, total - avail),
        "mem_cached": info.get("Cached", 0) + info.get("Buffers", 0),
        "swap_total": swap_total,
        "swap_used": max(0, swap_total - info.get("SwapFree", 0)),
    }


def read_diskstats() -> list[dict[str, int | str]]:
    """Per-whole-device cumulative I/O counters from /proc/diskstats.

    Only devices listed in /sys/block (whole disks, incl. dm-/md/nbd) and not
    pseudo devices; sectors are converted to bytes (×512 — the /proc unit is
    fixed regardless of the device's real sector size). Empty list on failure.
    """
    try:
        wanted = {
            name
            for name in os.listdir("/sys/block")
            if not name.startswith(_SKIP_BLOCK)
        }
        with open("/proc/diskstats", encoding="ascii") as f:
            lines = f.readlines()
    except OSError:
        return []
    out: list[dict[str, int | str]] = []
    for line in lines:
        parts = line.split()
        if len(parts) < 14 or parts[2] not in wanted:
            continue
        try:
            v = [int(x) for x in parts[3:14]]
        except ValueError:
            continue
        out.append(
            {
                "device": parts[2],
                "reads": v[0],
                "read_bytes": v[2] * 512,
                "read_time_ms": v[3],
                "writes": v[4],
                "write_bytes": v[6] * 512,
                "write_time_ms": v[7],
                "in_flight": v[8],
                "io_time_ms": v[9],
                "weighted_io_time_ms": v[10],
            }
        )
    return out


def read_netdev() -> list[dict[str, int | str]]:
    """Per-interface cumulative rx/tx counters from /proc/net/dev (no `lo`)."""
    try:
        with open("/proc/net/dev", encoding="ascii") as f:
            lines = f.readlines()[2:]  # two header lines
    except OSError:
        return []
    out: list[dict[str, int | str]] = []
    for line in lines:
        name, _, rest = line.partition(":")
        iface = name.strip()
        parts = rest.split()
        if not iface or iface == "lo" or len(parts) < 12:
            continue
        try:
            v = [int(x) for x in parts]
        except ValueError:
            continue
        out.append(
            {
                "iface": iface,
                "rx_bytes": v[0],
                "rx_packets": v[1],
                "rx_errs": v[2],
                "rx_drop": v[3],
                "tx_bytes": v[8],
                "tx_packets": v[9],
                "tx_errs": v[10],
                "tx_drop": v[11],
            }
        )
    return out


def read_fs_usage(path: str | os.PathLike[str]) -> dict[str, int] | None:
    """statvfs usage + inodes for `path` (df semantics), or None."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    frsize = st.f_frsize or st.f_bsize
    return {
        "total_bytes": st.f_blocks * frsize,
        "used_bytes": (st.f_blocks - st.f_bfree) * frsize,
        "free_bytes": st.f_bavail * frsize,
        "inodes_total": st.f_files,
        "inodes_free": st.f_ffree,
    }


def service_stats() -> dict[str, float | int] | None:
    """This process's cumulative CPU seconds, RSS, and open fd count."""
    pid = os.getpid()
    stat = read_proc_stat(pid)
    if stat is None:
        return None
    try:
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        fds = 0
    return {"cpu_seconds": stat[0], "rss_bytes": stat[1], "fds": fds}


def read_cpu_times() -> tuple[int, int] | None:
    """Aggregate (total_jiffies, idle_jiffies) from /proc/stat's `cpu` line.

    Host CPU% is derived from the delta between two readings (idle covers
    idle+iowait). None on any read/parse failure.
    """
    try:
        with open("/proc/stat", encoding="ascii") as f:
            line = f.readline()
    except OSError:
        return None
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in parts[1:]]
    except ValueError:
        return None
    if len(vals) < 4:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


def read_meminfo() -> tuple[int, int] | None:
    """(mem_total_bytes, mem_used_bytes) from /proc/meminfo (used = total −
    available), or None on failure."""
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                key, _, val = line.partition(":")
                parts = val.split()
                if parts:
                    info[key.strip()] = int(parts[0]) * 1024  # kB → bytes
        total = info.get("MemTotal")
        avail = info.get("MemAvailable")
        if total is None or avail is None:
            return None
        return total, max(0, total - avail)
    except (OSError, ValueError):
        return None


# ---- inet_diag (SOCK_DIAG) netlink ----------------------------------------

_NETLINK_INET_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST = 0x01
_NLM_F_DUMP = 0x300
_NLMSG_DONE = 3
_NLMSG_ERROR = 2
_IPPROTO_TCP = 6
# idiag_ext bit requesting INET_DIAG_INFO (enum value 2 → bit 1).
_INET_DIAG_INFO_REQ = 1 << 1
_INET_DIAG_INFO = 2
# All TCP states.
_ALL_STATES = 0xFFFFFFFF

# inet_diag_msg: idiag_inode is the trailing u32 at offset 68 (4-byte header +
# 48-byte sockid + expires/rqueue/wqueue/uid = 16). Attributes start at 72.
_MSG_INODE_OFF = 68
_MSG_LEN = 72
# tcp_info offsets (stable since Linux ~4.9): tcpi_bytes_acked, then
# tcpi_bytes_received, both u64.
_TCPI_BYTES_ACKED_OFF = 120
_TCPI_BYTES_RECEIVED_OFF = 128
_TCPI_MIN_LEN = _TCPI_BYTES_RECEIVED_OFF + 8


def _socket_inodes(pid: int) -> set[int]:
    """The socket inode numbers held by `pid` (from /proc/<pid>/fd)."""
    inodes: set[int] = set()
    try:
        entries = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return inodes
    for name in entries:
        try:
            target = os.readlink(f"/proc/{pid}/fd/{name}")
        except OSError:
            continue
        if target.startswith("socket:["):
            try:
                inodes.add(int(target.removeprefix("socket:[").removesuffix("]")))
            except ValueError:
                continue
    return inodes


def _diag_dump(family: int, wanted: set[int]) -> tuple[int, int]:
    """Sum (bytes_received, bytes_acked) over `family` TCP sockets in `wanted`."""
    rx = tx = 0
    req = (
        struct.pack("=BBBBI", family, _IPPROTO_TCP, _INET_DIAG_INFO_REQ, 0, _ALL_STATES)
        + b"\x00" * 48
    )  # zeroed inet_diag_sockid → match any
    header = struct.pack(
        "=IHHII",
        16 + len(req),
        _SOCK_DIAG_BY_FAMILY,
        _NLM_F_REQUEST | _NLM_F_DUMP,
        1,
        0,
    )
    try:
        with socket.socket(
            socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_INET_DIAG
        ) as sock:
            sock.settimeout(1.0)
            sock.send(header + req)
            done = False
            while not done:
                buf = sock.recv(65536)
                if not buf:
                    break
                off = 0
                while off + 16 <= len(buf):
                    mlen, mtype, _flags, _seq, _pid = struct.unpack_from(
                        "=IHHII", buf, off
                    )
                    if mlen < 16 or off + mlen > len(buf):
                        break
                    if mtype in (_NLMSG_DONE, _NLMSG_ERROR):
                        done = True
                        break
                    body = buf[off + 16 : off + mlen]
                    r, t = _parse_diag_msg(body, wanted)
                    rx += r
                    tx += t
                    off += (mlen + 3) & ~3  # NLMSG_ALIGN
    except OSError as exc:
        logger.debug("inet_diag dump (family %d) failed: %s", family, exc)
        return 0, 0
    return rx, tx


def _parse_diag_msg(body: bytes, wanted: set[int]) -> tuple[int, int]:
    """(bytes_received, bytes_acked) if this msg's socket is wanted, else (0,0)."""
    if len(body) < _MSG_LEN:
        return 0, 0
    inode = struct.unpack_from("=I", body, _MSG_INODE_OFF)[0]
    if inode not in wanted:
        return 0, 0
    off = _MSG_LEN
    while off + 4 <= len(body):
        rta_len, rta_type = struct.unpack_from("=HH", body, off)
        if rta_len < 4 or off + rta_len > len(body):
            break
        if rta_type == _INET_DIAG_INFO:
            payload = body[off + 4 : off + rta_len]
            if len(payload) >= _TCPI_MIN_LEN:
                acked = struct.unpack_from("=Q", payload, _TCPI_BYTES_ACKED_OFF)[0]
                received = struct.unpack_from("=Q", payload, _TCPI_BYTES_RECEIVED_OFF)[
                    0
                ]
                return received, acked
            return 0, 0
        off += (rta_len + 3) & ~3  # RTA_ALIGN
    return 0, 0


def socket_totals(pid: int) -> tuple[int, int]:
    """Summed (bytes_received, bytes_acked) over all of `pid`'s TCP sockets.

    Best-effort: returns (0, 0) if the process has no sockets or the query
    fails. Covers both IPv4 and IPv6.
    """
    wanted = _socket_inodes(pid)
    if not wanted:
        return 0, 0
    rx = tx = 0
    for family in (socket.AF_INET, socket.AF_INET6):
        r, t = _diag_dump(family, wanted)
        rx += r
        tx += t
    return rx, tx


def sample(pid: int) -> Sample | None:
    """A full reading for `pid`, or None if its `/proc/<pid>/io` is gone."""
    io = read_proc_io(pid)
    if io is None:
        return None
    rx, tx = socket_totals(pid)
    stat = read_proc_stat(pid)
    cpu_seconds, rss_bytes = stat if stat is not None else (0.0, 0)
    return Sample(
        rchar=io["rchar"],
        wchar=io["wchar"],
        read_bytes=io["read_bytes"],
        write_bytes=io["write_bytes"],
        sock_rx=rx,
        sock_tx=tx,
        cpu_seconds=cpu_seconds,
        rss_bytes=rss_bytes,
    )
