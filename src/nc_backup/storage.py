"""Storage usage: the backup volume, and per-VM used bytes."""

from __future__ import annotations

import pathlib
import shutil
from typing import Any


def volume_usage(backup_dir: pathlib.Path) -> dict[str, int]:
    usage = shutil.disk_usage(str(backup_dir))
    return {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}


def vm_usage(backup_dir: pathlib.Path, uuid: str) -> int:
    root = pathlib.Path(backup_dir) / uuid
    if not root.is_dir():
        return 0
    return sum(f.stat().st_size for f in root.rglob("*") if f.is_file())


def vm_storage(backup_dir: pathlib.Path, uuid: str) -> dict[str, Any]:
    return {"uuid": uuid, "used_bytes": vm_usage(backup_dir, uuid)}
