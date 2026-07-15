"""Storage usage: the backup volume, and per-VM used bytes."""

from __future__ import annotations

import os
import pathlib
import shutil
from collections.abc import Iterator
from typing import Any


def volume_usage(backup_dir: pathlib.Path) -> dict[str, int]:
    # A repository dir may not exist yet (nothing backed up there); report the
    # filesystem of its nearest existing ancestor (the mount) rather than raise.
    p = pathlib.Path(backup_dir)
    while not p.exists() and p != p.parent:
        p = p.parent
    usage = shutil.disk_usage(str(p))
    return {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}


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
