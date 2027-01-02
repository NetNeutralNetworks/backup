"""A job as `JobManager` holds it, and what its parts pass around."""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TextIO

from ..util import utcnow_iso as _now
from .rbd import RbdRun

TERMINAL = {"succeeded", "failed", "cancelled", "skipped"}


@dataclass(frozen=True)
class _FailureClass:
    """A recognised virtnbdbackup/libvirt failure and how to react to it.

    `hint` becomes the job's error (an actionable message instead of a bare
    "exit code N"). `remediation` names an automatic one-shot recovery+retry the
    failure is worth (None = diagnostic only): "abort-retry" clears a stale block
    job with `domjobabort`; "clear-bitmap-retry" removes a dangling dirty bitmap;
    "reallocate-port-retry" moves the run to another NBD port.
    """

    name: str
    pattern: re.Pattern[str]
    hint: str
    remediation: str | None = None


# (kind, data) event; kind is "line" | "status" (data: str), "command"
# (data: {"phase", "argv"}), or "progress" (data: str — a redraw frame).
Event = tuple[str, Any]


def stored_commands(row: dict[str, Any]) -> list[dict[str, Any]]:
    """A history row's commands as {phase, argv, started_at}. A mount row may
    hold plain command lines instead; those are converted."""
    commands = json.loads(row["commands"]) if row.get("commands") else []
    return [
        c
        if isinstance(c, dict)
        else {
            "phase": "mount",
            "argv": str(c).split(),
            "started_at": row.get("created_at") or "",
        }
        for c in commands
    ]


class _Skipped(Exception):
    """A backup that is left out, with the reason."""


@dataclass
class _Plan:
    """What `_run` needs to run a job, from `_plan_backup` or `_plan_restore`."""

    argv: list[str]
    mkdirs: list[pathlib.Path]
    recover_preflight: bool = False
    nbd_host: str | None = None
    primary: "Callable[[TextIO | None], Awaitable[tuple[int, bool]]] | None" = None
    extra_phases: list[list[str]] = field(default_factory=list)
    finish: "Callable[[TextIO | None], Awaitable[None]] | None" = None


