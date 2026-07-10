"""Browse and delete available backups from the filesystem.

Filesystem-derived (never the SQLite history), so it works even if `jobs.db` is
gone. Layout under a VM: `{backup_dir}/{uuid}/{rotation}/{chain}/` plus reserved
`checkpoints/` and `logs/` dirs (skipped). Each chain (a full + its increments)
is a self-contained, independently deletable unit.
"""

from __future__ import annotations

import datetime
import pathlib
import shlex
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# Non-backup dirs living alongside rotation periods under {uuid}/.
_RESERVED = {"checkpoints", "logs"}


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)


def _iso(mtime: float) -> str:
    return datetime.datetime.fromtimestamp(mtime, datetime.UTC).isoformat()


def _dir_size(path: pathlib.Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def chain_path(backup_dir: pathlib.Path, uuid: str, rotation: str, chain: str) -> pathlib.Path:
    return pathlib.Path(backup_dir) / uuid / rotation / chain


def list_chains(backup_dir: pathlib.Path, uuid: str) -> list[dict[str, Any]]:
    """All chains for a VM, newest first (fast — filesystem metadata only)."""
    root = pathlib.Path(backup_dir) / uuid
    chains: list[dict[str, Any]] = []
    if not root.is_dir():
        return chains
    for period in root.iterdir():
        if not period.is_dir() or period.name in _RESERVED:
            continue
        for chain in period.iterdir():
            if not chain.is_dir():
                continue
            files = [f for f in chain.iterdir() if f.is_file()]
            chains.append(
                {
                    "rotation": period.name,
                    "chain": chain.name,
                    "size_bytes": sum(f.stat().st_size for f in files),
                    "points": sum(1 for f in files if f.name.endswith(".data")),
                    "modified": _iso(chain.stat().st_mtime),
                }
            )
    chains.sort(key=lambda c: (c["rotation"], c["chain"]), reverse=True)
    return chains


def chain_detail(
    backup_dir: pathlib.Path,
    uuid: str,
    rotation: str,
    chain: str,
    restore_command: str = "virtnbdrestore",
    *,
    runner: Runner = _default_runner,
) -> dict[str, Any] | None:
    """Per-chain detail: file listing + authoritative `virtnbdrestore -o dump`."""
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return None
    files = sorted(
        (
            {"name": f.name, "size_bytes": f.stat().st_size}
            for f in cdir.iterdir()
            if f.is_file()
        ),
        key=lambda f: f["name"],
    )
    dump: str | None = None
    try:
        result = runner(shlex.split(restore_command) + ["-i", str(cdir), "-o", "dump"])
        dump = result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        dump = None
    return {"rotation": rotation, "chain": chain, "files": files, "dump": dump}


def delete_chain(backup_dir: pathlib.Path, uuid: str, rotation: str, chain: str) -> bool:
    """Delete a whole chain folder; returns False if it doesn't exist."""
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return False
    shutil.rmtree(cdir)
    period = cdir.parent  # drop the rotation-period dir if now empty
    if period.is_dir() and not any(period.iterdir()):
        period.rmdir()
    return True


def count_chains(backup_dir: pathlib.Path, uuid: str) -> int:
    return len(list_chains(backup_dir, uuid))
