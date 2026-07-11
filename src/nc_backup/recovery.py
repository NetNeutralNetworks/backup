"""Conservative hypervisor cleanup for a VM UUID, via `virsh`.

Killing (or losing) a `virtnbdbackup` run leaves state on the hypervisor that
blocks the next backup: the domain's state-change lock and a leftover
`virtnbdbackup.*` checkpoint. It can also leave a partial output dir and a stale
`/var/tmp/virtnbdbackup.*` socket/scratch file on the backup server. `recover`
clears these:

1. Resolve which hypervisor currently defines the domain (discovery).
2. `virsh domjobabort <domain>` — release the state-change lock.
3. `virsh checkpoint-delete <domain> --checkpointname <cp> --metadata` for any
   leftover `virtnbdbackup.*` checkpoint (metadata only — never touches the
   qcow2 bitmaps, left to virtnbdbackup >=2.30's auto-fallback-to-full).
4. Remove a partial output dir (only when the caller knows it is safe — a fresh
   chain, never an existing one whose earlier backups are still good).
5. Remove stale `{scratch_dir}/virtnbdbackup.*` socket/scratch files. These are
   NOT namespaced per domain, so the caller must only pass `scratch_dir` when no
   other backup/restore could be using it (the JobManager passes None while
   another job is active).

Idempotent and best-effort: missing lock/checkpoint/domain are all fine, so it
is safe to call pre-flight. Every executed command is handed to the optional
`record` callback so the JobManager can attribute it to the job (phase
"recovery").
"""

from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import discovery
from .config import Hypervisor
from .discovery import (
    DomainAmbiguous,
    DomainNotFound,
    HostKeyUnverified,
    Recorder,
    Runner,
)

logger = logging.getLogger(__name__)

_CHECKPOINT_PREFIX = "virtnbdbackup"


@dataclass
class RecoveryResult:
    """What `recover` did, for the job record + operator visibility."""

    ok: bool = True  # False only if a step raised unexpectedly
    domain: str | None = None  # resolved domain name, or None if not located
    hypervisor: str | None = None
    steps: list[str] = field(default_factory=list)  # human-readable notes


def _virsh(
    virsh_command: str,
    uri: str,
    args: list[str],
    runner: Runner,
    record: Recorder | None,
) -> subprocess.CompletedProcess[str]:
    argv = shlex.split(virsh_command) + ["-c", uri, *args]
    if record is not None:
        record(argv)
    return runner(argv)


def recover(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    *,
    virsh_command: str = "virsh",
    scratch_dir: Path | None = None,
    output_dir: Path | None = None,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: Path | None = None,
) -> RecoveryResult:
    """Clear leftover backup state for `uuid`. Never raises for expected misses."""
    runner = discovery._resolve_runner(runner, timeout)
    result = RecoveryResult()

    # 1. Locate the domain. If it isn't defined anywhere (or is ambiguous, or
    #    a host's SSH key isn't trusted), we can't run the on-host virsh steps
    #    — but filesystem cleanup still runs.
    location = None
    try:
        location = discovery.locate(
            hypervisors, uuid, virsh_command, runner=runner, record=record,
            ssh_dir=ssh_dir,
        )
    except (DomainNotFound, DomainAmbiguous, HostKeyUnverified) as exc:
        result.steps.append(f"skipped host cleanup: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - defensive
        result.ok = False
        result.steps.append(f"discovery failed: {exc}")

    if location is not None:
        result.domain = location.name
        result.hypervisor = location.hypervisor.name
        uri = discovery.resolve_uri(location.hypervisor, ssh_dir)
        domain = location.name
        try:
            _abort_job(virsh_command, uri, domain, runner, record, result)
            _delete_checkpoints(virsh_command, uri, domain, runner, record, result)
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
            result.ok = False
            result.steps.append(f"virsh cleanup error: {exc}")

    # 4. Partial output dir (caller vouches it is safe to remove).
    if output_dir is not None and output_dir.exists():
        try:
            shutil.rmtree(output_dir)
            result.steps.append(f"removed partial output {output_dir}")
        except OSError as exc:
            result.ok = False
            result.steps.append(f"could not remove {output_dir}: {exc}")

    # 5. Stale scratch/socket files on the backup server.
    if scratch_dir is not None:
        _clear_scratch(scratch_dir, uuid, result)

    return result


def _abort_job(
    virsh_command: str,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
) -> None:
    proc = _virsh(virsh_command, uri, ["domjobabort", domain], runner, record)
    if proc.returncode == 0:
        result.steps.append(f"aborted active job on {domain}")
    # A non-zero rc (no active job) is the common, expected case — not an error.


def _delete_checkpoints(
    virsh_command: str,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
) -> None:
    listing = _virsh(
        virsh_command, uri, ["checkpoint-list", domain, "--name"], runner, record
    )
    if listing.returncode != 0:
        return
    names = [
        line.strip()
        for line in listing.stdout.splitlines()
        if line.strip().startswith(_CHECKPOINT_PREFIX)
    ]
    for name in names:
        proc = _virsh(
            virsh_command,
            uri,
            ["checkpoint-delete", domain, "--checkpointname", name, "--metadata"],
            runner,
            record,
        )
        if proc.returncode == 0:
            result.steps.append(f"deleted checkpoint {name}")


def _clear_scratch(scratch_dir: Path, uuid: str, result: RecoveryResult) -> None:
    try:
        stale = list(scratch_dir.glob(f"{_CHECKPOINT_PREFIX}.*"))
    except OSError:  # pragma: no cover - defensive
        return
    for entry in stale:
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            result.steps.append(f"removed stale scratch {entry}")
        except OSError as exc:  # pragma: no cover - defensive
            result.steps.append(f"could not remove {entry}: {exc}")