@dataclass
class Job:
    id: str
    uuid: str
    cluster: str
    kind: str  # "backup" | "restore" | "verify"
    # A backup's level once it is planned; until then the one asked for, or
    # the VM's type.
    level: str
    # The level a backup was asked for; None = by the VM's type.
    requested_level: str | None = None
    # Whether a backup found its VM and picked its chain (`_plan_backup`): one
    # that ends before has touched neither the hypervisor nor the chain.
    planned: bool = False
    # Whether the VM's previous job left its chain suspect (`_last_job_broken`).
    last_broken: bool = False
    # "virtnbd" | "rbd": what backs up the VM, or wrote the chain a restore or
    # verify reads. None for a job that ended before that was known.
    engine: str | None = None
    name: str | None = None  # last-known VM display name (informational)
    hypervisor: str | None = None
    # The identity that requested this job (RBAC audit): a user "via nc-backup-gateway",
    # a client cert CN, or "scheduler" for a scheduled run. None if unknown.
    requested_by: str | None = None
    # The backup repository this job reads from / writes to (name + resolved
    # dir). For a backup: the VM's write destination; for restore/verify: the
    # repository that holds the targeted chain. Keys the per-repository gate and
    # locates all of this job's on-disk paths (chain, checkpoints, logs).
    repository: str | None = None
    repository_dir: pathlib.Path | None = None
    status: str = "queued"
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    ended_at: str | None = None
    exit_code: int | None = None
    error: str | None = None
    nbd_port: int | None = None
    # A partial output dir this run created and may safely delete on failure/
    # cancel (a fresh chain / restore target — never a pre-existing chain).
    cleanup_output: pathlib.Path | None = None
    # Set when a backup process succeeded but its post-backup verify failed:
    # the job is `failed` + alerted, but the (fully written) chain is kept and
    # no hypervisor recovery runs — the tool exited cleanly, nothing to undo.
    verify_failed: bool = False
    # Set once hypervisor recovery has run for this job (e.g. by the SIGKILL
    # escalation), so the post-run handler doesn't run it a second time.
    recovered: bool = False
    # A cancelled inc/diff whose leaf checkpoint was surgically reverted so the
    # chain stays continuable: True → the next backup may continue an inc;
    # None → treated as broken (next backup is a full). Only ever set on cancel.
    chain_intact: bool | None = None
    # The chain's checkpoints (virtnbdbackup.* names) present *before* this run,
    # captured at submit for inc/diff. On a cancel, any checkpoint not in this
    # set was created by this run and is reverted. In-memory only (a crash mid-
    # cancel leaves the job `interrupted` → broken → full, which is safe).
    baseline_checkpoints: list[str] = field(default_factory=list)
    # Estimated bytes this backup will write; held as a reservation against the
    # backup volume (see JobManager._reservations) so concurrent backups can't
    # collectively overrun the free-space floor.
    reserved_bytes: int = 0
    # The chain dir a backup writes into ({repo}/{uuid}/{rotation}/{chain}),
    # kept so metrics finalize can dump+stat the chain without re-resolving.
    output_dir: pathlib.Path | None = None
    # The compression this backup was submitted with — recorded into the chain's
    # marker when it starts a new chain (full/copy).
    compress: bool = False
    compress_level: int | None = None
    compress_chunk_size: int | None = None
    # Whether this backup also covers raw (non-qcow2) disks; recorded into the
    # per-VM meta.json on success so an orphan's last-known identity is complete.
    raw: bool = False
    # Whether this backup runs the post-backup verify phase (per-VM setting,
    # copied at submit time).
    verify: bool = True
    # Set for a backup the Ceph RBD engine runs (see jobs/rbd.py).
    rbd: RbdRun | None = None
    # Bytes of the data streams an RBD job has finished (exports written,
    # imports read): the least its I/O totals can be. In memory only.
    streamed_bytes: int = 0
    # Once the backup finished, cancelling its verify must leave it intact.
    backup_complete: bool = False
    lines: list[str] = field(default_factory=list)
    # Read from the tool's log records as they stream (in-memory only): the
    # newest recognised failure, and whether virtnbdbackup skipped the run.
    failure: _FailureClass | None = None
    threshold_skipped: bool = False
    # The first error a tool logged; it may exit 0 all the same.
    logged_error: str | None = None
    commands: list[dict[str, Any]] = field(default_factory=list)  # {phase, argv}
    # Latest progress-bar redraw frame (tqdm), kept as a single value — never
    # accumulated — so a late subscriber sees the current bar once, not a flood.
    progress: str | None = None
    subscribers: set[asyncio.Queue[Event]] = field(default_factory=set)
    # Every process the job launched, in launch order; some run side by side.
    procs: list[asyncio.subprocess.Process] = field(default_factory=list)
    # The SIGKILL-escalation task a cancel starts; `_run` awaits it before
    # releasing the per-VM lock so its recovery can't race a new submit.
    kill_task: asyncio.Task[None] | None = None
    readers: set[asyncio.Task[int]] = field(default_factory=set)
    stuck: bool = False
    shutdown_requested: bool = False
    # The `_run` task. Held so a cancel of a not-yet-started job can interrupt
    # its blocking wait on the concurrency gates (it has no proc to signal).
    run_task: asyncio.Task[None] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def summary(self) -> dict[str, Any]:
        keys = (
            "id",
            "uuid",
            "name",
            "cluster",
            "hypervisor",
            "kind",
            "level",
            "engine",
            "status",
            "created_at",
            "started_at",
            "ended_at",
            "exit_code",
            "error",
            "requested_by",
            "chain_intact",
        )
        data = {k: getattr(self, k) for k in keys}
        data["commands"] = list(self.commands)
        return data
