"""Storage usage: the backup volume, and per-VM used bytes."""

from __future__ import annotations

import contextlib
import os
import pathlib
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

# Filesystem types whose I/O never reaches the local block layer, so
# /proc/<pid>/io read_bytes/write_bytes stay ~0 for them (see filesystem_info).
_NETWORK_FS = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "9p", "ceph", "afs", "ncpfs", "glusterfs"}
)

# A /sys/block device name we're willing to path-join. Rejects traversal and
# anything unexpected from hostile mountinfo content (fail closed).
_DEVICE_NAME = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class FilesystemInfo:
    fstype: str
    # True when the mount is backed by a local block device (source is a /dev/*
    # node and not a network fs), so physical read_bytes/write_bytes are
    # meaningful. False for NFS/CIFS/fuse/tmpfs/… where only syscall-level
    # counters (rchar/wchar) can approximate disk I/O.
    block_io: bool


@dataclass(frozen=True)
class DeviceInfo:
    fstype: str
    block_io: bool
    source: str | None  # mountinfo source, e.g. /dev/mapper/vg-backup
    device: str | None  # /sys/block name whose diskstats we sample, e.g. dm-0
    slaves: tuple[str, ...]  # dm/md underlying disks, best-effort, may be empty


def _unescape_mountinfo(field: str) -> str:
    """Decode mountinfo's octal escapes (\\040 space, \\011 tab, \\012 nl, \\134 \\)."""
    if "\\" not in field:
        return field
    out: list[str] = []
    i = 0
    while i < len(field):
        c = field[i]
        if c == "\\" and i + 3 < len(field) and field[i + 1 : i + 4].isdigit():
            out.append(chr(int(field[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _mount_for(path: str | os.PathLike[str]) -> tuple[str, str] | None:
    """(fstype, source) of the mount whose point is the longest prefix of `path`.

    Reads /proc/self/mountinfo. Returns None on any read/parse failure or when
    no mount matches, so callers fail closed.
    """
    target = os.path.realpath(path)
    best_len = -1
    best: tuple[str, str] | None = None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            for line in f:
                left, sep, right = line.partition(" - ")
                if not sep:
                    continue
                lf = left.split()
                rf = right.split()
                if len(lf) < 5 or len(rf) < 2:
                    continue
                mountpoint = _unescape_mountinfo(lf[4])
                if target == mountpoint or (
                    target.startswith(mountpoint.rstrip("/") + "/")
                    if mountpoint != "/"
                    else True
                ):
                    if len(mountpoint) > best_len:
                        best_len = len(mountpoint)
                        best = (rf[0], _unescape_mountinfo(rf[1]))
    except OSError:
        return None
    return best


def filesystem_info(path: str | os.PathLike[str]) -> FilesystemInfo:
    """Classify the filesystem backing `path` (via /proc/self/mountinfo).

    Reports fstype plus whether the mount is block-backed (local disk) versus a
    network share. On any read/parse failure, degrades to a non-block
    ('unknown') classification so callers fall back to the syscall-level
    approximation rather than trusting physical counters that may be wrong.
    """
    mount = _mount_for(path)
    if mount is None:
        return FilesystemInfo("unknown", False)
    fstype, source = mount
    block = source.startswith("/dev/") and fstype not in _NETWORK_FS
    return FilesystemInfo(fstype, block)


def backing_device(
    path: str | os.PathLike[str], *, sys_root: str = "/sys"
) -> DeviceInfo:
    """Resolve `path` to the /sys/block device whose diskstats cover it.

    Maps mount source → device number → the whole-disk /sys/block entry (a
    partition resolves to its parent disk). `slaves` lists the underlying disks
    of a dm/md device (one level, best-effort). Non-block mounts (NFS/CIFS/fuse/
    tmpfs/…) and any resolution failure yield device=None so per-device I/O is
    simply unavailable rather than wrong. `sys_root` is for tests.
    """
    mount = _mount_for(path)
    if mount is None:
        return DeviceInfo("unknown", False, None, None, ())
    fstype, source = mount
    block = source.startswith("/dev/") and fstype not in _NETWORK_FS
    if not block:
        return DeviceInfo(fstype, False, source, None, ())
    try:
        real = os.path.realpath(source)
        st = os.stat(real)
        dev = st.st_rdev
        major, minor = os.major(dev), os.minor(dev)
        block_link = os.path.realpath(
            os.path.join(sys_root, "dev", "block", f"{major}:{minor}")
        )
        # A partition dir carries a `partition` file; its parent is the disk.
        if os.path.exists(os.path.join(block_link, "partition")):
            device = os.path.basename(os.path.dirname(block_link))
        else:
            device = os.path.basename(block_link)
        if not _DEVICE_NAME.fullmatch(device):
            return DeviceInfo(fstype, block, source, None, ())
        slaves: tuple[str, ...] = ()
        with contextlib.suppress(OSError):
            names = sorted(
                n
                for n in os.listdir(os.path.join(sys_root, "block", device, "slaves"))
                if _DEVICE_NAME.fullmatch(n)
            )
            slaves = tuple(names)
        return DeviceInfo(fstype, block, source, device, slaves)
    except (OSError, ValueError):
        return DeviceInfo(fstype, block, source, None, ())


def volume_usage(backup_dir: pathlib.Path) -> dict[str, int]:
    # A repository dir may not exist yet (nothing backed up there); report the
    # filesystem of its nearest existing ancestor (the mount) rather than raise.
    p = pathlib.Path(backup_dir)
    while not p.exists() and p != p.parent:
        p = p.parent
    usage = shutil.disk_usage(str(p))
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
    }


def iter_files(path: str | os.PathLike[str]) -> Iterator[os.DirEntry[str]]:
    """Yield a DirEntry for every regular file under `path`, recursively.

    Uses `os.scandir` and the DirEntry's own is_dir/is_file (served from the
    directory read's d_type where the filesystem provides it), so each file
    costs at most one `stat()` — versus `Path.rglob()` + `is_file()` + `stat()`,
    which stats every file twice. That halving matters on NFS / spinning disks,
    where each stat is a round trip and the walk competes with running backups.
    Missing/unreadable directories are skipped rather than raising.
    """
    stack = [os.fspath(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            yield entry
                    except OSError:
                        continue  # entry vanished mid-walk (e.g. rotation)
        except OSError:
            continue  # dir vanished / unreadable — skip it


def dir_size(path: str | os.PathLike[str]) -> int:
    """Total bytes of all regular files under `path` (one stat per file).

    Entries that vanish between listing and stat (e.g. rotation/prune racing
    the walk) are skipped, so a snapshot never fails on concurrent churn.
    """
    total = 0
    for entry in iter_files(path):
        try:
            total += entry.stat().st_size
        except OSError:
            continue  # entry vanished mid-walk
    return total


def vm_usage(backup_dir: pathlib.Path, uuid: str) -> int:
    root = pathlib.Path(backup_dir) / uuid
    if not root.is_dir():
        return 0
    return dir_size(root)


def vm_storage(backup_dir: pathlib.Path, uuid: str) -> dict[str, Any]:
    return {"uuid": uuid, "used_bytes": vm_usage(backup_dir, uuid)}
