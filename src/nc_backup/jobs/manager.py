"""Job manager: run backups/restores as async subprocesses, one per VM.

Owns the per-UUID mutual exclusion (a backup and a restore for the same VM
never overlap), NBD-port allocation, live output pub/sub for SSE streaming,
clean cancellation (SIGTERM grace → SIGKILL + hypervisor recovery), failure
recovery/alerting, and durable history via the SQLite `JobStore`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import datetime
import functools
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import signal
import threading
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, BinaryIO, TextIO
from urllib.parse import urlsplit

from ..config import (
    AppConfig,
    BackupRepository,
    BackupType,
    Cluster,
    Hypervisor,
    Vm,
    qemu_ssh_dir,
    qemu_tls_dir,
    state_dir,
)
from ..hypervisor import discovery, hostkeys, recovery
from ..metrics.store import MetricsStore
from ..repository import catalog
from ..store import JobStore
from ..util import offer_drop_oldest, replay_then_follow
from ..util import utcnow_iso as _now
from . import cloudstack as cs_jobs
from .engine import (
    ANSI_RE,
    PROGRESS_RE,
    BackupSpec,
    LogRecord,
    RestoreSpec,
    build_backup_argv,
    build_local_chain_argv,
    build_restore_argv,
    chain_dir_name,
    iter_output,
    parse_log_record,
    redact_argv,
    rotation_dir_name,
    with_nbd_port,
)
from .errors import JobConflict, JobError
from .metrics import JobMetricsMixin, _ResourceSampler
from .notifications import Notifier
from .rbd import RbdJobsMixin, RbdRestore, RbdRun, rbd_disks
from .space import JobSpaceMixin

logger = logging.getLogger(__name__)

TERMINAL = {"succeeded", "failed", "cancelled", "skipped"}
# virtnbdbackup's log message when an increment is below --threshold (exit 0,
# no data written). Its text is the only signal that a backup was skipped.
_SKIPPED_RE = re.compile(r"skipping backup", re.IGNORECASE)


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


# Matched (in order) against each message a backup/restore logs, to turn a
# failure's exit code into an actionable reason — and, for the remediable cases, to
# drive a single automatic recovery + retry. Mirrors how virsh host-key errors
# are classified in hypervisor/discovery.py. See the virtnbdbackup troubleshooting docs.
_FAILURE_CLASSES: tuple[_FailureClass, ...] = (
    _FailureClass(
        name="state-change-lock",
        pattern=re.compile(r"cannot acquire state change lock", re.IGNORECASE),
        hint=(
            "libvirt state-change lock held by a stale block job; an automatic "
            "domjobabort + retry did not clear it — check 'virsh domjobinfo' on "
            "the hypervisor for an operation still in progress (e.g. a live "
            "migration or another backup)"
        ),
        remediation="abort-retry",
    ),
    _FailureClass(
        name="qcow2-v2",
        pattern=re.compile(r"dirty bitmaps in qcow2 v2 files", re.IGNORECASE),
        hint=(
            "disk image is qcow2 v2, which cannot store the dirty bitmaps that "
            "full/incremental backups require; convert the image to qcow3 "
            "('qemu-img amend -o compat=1.1 <image>') or set this VM's backup "
            "type to 'copy'"
        ),
    ),
    _FailureClass(
        name="backup-features-unsupported",
        pattern=re.compile(r"does not support required backup features", re.IGNORECASE),
        hint=(
            "the hypervisor's libvirt does not expose the features required for "
            "full/incremental backups; enable them (see the virtnbdbackup docs "
            "on libvirt < 7.6.0) or set this VM's backup type to 'copy'"
        ),
    ),
    _FailureClass(
        name="dangling-bitmap",
        pattern=re.compile(r"Bitmap already exists", re.IGNORECASE),
        hint=(
            "a qcow2 dirty bitmap exists with no matching libvirt checkpoint and "
            "could not be removed automatically; clear the virtnbdbackup.* bitmap "
            "(running VM: 'virsh qemu-monitor-command <dom> block-dirty-bitmap-"
            "remove'; shut off: 'qemu-img bitmap --remove <image> <bitmap>') then "
            "run a fresh full backup"
        ),
        remediation="clear-bitmap-retry",
    ),
    _FailureClass(
        name="bitmap-inconsistency",
        pattern=re.compile(r"Bitmap inconsistency detected", re.IGNORECASE),
        hint=(
            "broken bitmap chain; virtnbdbackup normally falls back to a full "
            "automatically — if this recurs, delete the VM's checkpoints with "
            "'virsh checkpoint-delete <domain> --checkpointname <cp> --metadata' "
            "and run a fresh full backup"
        ),
    ),
    _FailureClass(
        name="checkpoint-not-in-backing-chain",
        pattern=re.compile(r"not found in backing chain", re.IGNORECASE),
        hint=(
            "libvirt has checkpoints whose qcow2 bitmaps no longer exist; remove "
            "them with 'virsh checkpoint-delete <domain> --checkpointname <cp> "
            "--metadata' and run a fresh full backup"
        ),
    ),
    _FailureClass(
        name="checkpoint-redefine",
        pattern=re.compile(
            r"missing or broken bitmap|Failed to redefine checkpoints", re.IGNORECASE
        ),
        hint=(
            "virtnbdbackup could not redefine a saved checkpoint — its dirty "
            "bitmap is missing or broken (e.g. a qcow2 v2 image, which cannot "
            "store bitmaps, or a checkpoint left by an earlier full). Use backup "
            "type 'copy' for images that can't store bitmaps; for a chained VM, "
            "remove the VM's checkpoints directory and run a fresh full"
        ),
    ),
    # Before apparmor-socket: libvirt reports a busy TCP port as "Failed to bind
    # socket to <ip>:<port>: Address already in use", which that class's pattern
    # also matches — first match wins, so this must come first.
    _FailureClass(
        name="nbd-port-in-use",
        pattern=re.compile(r"address already in use", re.IGNORECASE),
        hint=(
            "the NBD data-channel port was already in use on the hypervisor, and a "
            "retry on a freshly probed port failed the same way; look for a "
            "stranded qemu-nbd/nbdkit listener on the hypervisor, or widen "
            "system.nbd_port_first/nbd_port_last"
        ),
        remediation="reallocate-port-retry",
    ),
    _FailureClass(
        name="apparmor-socket",
        pattern=re.compile(r"Failed to bind socket", re.IGNORECASE),
        hint=(
            "qemu could not create its NBD socket under /var/tmp (an apparmor "
            "denial on the hypervisor); allow '/var/tmp/virtnbdbackup.* rw' in "
            "the libvirt-qemu apparmor profile and reload apparmor (see "
            "virtnbdbackup troubleshooting)"
        ),
    ),
)

# How long to wait for the connect probe that tests whether a candidate NBD port
# already has a listener on the hypervisor. Short: it's a LAN round-trip, and a
# port that neither accepts nor refuses is treated as free (see _nbd_port_free).
_NBD_PROBE_TIMEOUT = 2.0
_CANCEL_GRACE_SECONDS = 60.0
# Finished jobs kept in the live registry for cheap detail/stream replay;
# older ones are evicted (their record + log live on in the store / on disk).
_MAX_PLANNING = 8  # backups finding their VM at once
_FINISHED_JOBS_KEPT = 100
# Per-subscriber buffer bounds. A stalled SSE reader gets the oldest events
# dropped instead of growing its queue without limit.
_SUBSCRIBER_BUFFER = 2048
_EVENT_BUFFER = 256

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
    """What `_run` needs to run a backup, from `_plan_backup`."""

    argv: list[str]
    mkdirs: list[pathlib.Path]
    recover_preflight: bool = False
    nbd_host: str | None = None
    primary: "Callable[[TextIO | None], Awaitable[tuple[int, bool]]] | None" = None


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
    # The job's phase is a series of steps (`_run`'s `primary`) that stops
    # between them when cancelled; its task is never cancelled once started.
    stepwise: bool = False
    lines: list[str] = field(default_factory=list)
    # Read from the tool's log records as they stream (in-memory only): the
    # newest recognised failure, and whether virtnbdbackup skipped the run.
    failure: _FailureClass | None = None
    threshold_skipped: bool = False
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


class JobManager(
    JobMetricsMixin, JobSpaceMixin, RbdJobsMixin, cs_jobs.CloudStackJobsMixin
):
    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        *,
        notifier: Notifier | None = None,
        recover: Callable[..., recovery.RecoveryResult] | None = None,
        metrics: Callable[[], MetricsStore | None] | None = None,
        bus: Any | None = None,
    ) -> None:
        self._config = config_getter
        self._jobs: dict[str, Job] = {}  # live jobs (this process)
        self._active: dict[str, str] = {}  # uuid -> job_id
        # Estimated bytes reserved by non-terminal backups
        # (job_id -> (repository_name, bytes)), summed PER REPOSITORY by the
        # free-space guard so concurrent/queued backups to the same repository
        # reserve collectively. Released when the job reaches a terminal state.
        self._reservations: dict[str, tuple[str | None, int]] = {}
        self._used_ports: set[int] = set()
        self._events: set[asyncio.Queue[dict[str, Any]]] = (
            set()
        )  # global lifecycle stream
        # Audit stream. Rows are recorded from sync request handlers (threadpool),
        # so fan-out hops to the loop via call_soon_threadsafe (see _emit_audit).
        self._audit_events: set[asyncio.Queue[dict[str, Any]]] = set()
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        # Failure alerts and conservative hypervisor cleanup. Both are
        # injectable so tests can substitute mocks.
        self.notifier = notifier if notifier is not None else Notifier(config_getter)
        self._recover = recover if recover is not None else recovery.recover
        # Metrics store getter (lazy; None when metrics are disabled/unavailable).
        # Used for resource sampling, per-backup summaries, and the vm_state
        # read-model. All writes are best-effort and never fail a job.
        self._metrics = metrics if metrics is not None else (lambda: None)
        # Live-sample fan-out (SSE /metrics/stream); publishes are loop-side.
        self._bus = bus
        workers = config_getter().config.system.max_workers or (os.cpu_count() or 4)
        self._sem = asyncio.Semaphore(workers)
        # Backups planned at once: each logs in to its cluster's hosts.
        self._planning = asyncio.Semaphore(_MAX_PLANNING)
        # Per-hypervisor concurrent-backup cap. One semaphore per hypervisor
        # name, created lazily at that hv's effective limit and fixed for the
        # process lifetime (like max_workers — a limit change needs a restart).
        self._hv_sems: dict[str, asyncio.Semaphore] = {}
        # Per-repository concurrent-backup cap. One semaphore per repository name
        # at its configured max_concurrent (default 4), fixed for the process.
        self._repo_sems: dict[str, asyncio.Semaphore] = {}
        # Durable history — created lazily on first use (once a backup dir exists),
        # so merely constructing the app never touches the filesystem.
        self._store: JobStore | None = None
        self._store_initialized = False
        self._store_init_lock = threading.Lock()
        # All job-row writes go through this single-thread executor: off the
        # event loop (a commit is an fsync) while keeping writes in FIFO order.
        self._store_writer = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="jobstore"
        )

    def _job_store(self) -> JobStore | None:
        with self._store_init_lock:
            if not self._store_initialized:
                self._store_initialized = True
                db_path = state_dir() / "history.db"
                try:
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    self._store = JobStore(db_path)
                    # A prior crash left jobs "active" — surface it, or the
                    # interrupted runs would only be discoverable in history.
                    interrupted = self._store.recover_orphans()
                    if interrupted:
                        logger.warning(
                            "marked %d job(s) from a previous run as interrupted",
                            interrupted,
                        )
                except OSError as exc:
                    # A missing/unwritable state dir must not take the API down;
                    # history simply degrades to the in-memory registry.
                    logger.error(
                        "job store unavailable at %s: %s; history disabled",
                        db_path,
                        exc,
                    )
                    self._store = None
        return self._store

    @property
    def store(self) -> JobStore | None:
        """The history DB; None when it can't be opened."""
        return self._job_store()

    def record_audit(
        self,
        actor: str,
        mechanism: str,
        action: str,
        target: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append an audit row (no-op if the history DB is unavailable)."""
        store = self._job_store()
        if store is None:
            return
        try:
            row = store.record_audit(actor, mechanism, action, target, detail)
        except Exception:  # pragma: no cover - audit must never break an action
            logger.exception("could not record audit row for %s", action)
            return
        self._emit_audit(row)  # best-effort live fan-out to /audit/stream

    def list_audit(self, **kwargs: Any) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.list_audit(**kwargs) if store is not None else []

    # ---- one-off (future) backups -----------------------------------------
    # Thin pass-throughs so the scheduler/router reach persistence through the
    # JobManager (the single owner of the store) rather than the store directly.

    def add_oneoff(self, *rows: dict[str, Any]) -> None:
        store = self._job_store()
        if store is None:
            raise RuntimeError("history store unavailable; cannot schedule backups")
        store.add_oneoff(*rows)

    def list_oneoff(
        self, *, status: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.list_oneoff(status=status, limit=limit) if store else []

    def get_oneoff(self, oneoff_id: str) -> dict[str, Any] | None:
        store = self._job_store()
        return store.get_oneoff(oneoff_id) if store else None

    def claim_oneoff(self, oneoff_id: str) -> bool:
        store = self._job_store()
        return bool(store and store.claim_oneoff(oneoff_id))

    def set_oneoff_status(
        self, oneoff_id: str, status: str, *, job_id: str | None = None
    ) -> None:
        store = self._job_store()
        if store is not None:
            store.set_oneoff_status(oneoff_id, status, job_id=job_id)

    def cancel_oneoff(self, oneoff_id: str) -> bool:
        store = self._job_store()
        return bool(store and store.cancel_oneoff(oneoff_id))

    # ---- lookups -----------------------------------------------------------

    def get(self, job_id: str) -> Job | None:
        """The live in-memory Job (for streaming/cancel), or None."""
        return self._jobs.get(job_id)

    def record(self, job_id: str) -> dict[str, Any] | None:
        """A job summary from memory (live) or the store (history); None if unknown."""
        job = self._jobs.get(job_id)
        if job is not None:
            return job.summary()
        store = self._job_store()
        if store is None:
            return None
        row = store.get(job_id)
        if row is not None:
            row["commands"] = stored_commands(row)
        return row

    def live_counts(self) -> dict[str, int]:
        """This process's live jobs by state (running/queued gauges)."""
        counts = {"running": 0, "queued": 0, "cancelling": 0}
        for job in self._jobs.values():
            if job.status in counts:
                counts[job.status] += 1
        return counts

    # Store aggregates surfaced for the metrics endpoints (the JobStore is
    # internal to the manager; these run one GROUP-BY each, no history pull).

    def job_counts(self) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.counts_by_status() if store is not None else []

    def success_rates(
        self, kind: str = "backup", window: int = 20, uuid: str | None = None
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.vm_success_rates(kind, window, uuid) if store is not None else []

    def success_series(
        self,
        kind: str = "backup",
        *,
        since: str | None = None,
        bucket: int = 86400,
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return (
            store.success_series(kind, since=since, bucket=bucket)
            if store is not None
            else []
        )

    def queue_waits(self, kind: str = "backup") -> dict[str, float] | None:
        store = self._job_store()
        return store.queue_wait_seconds(kind) if store is not None else None

    def history(self, **filters: Any) -> list[dict[str, Any]]:
        """Newest-first job history (from the store; in-memory fallback)."""
        store = self._job_store()
        if store is not None:
            rows = store.query(**filters)
            for row in rows:  # lean list — commands only in per-job detail
                row.pop("commands", None)
            return rows
        jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        limit = filters.get("limit") or 50
        summaries = [j.summary() for j in jobs[:limit]]
        for s in summaries:
            s.pop("commands", None)
        return summaries

    def _log_path(self, uuid: str, job_id: str) -> pathlib.Path | None:
        # Logs are operational artifacts kept under state_dir (like the job DB),
        # so a historical read locates them by uuid+job_id without knowing which
        # repository the job wrote to.
        return state_dir() / "logs" / uuid / f"{job_id}.log"

    async def _persist_job(self, job: Job) -> None:
        """Write the job's current state to the store, off the event loop. The row
        is snapshotted inside the single writer thread, so however concurrent
        persists interleave, a stale snapshot can never overwrite a newer one."""
        await self.persist_row(
            lambda: job.summary() | {"requested_level": job.requested_level}
        )

    async def persist_row(self, snapshot: Callable[[], dict[str, Any]]) -> None:
        """Persist an arbitrary history row (e.g. a mount) via the same single
        writer + store as jobs, so it lands in `/jobs` history and survives a
        restart. `snapshot` is called inside the writer thread for a fresh view."""

        def write() -> None:
            store = self._job_store()
            if store is None:
                return
            row = snapshot()
            row["commands"] = json.dumps(row.get("commands") or [])
            store.upsert(row)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

    async def persist_log(self, uuid: str, job_id: str, text: str) -> None:
        """Write the full on-disk log for an arbitrary history row (e.g. a mount)
        to the same per-VM logs dir backup/restore jobs use, so `read_log` and
        the `replay` stream serve it — and it survives eviction/restart like any
        other job's output. Best-effort: a write failure must never fail a mount."""

        def write() -> None:
            path = self._log_path(uuid, job_id)
            if path is None:
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            except OSError as exc:  # pragma: no cover - best effort
                logger.warning("could not write log for %s: %s", job_id, exc)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

    def _add_command(self, job: Job, phase: str, argv: list[str]) -> dict[str, Any]:
        """Record + broadcast an executed command (kept separate from output).

        Returns the recorded entry — `_exec_phase` stamps `duration_seconds`
        onto it in place when the phase exits (job.commands holds the same dict).
        """
        entry: dict[str, Any] = {
            "phase": phase,
            "argv": redact_argv(argv),
            "started_at": _now(),
        }
        self._publish(job, "command", entry)
        return entry

    def _emit_event(self, event_type: str, job: Job) -> None:
        summary = job.summary()
        if not self._config().config.api.expose_commands:
            summary.pop("commands", None)
        payload = {"type": event_type, "job": summary}
        for queue in list(self._events):
            offer_drop_oldest(queue, payload)

    def _emit_audit(self, row: dict[str, Any]) -> None:
        """Fan an audit row out to /audit/stream subscribers (thread-safe).

        record_audit runs in a sync handler (threadpool), so schedule the actual
        enqueue on the event loop — asyncio.Queue is not thread-safe.
        """
        loop = self._loop
        if loop is None:  # no loop yet ⇒ no subscribers possible
            return
        payload = {"type": "audit", "row": row}
        loop.call_soon_threadsafe(self._fanout_audit, payload)

    def _fanout_audit(self, payload: dict[str, Any]) -> None:
        for queue in list(self._audit_events):
            offer_drop_oldest(queue, payload)

    # ---- submission --------------------------------------------------------

    async def submit_backup(
        self,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        *,
        requested_by: str | None = None,
        skip_reason: Callable[[Exception], str | None] | None = None,
        resumed: dict[str, Any] | None = None,
    ) -> Job:
        """Queue a backup and return at once. The job itself finds its VM,
        lists its disks and picks its chain (`_plan_backup`): what keeps it
        from starting makes it a failed job, or a skipped one when
        `skip_reason` has a reason for that error. `resumed` is the row of a
        backup a previous process left queued, taken up under its id."""
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        # The VM's backups go to its repository (else the default).
        repo = self._config().repository_for(vm)
        job = Job(
            id=resumed["id"] if resumed else uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=level or str(vm.type),
            requested_level=level,
            requested_by=requested_by,
            repository=repo.name if repo else None,
            repository_dir=repo.dir if repo else None,
            compress=vm.compress,
            compress_level=vm.compress_level,
            raw=vm.raw,
            verify=vm.verify,
        )
        if resumed:
            job.created_at = resumed["created_at"]
        # Taken before the first await, so a second submit for the VM is refused.
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        try:
            # Read before this job is recorded as more than queued, so it
            # tells of the previous one. Off the loop: it's a SQLite read.
            job.last_broken = await asyncio.to_thread(
                self._last_job_broken, vm.uuid, job.id
            )
            await self._persist_job(job)
        except BaseException:
            # Even a cancellation must release the VM, or it wedges as "busy".
            self._active.pop(vm.uuid, None)
            self._jobs.pop(job.id, None)
            raise
        self._emit_event("job.queued", job)
        plan = functools.partial(
            self._plan_backup, job, cluster, vm, level, skip_reason
        )
        job.run_task = asyncio.create_task(self._run(job, [], [], "backup", plan=plan))
        return job

    async def _plan_backup(
        self,
        job: Job,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        skip_reason: Callable[[Exception], str | None] | None,
    ) -> _Plan:
        """Find the VM, list its disks, pick the chain and the level and
        estimate the size; fills in the job. What stops it raises JobError, or
        _Skipped when `skip_reason` has a reason."""
        cfg = self._config()
        repo_dir = job.repository_dir
        probes: list[list[str]] = []
        try:
            if repo_dir is None:
                raise ValueError("no backup repository is configured")
            location = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
                first=await asyncio.to_thread(self._last_host, vm.uuid),
            )
            self._record_discovery(cluster.name, vm.uuid, location)
            all_disks = await asyncio.to_thread(
                discovery.list_disks,
                location.hypervisor,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
            # "Back up only these disks" → exclude the complement (virtnbdbackup
            # --include is single-disk; --exclude takes a list).
            wanted = set(vm.disks)
            exclude_disks = [d.dev for d in all_disks if wanted and d.dev not in wanted]
            # The disks pick the engine: all Ceph RBD → rbd, none → virtnbd.
            # A VM with both is refused, whatever `disks` selects.
            images = {
                dev: image
                for dev, image in rbd_disks(all_disks).items()
                if dev not in exclude_disks
            }
            now = datetime.datetime.now(datetime.UTC)
            # Was the VM's last run broken? Drives both pre-flight recovery
            # and the new-chain decision.
            preflight = job.last_broken
            spec: BackupSpec | None = None
            run: RbdRun | None = None
            baseline_checkpoints: list[str] = []
            if images:
                output_dir, eff_level, run, reserved = await asyncio.to_thread(
                    self._rbd_plan,
                    vm,
                    level,
                    location.hypervisor,
                    images,
                    now,
                    preflight,
                    repo_dir,
                    probes.append,
                )
            else:
                # An incremental would leave the raw disks it includes behind.
                raw = vm.raw and any(
                    dev not in exclude_disks for dev in discovery.raw_disks(all_disks)
                )
                if raw and level in ("inc", "diff"):
                    raise ValueError(
                        f"a backup of '{vm.uuid}' includes raw disks: full or copy only"
                    )
                # Pick the chain folder + effective level (new full vs continue).
                output_dir, eff_level = await asyncio.to_thread(
                    self._resolve_chain, vm, level, now, preflight, repo_dir, raw=raw
                )
                # For a continuing inc/diff, snapshot the chain's existing
                # checkpoints so a cancel can tell which checkpoint *this* run
                # created and revert only that one (keeping the chain
                # continuable). Full/copy start a fresh chain, so there's nothing
                # to preserve.
                if eff_level in ("inc", "diff"):
                    baseline_checkpoints = self._chain_checkpoints(
                        output_dir, location.name
                    )
                job.nbd_port = self._alloc_port()
                spec = self._build_spec(
                    location.hypervisor,
                    vm,
                    location.name,
                    output_dir,
                    eff_level,
                    job.nbd_port,
                    repo_dir,
                    exclude_disks,
                )
                # Estimate now (not at start) so this job's reservation is counted
                # for backups queued behind it too — see the free-space guard.
                reserved = await self._estimate_backup_size(
                    spec, eff_level, location.hypervisor, vm, exclude_disks, probes
                )
        except Exception as exc:
            reason = skip_reason(exc) if skip_reason is not None else None
            if reason is not None:
                raise _Skipped(reason) from exc
            raise JobError(f"failed to start: {exc}") from exc
        finally:
            for argv in probes:
                self._add_command(job, "discovery", argv)
        job.level = eff_level
        job.engine = "rbd" if run is not None else "virtnbd"
        job.hypervisor = location.hypervisor.name
        job.reserved_bytes = reserved
        job.output_dir = output_dir
        job.rbd = run
        job.baseline_checkpoints = baseline_checkpoints
        self._reservations[job.id] = (job.repository, reserved)
        job.planned = True
        await self._persist_job(job)
        self._emit_event("job.planned", job)
        if spec is None:
            # The RBD phase thaws and cleans up after an interrupted run itself.
            return _Plan(
                [], [output_dir], primary=functools.partial(self._rbd_backup, job)
            )
        return _Plan(
            build_backup_argv(spec),
            [spec.output_dir, spec.checkpoint_dir],
            recover_preflight=preflight,
            nbd_host=spec.nbd_ip,
        )

    async def resume_queued(self, config: Callable[[], AppConfig]) -> None:
        """Take up the backups a previous process left queued. One whose VM
        `config` no longer holds ends as interrupted."""
        store = await asyncio.to_thread(self._job_store)
        if store is None:
            return
        for row in await asyncio.to_thread(store.queued_backups):
            clusters = config().clusters
            cluster = next((c for c in clusters if c.name == row["cluster"]), None)
            vms = cluster.vms if cluster else []
            vm = next((v for v in vms if v.uuid == row["uuid"]), None)
            try:
                if cluster is None or vm is None:
                    raise ValueError("the VM is no longer configured")
                await self.submit_backup(
                    cluster,
                    vm,
                    row["requested_level"],
                    requested_by=row["requested_by"],
                    resumed=row,
                )
            except Exception as exc:
                logger.warning("queued backup %s not resumed: %s", row["id"], exc)
                ended = {"status": "interrupted", "ended_at": _now()}
                await asyncio.to_thread(
                    store.upsert, row | ended | {"error": f"not resumed: {exc}"}
                )

    async def record_skipped_backup(
        self,
        cluster: Cluster,
        vm: Vm,
        reason: str,
        *,
        requested_by: str | None = None,
    ) -> Job:
        """Record a backup that was intentionally not run as a `skipped` job.

        Used for *scheduled* runs the scheduler declines to start (e.g. a backup
        is already running for the VM): without a record the skip would be
        invisible in history. Unlike a failure it sends no alert — nothing went
        wrong. Manual API submissions get a 409 instead and don't come here.
        """
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=str(vm.type),
            status="skipped",
            requested_by=requested_by,
            ended_at=_now(),  # never started; created_at/ended_at bound it
            error=reason,
        )
        self._jobs[job.id] = job
        try:
            await self._persist_job(job)
        except Exception:  # pragma: no cover - defensive
            logger.exception("job %s: could not persist skipped backup", job.id)
        self._emit_event("job.finished", job)
        job.done.set()
        self._evict_finished()
        return job

    def is_active(self, uuid: str) -> bool:
        """Whether a job (backup or restore) is currently running for the VM."""
        return uuid in self._active

    async def submit_restore(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        pool: str | None = None,
        rotation: str | None = None,
        chain: str | None = None,
        repository: str | None = None,
        until: str | None = None,
        target_hypervisor: str | None = None,
        mode: str = "define",
        redefine: bool = False,
        disks: list[str] | None = None,
        requested_by: str | None = None,
    ) -> Job:
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        cfg = self._config()
        cloud = mode in cs_jobs.MODES
        if cloud and cluster.cloudstack is None:
            raise ValueError(
                f"mode '{mode}' takes a CloudStack zone, which cluster "
                f"'{cluster.name}' is not"
            )
        if mode == "define" and cluster.cloudstack is not None:
            # A domain defined behind CloudStack's back is no VM of its own.
            raise ValueError(
                f"cluster '{cluster.name}' is a CloudStack zone: restore with "
                f"mode {', '.join(cs_jobs.MODES)} or files_only"
            )
        if mode == "new_vm" and disks:
            raise ValueError("mode 'new_vm' restores every disk")
        self._active[vm.uuid] = "pending"
        probes: list[list[str]] = []
        allocated_port: int | None = None
        handover: cs_jobs.CloudStackRestore | None = None
        volumes: dict[str, tuple[str, str]] = {}
        staged: dict[pathlib.Path, pathlib.Path] = {}
        try:
            hv = await self._restore_target(cluster, vm, target_hypervisor, cfg, probes)
            # Locate the chain across repositories (off the loop — it stats dirs).
            src_repo, rot, ch = await asyncio.to_thread(
                self._resolve_restore_target, vm.uuid, rotation, chain, repository
            )
            plan: RbdRestore | None = None
            chain_dir = catalog.chain_path(src_repo.dir, vm.uuid, rot, ch)
            # A restore only writes into an active libvirt storage pool of the
            # target hypervisor (asked over ssh, so off the loop).
            pools_of: Any = functools.partial(
                asyncio.to_thread,
                hv=hv,
                virsh_command=cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
            if catalog.chain_engine(chain_dir) == "rbd":
                # `pool` names a libvirt rbd pool; its Ceph pool takes the
                # images. Without it each disk's own Ceph pool does.
                rbd_pools = await pools_of(discovery.list_pools, kind="rbd")
                plan = await asyncio.to_thread(
                    self._rbd_restore_plan,
                    hv,
                    src_repo.dir,
                    vm.uuid,
                    rot,
                    ch,
                    pool=pool,
                    pools={p.name: p.path for p in rbd_pools if p.active},
                    until=until,
                    name=(vm.name or vm.uuid) if mode == "define" else None,
                    redefine=redefine,
                    disks=disks or [],
                )
                if cloud:
                    # CloudStack's pool id is the libvirt pool's name.
                    storage = {p.path: p.name for p in rbd_pools if p.active}
                    volumes = {
                        dev: (storage[image.pool], image.name)
                        for dev, (image, _) in plan.disks.items()
                    }
            elif pool is None:
                raise ValueError("'pool' is required to restore this chain")
            else:
                # Never an arbitrary caller-supplied path: the pool's target
                # dir, with this VM's images in a per-VM subdir under it.
                if not catalog._components_safe(vm.uuid):
                    raise ValueError(f"unsafe VM uuid '{vm.uuid}'")
                pool_path = await pools_of(discovery.resolve_pool_path, pool=pool)
                output_dir = pool_path / vm.uuid
                if cloud:
                    # CloudStack lists a pool's own directory only, and its
                    # volumes by a UUID there.
                    names = cs_jobs.restored_files(chain_dir, until, disks or [])
                    for dev, name in names.items():
                        listed = str(uuidlib.uuid4())
                        volumes[dev] = (pool, listed)
                        staged[output_dir / name] = pool_path / listed
                define = mode == "define"
                if define and vm.raw and self._chain_has_raw_disks(chain_dir):
                    # virtnbdrestore copies them but leaves the copy's
                    # definition on the source VM's own disk files.
                    raise ValueError(
                        "this backup has raw disks: restore it with mode files_only"
                    )
                name = None
                if define:
                    base = vm.name or vm.uuid
                    if redefine:
                        name = base  # overwrite the original domain
                    else:
                        # Isolated (default): unique per restore so repeats don't clash.
                        stamp = datetime.datetime.now(datetime.UTC).strftime(
                            "%Y%m%d_%H%M%S"
                        )
                        name = f"{base}-restored-{stamp}"
                uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
                restore_ssh_user, restore_ssh_key = self._ssh_credentials(uri)
                allocated_port = self._alloc_port()
                rspec = RestoreSpec(
                    command_template=cfg.config.runner.restore_command,
                    uri=uri,
                    input_dir=chain_dir,
                    output_dir=output_dir,
                    nbd_ip=hv.nbd_ip or hv.fqdn,
                    nbd_port=allocated_port,
                    nbd_tls=hv.nbd_tls,
                    until=until,
                    define=define,
                    name=name,
                    raw=vm.raw,
                    backup_dir=src_repo.dir,
                    ssh_dir=qemu_ssh_dir(),
                    hostname=platform.node(),
                    uuid=vm.uuid,
                    ssh_user=restore_ssh_user,
                    ssh_private_key=restore_ssh_key,
                )
                # Per-disk file restore: virtnbdrestore's -d takes a single dev, so
                # a subset of disks becomes one invocation per disk (all writing to
                # the same output dir). Only meaningful for files-only restores;
                # a define/full restore always runs once with every disk.
                selected = [] if define else (disks or [])
                if selected:
                    argvs = [
                        build_restore_argv(replace(rspec, disk=d)) for d in selected
                    ]
                else:
                    argvs = [build_restore_argv(rspec)]
            if cloud:
                handover = await self._cloudstack_restore_plan(
                    cluster, vm, hv, mode, chain_dir, cfg, volumes
                )
                handover.staged = staged
        except BaseException:
            # See submit_backup: release the reservation (and nbd port) even on
            # cancellation.
            self._active.pop(vm.uuid, None)
            if allocated_port is not None:
                self._used_ports.discard(allocated_port)
            raise
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="restore",
            level=mode,
            engine="rbd" if plan is not None else "virtnbd",
            hypervisor=hv.name,
            requested_by=requested_by,
            repository=src_repo.name,
            repository_dir=src_repo.dir,
            nbd_port=allocated_port,
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        for argv in probes:
            self._add_command(job, "discovery", argv)
        await self._persist_job(job)
        self._emit_event("job.queued", job)
        finish = (
            functools.partial(self._cloudstack_handover, job, handover)
            if handover is not None
            else None
        )
        if plan is not None:
            work = self._run(
                job,
                [],
                [],
                "restore",
                primary=functools.partial(self._rbd_restore, job, plan),
                finish=finish,
            )
        else:
            work = self._run(
                job,
                argvs[0],
                [output_dir],
                "restore",
                extra_phases=argvs[1:],
                nbd_host=rspec.nbd_ip,
                finish=finish,
            )
        job.run_task = asyncio.create_task(work)
        return job

    async def submit_verify(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        rotation: str | None = None,
        chain: str | None = None,
        repository: str | None = None,
        requested_by: str | None = None,
    ) -> Job:
        """Verify a backup chain on demand (`virtnbdrestore -o verify`; an RBD
        chain's files are checked in-process).

        Runs read-only against the local backup files — no hypervisor, NBD port,
        or output dir. Takes the per-VM lock so it never verifies a chain that a
        backup is still writing; defaults to the newest chain across repositories.
        """
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        cfg = self._config()
        self._active[vm.uuid] = "pending"
        try:
            src_repo, rot, ch = await asyncio.to_thread(
                self._resolve_restore_target, vm.uuid, rotation, chain, repository
            )
            chain_dir = catalog.chain_path(src_repo.dir, vm.uuid, rot, ch)
            argv = build_local_chain_argv(
                cfg.config.runner.restore_command,
                chain_dir,
                "verify",
                backup_dir=src_repo.dir,
                ssh_dir=qemu_ssh_dir(),
                uuid=vm.uuid,
            )
            is_rbd = catalog.chain_engine(chain_dir) == "rbd"
        except BaseException:
            # See submit_backup: release the reservation even on cancellation.
            self._active.pop(vm.uuid, None)
            raise
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="verify",
            engine="rbd" if is_rbd else "virtnbd",
            requested_by=requested_by,
            repository=src_repo.name,
            repository_dir=src_repo.dir,
            level=f"{rot}/{ch}",  # which chain, for display
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        await self._persist_job(job)
        self._emit_event("job.queued", job)
        primary = None
        if is_rbd:
            primary = functools.partial(
                self._rbd_verify_chain, job, src_repo.dir, rot, ch
            )
        job.run_task = asyncio.create_task(
            self._run(job, argv, [], "verify", primary=primary)
        )
        return job

    async def list_pools(
        self, hv: Hypervisor, kind: str = "file"
    ) -> "list[discovery.StoragePool]":
        """Storage pools of `kind` on a hypervisor — the valid `pool` choices
        for a restore of a chain of that kind that targets this host."""
        cfg = self._config()
        return await asyncio.to_thread(
            discovery.list_pools,
            hv,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
            kind=kind,
        )

    async def _restore_target(
        self,
        cluster: Cluster,
        vm: Vm,
        target: str | None,
        cfg: AppConfig,
        probes: list[list[str]],
    ) -> Hypervisor:
        if target:
            hv = next((h for h in cluster.hypervisors if h.name == target), None)
            if hv is None:
                raise ValueError(
                    f"unknown hypervisor '{target}' in cluster '{cluster.name}'"
                )
            return hv
        if not cluster.hypervisors:
            raise ValueError(f"cluster '{cluster.name}' has no hypervisors")
        # Default to the current owner; a to-be-restored VM often isn't defined
        # anywhere, so fall back to the first hypervisor.
        try:
            location = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
                first=await asyncio.to_thread(self._last_host, vm.uuid),
            )
            return location.hypervisor
        except discovery.DomainNotFound, discovery.DomainAmbiguous:
            return cluster.hypervisors[0]

    def _resolve_restore_target(
        self,
        uuid: str,
        rotation: str | None,
        chain: str | None,
        repository: str | None,
    ) -> tuple["BackupRepository", str, str]:
        """Locate a restore/verify chain across repositories: (repo, rot, ch).

        rotation/chain given → the repository holding that chain (honoring an
        explicit `repository`; error if ambiguous across repos or absent).
        Omitted → the newest chain across ALL repositories.
        """
        cfg = self._config()
        repos = cfg.repositories.repositories
        if not repos:
            raise ValueError("no backup repository is configured")
        if rotation and chain:
            if repository is not None:
                repo = cfg.repositories.repository_by_name(repository)
                if repo is None:
                    raise ValueError(f"unknown repository '{repository}'")
                if not catalog.chain_path(repo.dir, uuid, rotation, chain).is_dir():
                    raise ValueError(
                        f"no such backup chain {rotation}/{chain} in repository "
                        f"'{repository}'"
                    )
                return repo, rotation, chain
            matches = [
                r
                for r in repos
                if catalog.chain_path(r.dir, uuid, rotation, chain).is_dir()
            ]
            if not matches:
                raise ValueError(
                    f"no such backup chain {rotation}/{chain} for VM '{uuid}'"
                )
            if len(matches) > 1:
                names = ", ".join(r.name for r in matches)
                raise ValueError(
                    f"chain {rotation}/{chain} exists in multiple repositories "
                    f"({names}); specify a repository"
                )
            return matches[0], rotation, chain
        if rotation or chain:
            raise ValueError("specify both 'rotation' and 'chain', or neither (latest)")
        chains = catalog.list_chains_all([(r.name, r.dir) for r in repos], uuid)
        if not chains:
            raise ValueError(f"no backups found for VM '{uuid}'")
        top = chains[0]  # newest across all repos
        repo = cfg.repositories.repository_by_name(top["repository"])
        return repo, top["rotation"], top["chain"]

    def _last_job_broken(self, uuid: str, but: str | None = None) -> bool:
        """True if the VM's most recent job, job `but` aside, didn't complete
        cleanly (chain suspect).

        A run that took its own work back (`chain_intact`: a cancel that
        reverted its leaf checkpoint, an RBD run that removed its snapshots)
        is *not* broken: its chain is continuable, so the next backup runs an
        incremental instead of a fresh full.
        """
        store = self._job_store()
        if store is None:
            return False
        recent = [r for r in store.query(uuid=uuid, limit=2) if r["id"] != but]
        if not recent:
            return False
        last = recent[0]
        if last["status"] in ("failed", "cancelled") and last.get("chain_intact"):
            return False
        return last["status"] in ("failed", "cancelled", "interrupted")

    def _resolve_chain(
        self,
        vm: Vm,
        level_req: str | None,
        now: datetime.datetime,
        last_broken: bool,
        backup_dir: pathlib.Path,
        engine: str = "virtnbd",
        *,
        raw: bool = False,
    ) -> tuple[pathlib.Path, str]:
        """Choose the chain folder (under `backup_dir`, the VM's repository) +
        effective level.

        A new full (its own chain folder) is started when full/copy is requested,
        for `copy` VMs, when the rotation period has no chain yet, or when the
        VM's last job was broken (`last_broken`, from `_last_job_broken`), or
        when the latest chain was written by the other engine, or when the
        backup includes raw disks (`raw`). Otherwise the
        latest chain is continued (inc).
        """
        period = backup_dir / vm.uuid / rotation_dir_name(vm, now)
        requested = level_req or vm.type.value
        # A copy stands alone: the chain before it is the one to continue.
        chains = sorted(
            p for p in period.glob("*") if p.is_dir() and not any(p.glob("*.copy.data"))
        )
        latest = chains[-1] if chains else None

        new_full = (
            requested in ("full", "copy")
            or vm.type == BackupType.COPY
            or latest is None
            or last_broken
            or raw
        )
        # Compression may change within a chain: every data file says by itself
        # how it is stored. The engine may not.
        if latest is not None and catalog.chain_engine(latest) != engine:
            new_full = True
        if latest is None or new_full:
            output = period / chain_dir_name(now)
            level = (
                requested
                if requested in ("full", "copy")
                else ("copy" if vm.type == BackupType.COPY else "full")
            )
        else:
            output = latest
            level = requested if requested in ("inc", "diff") else "inc"
        return output, level

    @staticmethod
    def _chain_has_raw_disks(chain_dir: pathlib.Path) -> bool:
        """Whether the chain holds data of a raw disk, by the VM definition it
        saved. Without a readable one: assumed so."""
        configs = sorted(chain_dir.glob("vmconfig.*.xml"))
        try:
            disks = discovery.parse_disks(configs[0].read_text())
        except IndexError, OSError, ET.ParseError:
            return True
        return any(
            any(chain_dir.glob(f"{dev}.*.data")) for dev in discovery.raw_disks(disks)
        )

    @staticmethod
    def _chain_checkpoints(output_dir: pathlib.Path, domain: str) -> list[str]:
        """The virtnbdbackup checkpoint names recorded in a chain's `.cpt` file.

        Empty for a missing/unreadable/unexpected file (a fresh or unmarked
        chain) — the caller then treats the whole chain as new-this-run.
        """
        cpt = output_dir / f"{domain}.cpt"
        try:
            data = json.loads(cpt.read_text())
        except OSError, ValueError:
            return []
        if not isinstance(data, list):
            return []
        return [c for c in data if isinstance(c, str)]

    def _build_spec(
        self,
        hv: Hypervisor,
        vm: Vm,
        domain: str,
        output_dir: pathlib.Path,
        level: str,
        nbd_port: int,
        backup_dir: pathlib.Path,
        exclude_disks: list[str] | None = None,
    ) -> BackupSpec:
        # nbd_port is allocated by the caller (inside its try) so a failure
        # anywhere in this build releases it — see submit_backup. backup_dir is
        # the VM's repository dir (checkpoints/backup_dir template derive from it).
        cfg = self._config()
        uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
        ssh_user, ssh_key = self._ssh_credentials(uri)
        return BackupSpec(
            command_template=cfg.config.runner.backup_command,
            uri=uri,
            domain=domain,
            level=level,
            nbd_ip=hv.nbd_ip or hv.fqdn,
            nbd_port=nbd_port,
            nbd_tls=hv.nbd_tls,
            output_dir=output_dir,
            # A copy is a standalone full with NO checkpoints/bitmaps (all a
            # qcow2-v2 image supports). It must NOT share the per-VM checkpoint
            # store: virtnbdbackup redefines whatever lives there at startup, and a
            # stale or absent bitmap fails that redefine. Give copy its own empty
            # per-backup dir so there is nothing to redefine.
            checkpoint_dir=(
                output_dir / "checkpoints"
                if level == "copy"
                else backup_dir / vm.uuid / "checkpoints"
            ),
            compress=vm.compress,
            compress_level=vm.compress_level,
            start_domain=cfg.config.runner.start_domain,
            scratch_dir=cfg.config.runner.scratch_dir,
            backup_dir=backup_dir,
            ssh_dir=qemu_ssh_dir(),
            hostname=platform.node(),
            uuid=vm.uuid,
            raw=vm.raw,
            exclude_disks=exclude_disks or None,
            threshold=vm.threshold,
            ssh_user=ssh_user,
            ssh_private_key=ssh_key,
        )

    def _ssh_credentials(self, uri: str) -> tuple[str | None, str | None]:
        """(ssh_user, ssh_private_key) for this URI, or (None, None) if local.

        virtnbdbackup opens its own paramiko session to move NBD data, independent
        of the libvirt control transport, and that session reads neither the URI's
        userinfo (a `+tls` username is an x509 identity, not an ssh login) nor its
        `keyfile=` — so both must be passed as flags. Remote transports only.
        """
        parts = urlsplit(uri)
        if not parts.scheme.endswith(("+ssh", "+tls")):
            return None, None
        key = hostkeys.private_key(qemu_ssh_dir())
        return parts.username, (str(key) if key is not None else None)

    # ---- recovery & notifications -----------------------------------------

    def _cluster_hypervisors(self, cluster_name: str) -> list[Hypervisor]:
        cluster = next(
            (c for c in self._config().clusters if c.name == cluster_name), None
        )
        return list(cluster.hypervisors) if cluster is not None else []

    async def _run_recovery(
        self,
        job: Job,
        *,
        output_dir: pathlib.Path | None = None,
        checkpoints: bool = True,
    ) -> recovery.RecoveryResult | None:
        """Run conservative hypervisor cleanup for the job's VM (off the loop).

        Records each executed virsh command against the job (phase "recovery")
        so it shows up in the job detail + stream. `checkpoints=False` releases
        only the state-change lock, leaving the chain's checkpoints intact (for
        an in-place retry — see the lock-timeout path in `_run`).
        """
        if job.rbd is not None:
            # The RBD phase thaws the guest and removes its own snapshots; only
            # a partial chain folder is left.
            if output_dir is not None:
                self._remove_partial(job)
            return None
        cfg = self._config()
        hypervisors = self._cluster_hypervisors(job.cluster)
        # The scratch dir is shared by all VMs and virtnbdbackup's scratch/
        # socket files aren't namespaced per domain, so clearing it while
        # another job is running would destroy that job's live state. Only
        # clear scratch when this job is the only active one.
        others_active = any(u != job.uuid for u in self._active)
        # The per-VM checkpoint store belongs to a *chained* backup. Empty it on
        # recovery so its stale definitions (whose bitmaps we removed) can't fail the
        # next full's redefine. Only for chained backups: a copy owns no shared store,
        # and a restore must not touch the chain.
        checkpoint_dir = None
        if (
            job.repository_dir is not None
            and job.kind == "backup"
            and job.level != "copy"
        ):
            checkpoint_dir = job.repository_dir / job.uuid / "checkpoints"
        probes: list[list[str]] = []
        try:
            result = await asyncio.to_thread(
                self._recover,
                hypervisors,
                job.uuid,
                virsh_command=cfg.config.runner.virsh_command,
                scratch_dir=None if others_active else cfg.config.runner.scratch_dir,
                output_dir=output_dir,
                checkpoint_dir=checkpoint_dir,
                checkpoints=checkpoints,
                record=probes.append,
                timeout=cfg.config.runner.discovery_timeout,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
        except Exception:  # recovery is best-effort; never mask the real outcome
            logger.exception("job %s: recovery failed", job.id)
            result = None
        for argv in probes:
            self._add_command(job, "recovery", argv)
        if result is not None:
            for step in result.steps:
                logger.info("job %s recovery: %s", job.id, step)
        return result

    async def _revert_leaf(self, job: Job) -> recovery.RecoveryResult | None:
        """Surgically revert a cancelled inc/diff's leaf checkpoint (off the loop).

        Keeps the rest of the chain continuable so the next backup runs an
        incremental rather than a full. Returns the result (`chain_intact` tells
        the caller whether the chain survived); None if the attempt raised.
        Records each virsh command against the job (phase "recovery").
        """
        cfg = self._config()
        hypervisors = self._cluster_hypervisors(job.cluster)
        checkpoint_dir = None
        if job.repository_dir is not None:
            checkpoint_dir = job.repository_dir / job.uuid / "checkpoints"
        probes: list[list[str]] = []
        try:
            result = await asyncio.to_thread(
                recovery.revert_leaf_checkpoint,
                hypervisors,
                job.uuid,
                virsh_command=cfg.config.runner.virsh_command,
                baseline_checkpoints=job.baseline_checkpoints,
                checkpoint_dir=checkpoint_dir,
                output_dir=job.output_dir,
                record=probes.append,
                timeout=cfg.config.runner.discovery_timeout,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
        except Exception:  # best-effort; a failed revert falls back to a full
            logger.exception("job %s: leaf-checkpoint revert failed", job.id)
            result = None
        for argv in probes:
            self._add_command(job, "recovery", argv)
        if result is not None:
            for step in result.steps:
                logger.info("job %s revert: %s", job.id, step)
        return result

    async def _bump_failure_streak(self, uuid: str) -> int | None:
        """Increment a VM's consecutive backup-failure count; None if history off."""

        def work() -> int | None:
            store = self._job_store()
            return store.bump_backup_failure_streak(uuid) if store else None

        return await asyncio.get_running_loop().run_in_executor(
            self._store_writer, work
        )

    async def _reset_failure_streak(self, uuid: str) -> None:
        """Zero a VM's consecutive backup-failure count after a success."""

        def work() -> None:
            store = self._job_store()
            if store is not None:
                store.reset_backup_failure_streak(uuid)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, work)

    async def _notify_failure(self, job: Job) -> None:
        # Track successive failures per VM and gate the alert on the configured
        # thresholds. When history is unavailable (streak is None) we can't
        # count, so fail open: alert every failure at warning priority — a
        # missed alert is worse than an extra one.
        streak = await self._bump_failure_streak(job.uuid)
        cfg = self._config().config.notifications
        if streak is not None and streak < cfg.warning_threshold:
            return  # not enough successive failures yet
        critical = (
            cfg.critical_threshold is not None
            and streak is not None
            and streak >= cfg.critical_threshold
        )
        priority = cfg.critical_priority if critical else cfg.warning_priority
        count = f" ({streak}x)" if streak is not None else ""
        vm_label = f"{job.name} ({job.uuid})" if job.name else job.uuid
        message = f"nc-backup: backup failed for VM {vm_label}{count}"
        description = (
            f"cluster={job.cluster} hypervisor={job.hypervisor} level={job.level} "
            f"job={job.id} consecutive_failures={streak if streak is not None else '?'} "
            f"error={job.error or 'unknown'}"
        )
        await self.notifier.alert(
            message,
            description,
            priority=priority,
            alias=f"nc-backup-backup-failure/{job.uuid}",
        )

    def _remove_partial(self, job: Job) -> None:
        """Delete a partial output dir this run created (safe: never a live chain)."""
        target = job.cleanup_output
        if target is not None and target.exists():
            try:
                shutil.rmtree(target)
                logger.info("job %s: removed partial output %s", job.id, target)
            except OSError:
                logger.warning("job %s: could not remove %s", job.id, target)

    def _apply_retention(self, job: Job) -> None:
        """Apply the VM's effective retention after a successful backup.

        No-op when retention resolves to None (keep forever) or the VM is gone
        from config. Applies across ALL repositories the VM has chains in (its
        backups may span repositories); `catalog.apply_retention_all` never
        deletes the overall newest functional chain, so the just-succeeded
        backup is safe.
        """
        cfg = self._config()
        if not cfg.repositories.repositories:
            return
        vm = next((v for c in cfg.clusters for v in c.vms if v.uuid == job.uuid), None)
        if vm is None:
            return
        policy = cfg.retention_for(vm)
        if policy is None:
            return
        repos = [(r.name, r.dir) for r in cfg.repositories.repositories]
        removed = catalog.apply_retention_all(
            repos, job.uuid, policy.count, str(policy.unit)
        )
        for chain in removed:
            logger.info(
                "job %s: retention (%s %s) removed chain %s/%s in repository %s",
                job.id,
                policy.count,
                policy.unit,
                chain["rotation"],
                chain["chain"],
                chain.get("repository"),
            )

    # ---- metrics -----------------------------------------------------------

    def prune_history(self, before_ts: str) -> int:
        """Prune job rows older than `before_ts` and remove their on-disk logs."""
        store = self._job_store()
        if store is None:
            return 0
        ids = store.prune(before_ts)
        for job_id in ids:
            # The log path is keyed by uuid+job_id; the row is gone, so glob the
            # per-uuid log dirs for this id and unlink any match.
            log_root = state_dir() / "logs"
            for path in log_root.glob(f"*/{job_id}.log"):
                path.unlink(missing_ok=True)
        return len(ids)

    # ---- free-space guard --------------------------------------------------

    # ---- execution ---------------------------------------------------------

    async def _exec_phase(
        self,
        job: Job,
        argv: list[str],
        phase: str,
        log_file: "TextIO | None",
        stdout: "BinaryIO | None" = None,
        stdin: "BinaryIO | None" = None,
        label: str | None = None,
    ) -> tuple[int, bool]:
        """Launch one subprocess for `phase`, stream its output, return (rc, timed_out).

        With `stdout` (a file the process writes its data to) only stderr is the
        log stream; otherwise both are. `stdin` is a file the process reads.
        `label` prefixes its output lines and progress frames, for a phase that
        runs beside others.

        Records the command, publishes lines/progress, and enforces
        runner.job_timeout via the SIGTERM→SIGKILL cancellation path. Lets a job
        run more than one phase (e.g. backup then verify) under one worker slot,
        lock, and log. Raises JobError if the process can't even be launched.
        """
        # A cancel may land after the worker slot is acquired but before this
        # phase launches (during the awaited persist/recovery between them). The
        # process isn't running yet, so cancel() can't signal it; gate here so
        # we never start work for an already-cancelled job.
        if job.status == "cancelling":
            return -1, False
        command = self._add_command(job, phase, argv)
        phase_t0 = time.monotonic()
        logger.info("job %s: running %s", job.id, " ".join(argv))
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin or (asyncio.subprocess.DEVNULL if stdout else None),
                stdout=stdout or asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE if stdout else asyncio.subprocess.STDOUT,
                start_new_session=True,  # own process group → addressable for cancel
            )
        except OSError as exc:
            raise JobError(f"failed to launch {argv[0]}: {exc}") from exc
        job.procs.append(proc)
        if job.status == "cancelling":
            # A cancel that raced the launch — it ran after the gate above but
            # before this process was listed, so cancel() did not signal it.
            # Tear the just-launched process down now.
            self._signal(proc, signal.SIGTERM)
            if job.kill_task is None:
                job.kill_task = asyncio.create_task(self._kill_after_grace(job))
        prefix = f"{label}: " if label else ""

        async def consume() -> int:
            output = proc.stderr if stdout else proc.stdout
            assert output is not None
            # Progress bars stream live as "progress" but are NEVER persisted, else
            # the log and UI fill with thousands of near-identical frames. A frame is
            # a \r-redraw OR a tqdm bar line (its "<pct>%|" signature): virtnbdbackup's
            # positioned multi-disk bars end frames with \n, so the terminator alone
            # isn't enough.
            async for text, term in iter_output(output):
                # Strip ANSI control sequences (tqdm multi-bar emits cursor-move
                # escapes like ESC[A), else they show up as literal "[A" in the
                # log/stream.
                text = ANSI_RE.sub("", text)
                if not text.strip():
                    continue  # drop tqdm clear/padding (blank) frames and lines
                # The tools log one JSON record per line; anything else is a
                # progress frame or plain text from outside their logging.
                record = parse_log_record(text)
                if record is None and (term == "\r" or PROGRESS_RE.search(text)):
                    self._publish(job, "progress", prefix + text)
                    continue
                self._note_output(job, record.message if record else text, record)
                for line in (record.text if record else text).splitlines():
                    line = prefix + line
                    if log_file is not None:
                        # Block-buffered: a memcpy; disk writes per ~8 KiB.
                        log_file.write(line + "\n")
                    self._publish(job, "line", line)
            return await proc.wait()

        consume_task = asyncio.create_task(consume())
        timeout = self._config().config.runner.job_timeout
        timed_out = False
        if timeout is not None:
            # asyncio.wait does NOT cancel the task on timeout, so we keep
            # draining output while SIGTERM (then SIGKILL, via the grace
            # escalation) brings the process down.
            finished, _ = await asyncio.wait({consume_task}, timeout=timeout)
            if not finished:
                timed_out = True
                job.error = f"timed out after {timeout:g}s"
                logger.warning("job %s: %s; terminating", job.id, job.error)
                self._publish(job, "line", f"[nc-backup] {job.error}; terminating")
                self._signal(proc, signal.SIGTERM)
                if job.kill_task is None:
                    job.kill_task = asyncio.create_task(self._kill_after_grace(job))
        rc = await consume_task
        # In-place: job.commands holds this dict, so the phase duration shows
        # up in job detail (persisted on the job's next store write).
        command["duration_seconds"] = round(time.monotonic() - phase_t0, 3)
        return rc, timed_out

    @staticmethod
    def _note_output(job: Job, message: str, record: LogRecord | None) -> None:
        """Note what one output message means for the job.

        A known failure signature sets `job.failure` (the newest wins, so a
        retry's failure replaces the first attempt's; plain-text output counts
        too, e.g. a traceback). virtnbdbackup's "below --threshold" record sets
        `job.threshold_skipped` — it exits 0 either way.
        """
        text = (
            f"{message}\n{record.exception}" if record and record.exception else message
        )
        for cls in _FAILURE_CLASSES:
            if cls.pattern.search(text):
                job.failure = cls
                break
        if record is not None and _SKIPPED_RE.search(record.message):
            job.threshold_skipped = True

    @staticmethod
    def _failure_reason(job: Job, rc: int) -> str:
        """An actionable error for a failed job — the classifier hint, or the code."""
        return job.failure.hint if job.failure is not None else f"exit code {rc}"

    async def _remediate_and_retry(
        self,
        job: Job,
        argv: list[str],
        phase: str,
        log_file: "TextIO | None",
        failure: _FailureClass,
        nbd_host: str | None = None,
    ) -> tuple[int, bool]:
        """Run the failure's one-shot recovery, then re-run the backup once.

        Returns the retry's (rc, timed_out). `abort-retry` (stale block job)
        clears only the state-change lock, keeping the chain so an inc can
        continue. `clear-bitmap-retry` (dangling bitmap) runs the full
        chain-abandoning recovery — which removes the stranded `virtnbdbackup.*`
        bitmap via `recovery._clear_backup_bitmaps` — before retrying the
        (always-full) backup. `reallocate-port-retry` (the NBD port was taken
        between the pre-launch probe and qemu's bind) keeps the chain too and
        retries on a freshly probed port. None passes `output_dir`, so the fresh
        chain this run created is never deleted.
        """
        # (keep checkpoints?, what we're doing) per remediation. Only a dangling
        # bitmap justifies abandoning the chain; the other two failures never got
        # far enough to write anything.
        checkpoints, action = {
            "abort-retry": (False, "clearing the stale block job"),
            "clear-bitmap-retry": (True, "clearing the dangling bitmap"),
            "reallocate-port-retry": (False, "moving to another NBD port"),
        }.get(failure.remediation or "", (False, "recovering"))
        logger.info("job %s: %s; %s and retrying once", job.id, failure.name, action)
        self._publish(
            job, "line", f"[nc-backup] {failure.name}: {action} and retrying once"
        )
        await self._run_recovery(job, checkpoints=checkpoints)
        if failure.remediation == "reallocate-port-retry" and nbd_host:
            stale = job.nbd_port
            job.nbd_port = await self._reserve_free_port(nbd_host)
            if stale is not None:
                self._used_ports.discard(stale)
            argv = with_nbd_port(argv, job.nbd_port)
        return await self._exec_phase(job, argv, phase, log_file)

    async def _verify_after_backup(
        self, job: Job, mkdirs: list[pathlib.Path], log_file: "TextIO | None"
    ) -> None:
        """Verify the just-written chain in place; a failure fails the job.

        Runs `virtnbdrestore -o verify` on the chain dir (mkdirs[0]); an RBD
        backup checks the files it wrote instead. On failure the job is marked
        `failed` and flagged `verify_failed` so the finally alerts but keeps the
        chain and skips hypervisor recovery (the backup process exited cleanly —
        there's no leftover state to undo).
        """
        chain_dir = mkdirs[0] if mkdirs else None
        if chain_dir is None:
            return
        cfg = self._config()
        argv = build_local_chain_argv(
            cfg.config.runner.restore_command,
            chain_dir,
            "verify",
            backup_dir=job.repository_dir or pathlib.Path("/"),
            ssh_dir=qemu_ssh_dir(),
            uuid=job.uuid,
        )
        # The "verify" command event marks the phase boundary in the stream/UI; no
        # banner line, which would land in job.lines and so the stored log. Verify
        # samples into its own series because its /proc counters restart at 0 and
        # must stay out of the backup phase's rates and summary math.
        sampler = self._start_sampler(job, "verify")
        problem: str | None = None
        try:
            if job.rbd is not None:
                problem = await self._rbd_verify_new(job, log_file)
                rc, timed_out = int(problem is not None), False
            else:
                rc, timed_out = await self._exec_phase(job, argv, "verify", log_file)
        finally:
            if sampler is not None:
                await sampler.stop()
        if job.status == "cancelling":
            return  # a cancel during verify → the outer handler maps to cancelled
        if rc != 0 or timed_out:
            job.status = "failed"
            job.verify_failed = True
            job.error = (
                "backup verification failed"
                if timed_out
                else f"backup verification failed ({problem or f'exit code {rc}'})"
            )

    async def _run(
        self,
        job: Job,
        argv: list[str],
        mkdirs: list[pathlib.Path],
        phase: str,
        *,
        recover_preflight: bool = False,
        extra_phases: list[list[str]] | None = None,
        nbd_host: str | None = None,
        primary: "Callable[[TextIO | None], Awaitable[tuple[int, bool]]] | None" = None,
        finish: "Callable[[TextIO | None], Awaitable[None]] | None" = None,
        plan: "Callable[[], Awaitable[_Plan]] | None" = None,
    ) -> None:
        """Run a job to its terminal state. Its main phase is the subprocess
        `argv`, or `primary` (given the log file, returning (rc, timed_out))
        when the phase is more than one command. `finish` runs once every
        phase succeeded; the job fails when it raises. A backup comes with
        `plan` instead, which yields those once it has found its VM."""
        log_file = None
        sampler: _ResourceSampler | None = None
        try:
            # Prepare the workspace *inside* the try: creating the per-VM log dir can
            # fail (an unwritable backup dir), and here that marks the job `failed`
            # with a reason instead of freezing it at `queued` on a swallowed
            # exception.
            log_path = self._log_path(job.uuid, job.id)
            if log_path is not None:
                try:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_file = log_path.open("w", encoding="utf-8")
                except OSError as exc:
                    raise JobError(
                        f"cannot write job log under {log_path.parent}: {exc}"
                    ) from exc
            if plan is not None:
                async with self._planning:
                    planned = await plan()
                argv, mkdirs, primary = planned.argv, planned.mkdirs, planned.primary
                recover_preflight, nbd_host = (
                    planned.recover_preflight,
                    planned.nbd_host,
                )
            job.stepwise = primary is not None
            # Only a dir we create this run is safe to delete on failure/cancel;
            # continuing an existing chain must never remove its earlier backups.
            output_target = mkdirs[0] if mkdirs else None
            if output_target is not None and not output_target.exists():
                job.cleanup_output = output_target
            # Blocking gates (per-hypervisor, then per-repository) BEFORE the
            # global worker semaphore, so a backup queued on a full hypervisor or
            # a busy repository never holds a worker slot. All backup tasks
            # acquire in this same total order (hv → repo → sem) → no deadlock.
            async with self._hv_gate(job), self._repo_gate(job), self._sem:
                if job.status == "cancelling":
                    # Cancelled while still queued (waiting for a slot): don't
                    # start the process at all.
                    job.status = "cancelled"
                    return
                job.status = "running"
                job.started_at = _now()
                self._publish(job, "status", "running")
                await self._persist_job(job)
                self._emit_event("job.started", job)
                try:
                    for directory in mkdirs:
                        directory.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise JobError(f"cannot create backup output dir: {exc}") from exc
                if phase == "backup" and recover_preflight:
                    logger.info(
                        "job %s: last run for %s was broken; recovering pre-flight",
                        job.id,
                        job.uuid,
                    )
                    await self._run_recovery(job)  # no output_dir: keep the fresh chain
                if phase == "backup":
                    # Checked here (slot acquired), against all live reservations.
                    self._check_free_space(job)
                if phase in ("backup", "restore"):
                    # Settle the NBD port now, not at submit: this job may have
                    # been queued for hours, and the hypervisor may have picked up
                    # a listener on the reserved port since.
                    argv, *rest = await self._rebind_nbd_port(
                        job, [argv, *(extra_phases or [])], nbd_host
                    )
                    extra_phases = rest or None
                # Sample this phase only; a backup's inline verify gets its own
                # sampler (see _verify_after_backup) so it draws as a separate series
                # and stays out of this phase's summary math. Standalone verify jobs
                # need one too — without a sampler no summary records.
                if phase in ("backup", "restore", "verify"):
                    sampler = self._start_sampler(job, phase)
                if primary is not None:
                    rc, timed_out = await primary(log_file)
                else:
                    rc, timed_out = await self._exec_phase(job, argv, phase, log_file)
                if sampler is not None:
                    await sampler.stop()
                # A recoverable backup failure gets one automatic recovery + in-place
                # retry, so a crashed prior run or a stranded bitmap doesn't make the
                # operator wait for the next scheduled backup. One retry only — a
                # failure surviving it is real, and reported via the classifier hint.
                if (
                    phase == "backup"
                    and rc != 0
                    and not timed_out
                    and job.status != "cancelling"
                    and job.failure is not None
                    and job.failure.remediation is not None
                ):
                    rc, timed_out = await self._remediate_and_retry(
                        job, argv, phase, log_file, job.failure, nbd_host
                    )
                job.exit_code = rc
                if job.status == "cancelling":
                    job.status = "cancelled"
                elif rc == 0 and not timed_out:
                    # Stay `running` until every phase of this job has finished;
                    # `succeeded` is set only at the very end, so a mid-job phase
                    # (verify, per-disk restore) never surfaces as done.
                    if phase == "backup" and job.threshold_skipped:
                        # virtnbdbackup exits 0 without writing anything when an
                        # increment's dirty data is below the VM's --threshold.
                        # Not a real backup: mark `skipped`, don't verify (no new
                        # data, existing chain untouched).
                        job.status = "skipped"
                    elif phase == "backup":
                        # A backup is only trustworthy once verified, so verify runs
                        # as a second phase in the SAME job (lock/log/stream) unless
                        # the VM opts out. Failure flips the job to `failed` and keeps
                        # the chain (see `verify_failed`); otherwise it stays
                        # `running` and is marked succeeded below.
                        # The chain is fully written, so it is no longer "partial":
                        # drop cleanup_output so a cancel or crash during verify keeps
                        # the good chain instead of deleting it.
                        job.cleanup_output = None
                        await self._cloudstack_save_spec(job, log_file)
                        if job.verify:
                            await self._verify_after_backup(job, mkdirs, log_file)
                        else:
                            self._publish(
                                job,
                                "line",
                                "[nc-backup] post-backup verify disabled for "
                                "this VM; skipping",
                            )
                        if job.status == "running":
                            job.status = "succeeded"
                    else:
                        # Extra sequential phases (e.g. a per-disk restore runs
                        # virtnbdrestore once per selected disk — -d is single).
                        for extra in extra_phases or []:
                            erc, etimed = await self._exec_phase(
                                job, extra, phase, log_file
                            )
                            if job.status == "cancelling":
                                break  # remapped to cancelled after the block
                            if erc != 0 or etimed:
                                job.status = "failed"
                                job.error = job.error or self._failure_reason(job, erc)
                                break
                        if job.status == "running" and finish is not None:
                            await finish(log_file)
                        if job.status == "running":
                            job.status = "succeeded"
                else:
                    job.status = "failed"
                    job.error = job.error or self._failure_reason(job, rc)
                if job.status == "cancelling":
                    # A cancel that landed after the initial phase — during verify
                    # or a later restore phase — still resolves to cancelled, not
                    # the "unknown state" → failed the finally would otherwise
                    # apply (which alerts and runs hypervisor recovery).
                    job.status = "cancelled"
        except asyncio.CancelledError:
            # cancel() cancels this task to break a not-yet-started job out of
            # its blocking wait on the concurrency gates. Resolve to `cancelled`
            # (the finally would otherwise mark the non-terminal job `failed`).
            # Re-raise anything not from our own cancel path (e.g. loop shutdown).
            if job.status != "cancelling":
                raise
            job.status = "cancelled"
        except _Skipped as skipped:
            job.status = "skipped"
            job.error = str(skipped)
        except Exception as exc:
            # Any unexpected error → a `failed` job carrying the reason, never a
            # task that dies silently and leaves the job stuck at `queued`.
            logger.exception("job %s failed", job.id)
            job.status = "failed"
            if not job.error:
                job.error = str(exc) or exc.__class__.__name__
        finally:
            if log_file is not None:
                try:
                    log_file.close()
                except OSError:  # pragma: no cover - best effort
                    pass
            if job.status not in TERMINAL:
                job.status = "failed"
                job.error = job.error or "job ended in an unknown state"
            job.ended_at = job.ended_at or _now()
            # Post-run cleanup / recovery, guarded so a cleanup failure can never leak
            # the per-VM lock or the nbd port — either would wedge the VM at "already
            # running" forever. A clean SIGTERM cancel needs only the partial output
            # removed; a hard failure also recovers the hypervisor and alerts.
            # SIGKILL-escalated cancels recover in `_kill_after_grace`.
            try:
                if job.kill_task is not None:
                    # A SIGKILL-escalated cancel owns hypervisor recovery; wait for it
                    # so the per-VM lock isn't released while that is still in flight.
                    await job.kill_task
                if plan is not None and not job.planned:
                    # It touched neither the hypervisor nor the chain, which is
                    # as the previous job left it.
                    job.chain_intact = not job.last_broken
                    if job.status == "failed":
                        await self._notify_failure(job)
                elif job.status == "cancelled":
                    if job.recovered:
                        # A SIGKILL-escalated cancel already ran full hypervisor
                        # recovery (chain abandoned) — next backup is a full.
                        pass
                    elif job.rbd is not None and job.level in ("inc", "diff"):
                        # The RBD phase took its snapshot and files back itself.
                        job.chain_intact = job.rbd.intact
                    elif job.level in ("inc", "diff") and job.output_dir is not None:
                        # Clean SIGTERM cancel of a chain-continuing inc/diff:
                        # surgically revert the interrupted leaf checkpoint so the
                        # chain stays continuable. If the revert fails, chain_intact
                        # stays falsey and the next backup's pre-flight recovery
                        # abandons the chain, falling back to a full (fail closed).
                        revert = await self._revert_leaf(job)
                        job.chain_intact = bool(revert and revert.chain_intact)
                    else:
                        # Cancel of a fresh full/copy chain: drop the partial dir.
                        self._remove_partial(job)
                elif job.verify_failed:
                    # The backup wrote a complete chain; only its verify failed.
                    # Keep the data (for inspection / retention) and skip
                    # hypervisor recovery — the tool exited cleanly. Just alert.
                    await self._notify_failure(job)
                elif job.status == "failed" and job.kind == "backup":
                    if job.rbd is not None and job.level in ("inc", "diff"):
                        # As for a cancel: the phase undid its own run.
                        job.chain_intact = job.rbd.intact
                    if not job.recovered:  # not already done by a SIGKILL escalation
                        await self._run_recovery(job, output_dir=job.cleanup_output)
                    await self._notify_failure(job)
                elif job.status == "failed":
                    self._remove_partial(job)
                elif job.status == "succeeded" and job.kind == "backup":
                    # A clean backup clears the VM's successive-failure streak.
                    await self._reset_failure_streak(job.uuid)
                    # A new chain's base (full/copy) records the compression it
                    # was written with.
                    # inc/diff continue an existing chain and must not overwrite.
                    # An RBD chain is marked when its folder is created.
                    if (
                        job.level in ("full", "copy")
                        and job.output_dir is not None
                        and job.rbd is None
                    ):
                        await asyncio.to_thread(
                            catalog.write_chain_meta,
                            job.output_dir,
                            job.compress,
                            job.compress_level,
                        )
                    # Refresh the per-VM last-known identity (any level), so a
                    # VM later removed from config still shows a name as an
                    # orphan and finished-job views can label it. deleted_at=None
                    # because a successful backup proves the VM is live.
                    if job.repository_dir is not None:
                        await asyncio.to_thread(
                            catalog.write_meta,
                            job.repository_dir,
                            job.uuid,
                            name=job.name,
                            cluster=job.cluster,
                            raw=job.raw,
                            deleted_at=None,
                        )
                    # Retention runs while the per-VM lock is still held, so
                    # it can never race another job for this VM.
                    await asyncio.to_thread(self._apply_retention, job)
            except Exception:  # pragma: no cover - defensive
                logger.exception("job %s: post-run cleanup failed", job.id)
            finally:
                # These must happen no matter what, or the VM stays locked.
                self._active.pop(job.uuid, None)
                self._reservations.pop(job.id, None)  # free the space reservation
                if job.nbd_port is not None:
                    self._used_ports.discard(job.nbd_port)
                self._publish(job, "status", job.status)
                try:
                    await self._persist_job(job)
                except Exception:  # pragma: no cover - defensive
                    logger.exception("job %s: could not persist final state", job.id)
                self._emit_event("job.finished", job)
                await self._finalize_job_metrics(job, sampler)
                job.done.set()
                self._evict_finished()

    def _evict_finished(self) -> None:
        """Bound the live registry: drop the oldest finished jobs.

        Keeps the newest `_FINISHED_JOBS_KEPT` in memory for cheap detail /
        stream replay; anything older is served from the store + on-disk log.
        Without this, every job (and its buffered output lines) would stay in
        memory for the life of the process.
        """
        finished = [
            j
            for j in self._jobs.values()
            if j.status in TERMINAL and j.done.is_set() and not j.subscribers
        ]
        excess = len(finished) - _FINISHED_JOBS_KEPT
        if excess <= 0:
            return
        finished.sort(key=lambda j: j.ended_at or j.created_at)
        for job in finished[:excess]:
            self._jobs.pop(job.id, None)

    # ---- cancellation ------------------------------------------------------

    async def cancel(self, job_id: str) -> bool | None:
        """None → no such job; False → already finished; True → cancelling."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.status in TERMINAL:
            return False
        logger.info("job %s: cancellation requested", job_id)
        job.status = "cancelling"
        self._publish(job, "status", "cancelling")
        await self._persist_job(job)
        live = self._live_procs(job)
        if live:
            for proc in live:
                self._signal(proc, signal.SIGTERM)
            job.kill_task = asyncio.create_task(self._kill_after_grace(job))
        elif (
            not job.procs
            and job.status == "cancelling"
            and job.run_task is not None
            and not job.run_task.done()
            # Cancelling the task would abandon a step in flight.
            and not (job.stepwise and job.started_at is not None)
        ):
            # Still parked on a concurrency gate with no process to signal: interrupt
            # the wait so it resolves to `cancelled` now rather than hanging until a
            # slot frees (_run's CancelledError handler finalizes it). The
            # `status == "cancelling"` guard is load-bearing — if the parked task woke
            # during the persist above and already resolved to `cancelled`, it is in
            # its `finally`, and cancelling would interrupt that teardown before it
            # sets `done`, wedging any waiter.
            job.run_task.cancel()
        return True

    async def _kill_after_grace(self, job: Job) -> None:
        """SIGTERM grace expired: SIGKILL, then tear down the hypervisor state.

        virtnbdbackup traps SIGTERM and cleans up itself; a SIGKILL denies it
        that chance, so we run conservative `recovery` afterwards to release the
        lock/checkpoint the tool left behind. A detached-ish `docker run` client
        killed by SIGKILL won't stop its container, so `docker kill` the named
        container too.
        """
        live = self._live_procs(job)
        if not live:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*(p.wait() for p in live)), _CANCEL_GRACE_SECONDS
            )
            if not self._live_procs(job):
                return  # all exited within the grace period — SIGTERM teardown worked
        logger.warning(
            "job %s: still running %.0fs after SIGTERM; escalating to SIGKILL "
            "+ hypervisor recovery",
            job.id,
            _CANCEL_GRACE_SECONDS,
        )
        for proc in self._live_procs(job):
            self._signal(proc, signal.SIGKILL)
        await self._docker_kill(job)
        await self._run_recovery(job, output_dir=job.cleanup_output)
        job.recovered = True  # the post-run handler must not recover again

    async def _docker_kill(self, job: Job) -> None:
        """Best-effort `docker kill nc-backup-{uuid}` for a docker-runner job."""
        cfg = self._config()
        template = (
            cfg.config.runner.backup_command
            if job.kind == "backup"
            else cfg.config.runner.restore_command
        )
        if "docker" not in template:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "kill",
                f"nc-backup-{job.uuid}",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except OSError as exc:
            # Best-effort, but the container may still be running on the
            # hypervisor side — worth a trace.
            logger.warning(
                "job %s: docker kill nc-backup-%s failed: %s", job.id, job.uuid, exc
            )

    @staticmethod
    def _live_procs(job: Job) -> list[asyncio.subprocess.Process]:
        return [p for p in job.procs if p.returncode is None]

    @staticmethod
    def _signal(proc: asyncio.subprocess.Process, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), sig)

    # ---- pub/sub -----------------------------------------------------------

    def _publish(self, job: Job, kind: str, data: Any) -> None:
        if kind == "line":
            job.lines.append(data)
        elif kind == "command":
            job.commands.append(data)
        elif kind == "progress":
            # Overwrite, don't accumulate — it's an in-place redraw.
            job.progress = data
        for queue in list(job.subscribers):
            offer_drop_oldest(queue, (kind, data))

    async def event_stream(self, job: Job) -> AsyncIterator[Event]:
        """Replay the buffered lines then follow live until terminal.

        The snapshot-then-register is done without awaiting, so it is atomic
        against `_publish` on the single event loop — no lines are missed or
        duplicated.
        """
        backlog: list[Event] = [("command", c) for c in job.commands]
        backlog += [("line", line) for line in job.lines]
        if job.progress is not None:  # current bar frame, once
            backlog.append(("progress", job.progress))
        # aclosing: unsubscribe when the consumer stops, not at generator GC.
        async with contextlib.aclosing(
            replay_then_follow(
                backlog=backlog,
                status=job.status,
                terminal=TERMINAL,
                subscribers=job.subscribers,
                maxsize=_SUBSCRIBER_BUFFER,
            )
        ) as events:
            async for event in events:
                yield event

    async def replay(self, job_id: str) -> AsyncIterator[Event]:
        """Re-emit a finished job's stored log + terminal status (from disk).

        Runs on the event loop (SSE generator), so the store read and the
        whole-log read are offloaded.
        """
        store = await asyncio.to_thread(self._job_store)
        record = await asyncio.to_thread(store.get, job_id) if store else None
        if record is None:
            return
        for command in stored_commands(record):
            yield ("command", command)
        log_path = self._log_path(record["uuid"], job_id)
        if log_path is not None and log_path.exists():
            text = await asyncio.to_thread(log_path.read_text, encoding="utf-8")
            for line in text.splitlines():
                yield ("line", line)
        yield ("status", record["status"])

    def read_log(self, job_id: str) -> str | None:
        """Full log text for a job — from memory (live) or the stored file."""
        job = self._jobs.get(job_id)
        if job is not None:
            return "\n".join(job.lines)
        store = self._job_store()
        record = store.get(job_id) if store else None
        if record is None:
            return None
        log_path = self._log_path(record["uuid"], job_id)
        if log_path is not None and log_path.exists():
            return log_path.read_text(encoding="utf-8")
        return ""

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to the global job lifecycle stream (queued/started/finished)."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_EVENT_BUFFER)
        self._events.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._events.discard(queue)

    async def audit_events(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to the audit-log stream (one event per new audit row)."""
        self._loop = asyncio.get_running_loop()  # ensure fan-out can reach us
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_EVENT_BUFFER)
        self._audit_events.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._audit_events.discard(queue)

    def _nbd_port_range(self) -> range:
        system = self._config().config.system
        return range(system.nbd_port_first, system.nbd_port_last + 1)

    def _alloc_port(self) -> int:
        """Reserve a port from the configured range, avoiding this process's own.

        Cheap and synchronous — used at submit time, where a port is only a
        reservation. Whether anything else already listens on it is settled just
        before launch (`_rebind_nbd_port`), because a job can sit queued for
        hours between the two.
        """
        ports = self._nbd_port_range()
        for port in ports:
            if port not in self._used_ports:
                self._used_ports.add(port)
                return port
        raise JobError(
            f"no free NBD port in {ports.start}-{ports.stop - 1}: all are in use by "
            "running jobs; widen system.nbd_port_first/nbd_port_last"
        )

    @staticmethod
    async def _nbd_port_free(host: str, port: int) -> bool:
        """True if nothing accepts a connection on the hypervisor's `host:port`.

        The NBD data channel is opened by qemu ON THE HYPERVISOR, so a local bind
        test would prove nothing — a connect probe is the only real check.
        Anything other than a completed connect counts as free: a refused connect
        genuinely is, and a filtered port is indistinguishable from a free one, so
        assuming "busy" would walk the whole range and fail with a misleading
        reason instead of letting the run report the actual problem.
        """
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), _NBD_PROBE_TIMEOUT
            )
        except OSError, asyncio.TimeoutError:
            return True
        writer.close()
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), _NBD_PROBE_TIMEOUT)
        return False

    async def _reserve_free_port(self, host: str) -> int:
        """Reserve a port that neither this process nor the hypervisor is using."""
        ports = self._nbd_port_range()
        for port in ports:
            if port in self._used_ports:
                continue
            # Claim before awaiting the probe: two allocators running
            # concurrently must never settle on the same candidate.
            self._used_ports.add(port)
            if await self._nbd_port_free(host, port):
                return port
            self._used_ports.discard(port)
        raise JobError(
            f"no free NBD port in {ports.start}-{ports.stop - 1}: every port is "
            f"either held by a running job or already listening on {host} (look for "
            "a stranded qemu-nbd), or widen system.nbd_port_first/nbd_port_last"
        )

    async def _rebind_nbd_port(
        self, job: Job, argvs: list[list[str]], nbd_host: str | None
    ) -> list[list[str]]:
        """Move the job to a free NBD port if its own is taken on the hypervisor.

        Called with the worker slot held, immediately before launch — the port was
        reserved at submit time and a queued job's reservation says nothing about
        what the hypervisor is doing now (a stranded export, an unrelated
        listener, or a port this process handed out before a restart).
        """
        if not nbd_host or job.nbd_port is None:
            return argvs  # local (unix-socket) phase: no TCP port to contend for
        if await self._nbd_port_free(nbd_host, job.nbd_port):
            return argvs
        stale = job.nbd_port
        port = await self._reserve_free_port(nbd_host)
        self._used_ports.discard(stale)
        job.nbd_port = port
        logger.info(
            "job %s: nbd port %d busy on %s; using %d", job.id, stale, nbd_host, port
        )
        self._publish(
            job,
            "line",
            f"[nc-backup] NBD port {stale} in use on {nbd_host}; using {port}",
        )
        return [with_nbd_port(argv, port) for argv in argvs]

    def _max_per_hypervisor(self, hv_name: str) -> int:
        """Effective concurrent-backup cap for a hypervisor (per-hv override wins)."""
        cfg = self._config()
        for cluster in cfg.clusters:
            for hv in cluster.hypervisors:
                if hv.name == hv_name and hv.max_concurrent_backups is not None:
                    return hv.max_concurrent_backups
        return cfg.config.system.max_concurrent_backups_per_hypervisor

    def _hv_gate(self, job: Job) -> "contextlib.AbstractAsyncContextManager[Any]":
        """Per-hypervisor concurrent-backup gate (a no-op for non-backups).

        Acquired *outside* the global worker semaphore so a backup queued on a
        full hypervisor waits without holding a worker slot (which would starve
        other hypervisors). The semaphore is created once per hv name at its
        effective limit; excess backups queue (status stays `queued`).
        """
        if job.kind != "backup" or job.hypervisor is None:
            return contextlib.nullcontext()
        sem = self._hv_sems.get(job.hypervisor)
        if sem is None:
            sem = asyncio.Semaphore(self._max_per_hypervisor(job.hypervisor))
            self._hv_sems[job.hypervisor] = sem
        return sem

    def _repo_gate(self, job: Job) -> "contextlib.AbstractAsyncContextManager[Any]":
        """Per-repository concurrent-backup gate (a no-op for non-backups).

        Caps simultaneous backups WRITING to one repository at its
        `max_concurrent` (default 4); excess queue. Acquired before the global
        worker semaphore (same rationale as `_hv_gate`) so a backup waiting on a
        busy repository never holds a worker slot. Created once per repository
        name at its configured limit (fixed for the process; a limit change
        needs a restart).
        """
        if job.kind != "backup" or job.repository is None:
            return contextlib.nullcontext()
        sem = self._repo_sems.get(job.repository)
        if sem is None:
            repo = self._config().repositories.repository_by_name(job.repository)
            sem = asyncio.Semaphore(repo.max_concurrent if repo is not None else 4)
            self._repo_sems[job.repository] = sem
        return sem
