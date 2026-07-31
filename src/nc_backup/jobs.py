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
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid as uuidlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from typing import Any, TextIO
from urllib.parse import urlsplit

from . import catalog, discovery, hostkeys, recovery, resource, storage
from .config import AppConfig, BackupRepository, BackupType, Cluster, Hypervisor, Vm
from .engine import (
    BackupSpec,
    RestoreSpec,
    build_backup_argv,
    build_dump_argv,
    build_restore_argv,
    build_verify_argv,
    chain_dir_name,
    redact_argv,
    rotation_dir_name,
)
from .metrics import MetricsStore
from .notifications import Notifier
from .store import JobStore

logger = logging.getLogger(__name__)

TERMINAL = {"succeeded", "failed", "cancelled", "skipped"}
# virtnbdbackup's log line when an increment is below --threshold (exit 0, no
# data written). Its exact text is the only signal that a backup was skipped.
_SKIPPED_RE = re.compile(r"skipping backup", re.IGNORECASE)
# virtnbdbackup --printonly output: the estimated inc/diff backup size in bytes.
_ESTIMATE_RE = re.compile(r"Estimated checkpoint backup size:\s*\[(\d+)\]")

# Resource sampler: poll fast for the first window so sub-interval jobs still
# yield ≥1 sample, then fall back to the configured cadence.
_EARLY_INTERVAL = 1.0
_EARLY_WINDOW = 10.0


@dataclass(frozen=True)
class _FailureClass:
    """A recognised virtnbdbackup/libvirt failure and how to react to it.

    `hint` becomes the job's error (an actionable message instead of a bare
    "exit code N"). `remediation` names an automatic one-shot recovery+retry the
    failure is worth (None = diagnostic only): "abort-retry" clears a stale block
    job with `domjobabort`; "clear-bitmap-retry" removes a dangling dirty bitmap.
    """

    name: str
    pattern: re.Pattern[str]
    hint: str
    remediation: str | None = None


# Matched (in order) against a failed backup/restore's captured output to turn
# the exit code into an actionable reason — and, for the remediable cases, to
# drive a single automatic recovery + retry. Mirrors how virsh host-key errors
# are classified in discovery.py. See the virtnbdbackup troubleshooting docs.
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

_NBD_PORT_BASE = 20000
_CANCEL_GRACE_SECONDS = 60.0
# Finished jobs kept in the live registry for cheap detail/stream replay;
# older ones are evicted (their record + log live on in the store / on disk).
_FINISHED_JOBS_KEPT = 100
# Per-subscriber buffer bounds. A stalled SSE reader gets the oldest events
# dropped instead of growing its queue without limit.
_SUBSCRIBER_BUFFER = 2048
_EVENT_BUFFER = 256

# Read size for draining a subprocess pipe (see _iter_output).
_READ_CHUNK = 65536

# ANSI CSI escape sequences (cursor moves, line clears, colors). tqdm emits
# cursor-up (ESC[A) between concurrent progress bars even with --nocolor;
# stripped from captured output so they don't render as literal "[A".
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# A tqdm progress-bar frame, by its "<pct>%|" signature (e.g. "  3%|▎   |").
# Matches whether the frame is \r- or \n-terminated, so positioned multi-disk
# bars (which end each frame with \n) are still treated as in-place progress.
_PROGRESS_RE = re.compile(r"\d{1,3}%\|")

# Output line/redraw separators. "\r\n" first so it matches as one unit.
_SEP_RE = re.compile(r"\r\n|\n|\r")


async def _iter_output(stream: asyncio.StreamReader) -> AsyncIterator[tuple[str, str]]:
    """Yield (text, terminator) output segments, splitting on both \\n and \\r.

    The default `async for line in stream` splits on \\n only, so a progress
    bar that redraws with carriage returns (tqdm, as virtnbdbackup uses) would
    pile up as one giant line — or a flood of separate ones. Splitting on \\r
    too makes each redraw a discrete segment tagged with its terminator:
    "\\n" = a committed line, "\\r" = an in-place progress redraw. "\\r\\n" is
    treated as a single "\\n". A lone trailing "\\r" is held back in case the
    "\\n" of a "\\r\\n" lands in the next read.
    """
    buf = ""
    while True:
        chunk = await stream.read(_READ_CHUNK)
        if not chunk:
            break
        buf += chunk.decode(errors="replace")
        # A trailing "\r" might be the first half of "\r\n" — keep it buffered.
        limit = len(buf) - 1 if buf.endswith("\r") else len(buf)
        start = 0
        for m in _SEP_RE.finditer(buf, 0, limit):
            # "\r\n" and "\n" → committed line; lone "\r" → in-place redraw.
            yield buf[start : m.start()], ("\r" if m.group() == "\r" else "\n")
            start = m.end()
        buf = buf[start:]
    if buf:  # trailing partial with no terminator at EOF
        yield buf, "\n"


# (kind, data) event; kind is "line" | "status" (data: str), "command"
# (data: {"phase", "argv"}), or "progress" (data: str — a redraw frame).
Event = tuple[str, Any]


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class JobConflict(Exception):
    """A job is already running for this VM."""

    def __init__(self, uuid: str, job_id: str) -> None:
        super().__init__(f"a job is already running for VM '{uuid}'")
        self.uuid = uuid
        self.job_id = job_id


class JobError(Exception):
    """A job could not be prepared or run; the message is the failure reason."""


@dataclass
class Job:
    id: str
    uuid: str
    cluster: str
    kind: str  # "backup" | "restore" | "verify"
    level: str
    name: str | None = None  # last-known VM display name (informational)
    hypervisor: str | None = None
    # The identity that requested this job (RBAC audit): a user "via nc-backup-ui",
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
    # marker when it starts a new chain (full/copy), so mounts of compressed
    # chains can be denied and a compression toggle can force a fresh chain.
    compress: bool = False
    compress_level: int | None = None
    # Whether this backup also covers raw (non-qcow2) disks; recorded into the
    # per-VM meta.json on success so an orphan's last-known identity is complete.
    raw: bool = False
    # Whether this backup runs the post-backup verify phase (per-VM setting,
    # copied at submit time).
    verify: bool = True
    lines: list[str] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)  # {phase, argv}
    # Latest progress-bar redraw frame (tqdm), kept as a single value — never
    # accumulated — so a late subscriber sees the current bar once, not a flood.
    progress: str | None = None
    subscribers: set[asyncio.Queue[Event]] = field(default_factory=set)
    proc: asyncio.subprocess.Process | None = None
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


class _ResourceSampler:
    """Samples a running job's process resource counters into the metrics store.

    While the data-moving subprocess (`job.proc`) runs, reads `/proc/<pid>/io`
    and the process's socket byte totals every `interval` seconds, appending each
    reading to `resource_samples` and keeping them in memory for the per-job
    summary. `/proc` counters are cumulative from process start, so the last
    reading holds the run's totals. Best-effort: a failed read is skipped.
    """

    def __init__(
        self,
        job: "Job",
        metrics: MetricsStore,
        interval: float,
        kind: str,
        bus: Any | None = None,
    ) -> None:
        self._job = job
        self._metrics = metrics
        self._interval = max(1.0, interval)
        self._kind = kind
        self._bus = bus
        self._task: asyncio.Task[None] | None = None
        self._t0 = time.monotonic()
        self.duration = 0.0
        self.samples: list[tuple[float, resource.Sample]] = []

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._task = asyncio.create_task(self._loop(), name=f"resource-{self._job.id}")

    async def _loop(self) -> None:
        while True:
            # Sample first, then sleep: the subprocess spawns milliseconds after
            # start(), so a fast early cadence catches jobs shorter than the
            # configured interval (which would otherwise record nothing).
            early = (time.monotonic() - self._t0) < _EARLY_WINDOW
            interval = min(_EARLY_INTERVAL, self._interval) if early else self._interval
            proc = self._job.proc
            pid = proc.pid if proc is not None and proc.returncode is None else None
            if pid is None:
                await asyncio.sleep(interval)
                continue
            s = await asyncio.to_thread(resource.sample, pid)
            if s is None:
                await asyncio.sleep(interval)
                continue
            self.samples.append((time.monotonic(), s))
            row = {
                "ts": _now(),
                "job_id": self._job.id,
                "uuid": self._job.uuid,
                "kind": self._kind,
                "rchar": s.rchar,
                "wchar": s.wchar,
                "read_bytes": s.read_bytes,
                "write_bytes": s.write_bytes,
                "sock_rx": s.sock_rx,
                "sock_tx": s.sock_tx,
                "cpu_seconds": s.cpu_seconds,
                "rss_bytes": s.rss_bytes,
            }
            try:
                await asyncio.to_thread(self._metrics.append_resource, [row])
            except Exception:  # a write failure must never disturb the job
                logger.exception("job %s: resource sample write failed", self._job.id)
            if self._bus is not None:
                self._bus.publish("resource", row)
            await asyncio.sleep(interval)

    async def stop(self) -> None:
        self.duration = time.monotonic() - self._t0
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


class JobManager:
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
                cfg = self._config()
                db_path = cfg.config.system.state_dir / "history.db"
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

    def add_oneoff(self, row: dict[str, Any]) -> None:
        store = self._job_store()
        if store is None:
            raise RuntimeError("history store unavailable; cannot schedule backups")
        store.add_oneoff(row)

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
            row["commands"] = json.loads(row["commands"]) if row.get("commands") else []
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
        return self._config().config.system.state_dir / "logs" / uuid / f"{job_id}.log"

    async def _persist_job(self, job: Job) -> None:
        """Write the job's current state to the store, off the event loop.

        The row is snapshotted inside the (single) writer thread, so however
        concurrent persists interleave, the last write carries the job's
        latest state — a stale snapshot can never overwrite a newer one.
        """

        def write() -> None:
            store = self._job_store()
            if store is None:
                return
            row = job.summary()
            row["commands"] = json.dumps(row.get("commands") or [])
            store.upsert(row)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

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
        payload = {"type": event_type, "job": job.summary()}
        for queue in list(self._events):
            self._offer(queue, payload)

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
            self._offer(queue, payload)

    # ---- submission --------------------------------------------------------

    async def submit_backup(
        self,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        *,
        requested_by: str | None = None,
    ) -> Job:
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        cfg = self._config()
        # Reserve the uuid before the (awaited) discovery so a concurrent submit
        # for the same VM is rejected rather than racing.
        self._active[vm.uuid] = "pending"
        probes: list[list[str]] = []
        allocated_port: int | None = None
        try:
            location = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
            )
            self._record_discovery(cluster.name, vm.uuid, location)
            # "Back up only these disks" → exclude the complement (virtnbdbackup
            # --include is single-disk; --exclude takes a list).
            exclude_disks: list[str] = []
            if vm.disks:
                all_disks = await asyncio.to_thread(
                    discovery.list_disks,
                    location.hypervisor,
                    vm.uuid,
                    cfg.config.runner.virsh_command,
                    timeout=cfg.config.runner.discovery_timeout,
                    record=probes.append,
                    ssh_dir=cfg.config.system.qemu_ssh,
                    tls_dir=cfg.config.system.qemu_tls,
                )
                wanted = set(vm.disks)
                exclude_disks = [d for d in all_disks if d not in wanted]
            now = datetime.datetime.now(datetime.UTC)
            # Was the VM's last run broken? Read before this job is recorded,
            # so it reflects the *previous* job. Drives both pre-flight
            # recovery and the new-chain decision. Off the loop: it's a
            # SQLite read, and _resolve_chain scans the chain folders.
            preflight = await asyncio.to_thread(self._last_job_broken, vm.uuid)
            # The VM's backups go to its repository (else the default).
            repo = cfg.repository_for(vm)
            if repo is None:
                raise ValueError("no backup repository is configured")
            # Pick the chain folder + effective level (new full vs continue chain).
            output_dir, eff_level = await asyncio.to_thread(
                self._resolve_chain, vm, level, now, preflight, repo.dir
            )
            # For a continuing inc/diff, snapshot the chain's existing checkpoints
            # so a cancel can tell which checkpoint *this* run created and revert
            # only that one (keeping the chain continuable). Full/copy start a
            # fresh chain, so there's nothing to preserve.
            baseline_checkpoints: list[str] = []
            if eff_level in ("inc", "diff"):
                baseline_checkpoints = self._chain_checkpoints(
                    output_dir, location.name
                )
            allocated_port = self._alloc_port()
            spec = self._build_spec(
                location.hypervisor,
                vm,
                location.name,
                output_dir,
                eff_level,
                allocated_port,
                repo.dir,
                exclude_disks,
            )
            # Estimate now (not at start) so this job's reservation is counted
            # for backups queued behind it too — see the free-space guard.
            reserved = await self._estimate_backup_size(
                spec, eff_level, location.hypervisor, vm, exclude_disks, probes
            )
        except BaseException:
            # BaseException on purpose: even a cancellation must release the
            # uuid reservation (and any allocated nbd port) before propagating,
            # or the VM wedges as "busy" / the port leaks for the process life.
            self._active.pop(vm.uuid, None)
            if allocated_port is not None:
                self._used_ports.discard(allocated_port)
            raise
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=eff_level,
            hypervisor=location.hypervisor.name,
            requested_by=requested_by,
            repository=repo.name,
            repository_dir=repo.dir,
            nbd_port=spec.nbd_port,
            reserved_bytes=reserved,
            output_dir=output_dir,
            compress=vm.compress,
            compress_level=vm.compress_level,
            raw=vm.raw,
            verify=vm.verify,
        )
        job.baseline_checkpoints = baseline_checkpoints
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        self._reservations[job.id] = (repo.name, reserved)
        for argv in probes:
            self._add_command(job, "discovery", argv)
        await self._persist_job(job)
        self._emit_event("job.queued", job)
        job.run_task = asyncio.create_task(
            self._run(
                job,
                build_backup_argv(spec),
                [spec.output_dir, spec.checkpoint_dir],
                "backup",
                recover_preflight=preflight,
            )
        )
        return job

    async def record_failed_submission(
        self,
        cluster: Cluster,
        vm: Vm,
        error: Exception,
        *,
        requested_by: str | None = None,
    ) -> Job:
        """Record a backup that could not even start as a `failed` job.

        Used for *scheduled* runs whose submission fails (e.g. the VM isn't
        defined on any configured hypervisor): without a job record the
        failure would be invisible outside the service log — no history entry
        and no failure alert. Manual API submissions surface the same error as
        an HTTP response instead and don't go through here.
        """
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=str(vm.type),
            status="failed",
            requested_by=requested_by,
            ended_at=_now(),  # never started; created_at/ended_at bound it
            error=f"failed to start: {error}",
        )
        self._jobs[job.id] = job
        try:
            await self._persist_job(job)
        except Exception:  # pragma: no cover - defensive
            logger.exception("job %s: could not persist failed submission", job.id)
        self._emit_event("job.finished", job)
        await self._notify_failure(job)
        job.done.set()
        self._evict_finished()
        return job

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
        pool: str,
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
        self._active[vm.uuid] = "pending"
        probes: list[list[str]] = []
        allocated_port: int | None = None
        try:
            hv = await self._restore_target(cluster, vm, target_hypervisor, cfg, probes)
            # Locate the chain across repositories (off the loop — it stats dirs).
            src_repo, rot, ch = await asyncio.to_thread(
                self._resolve_restore_target, vm.uuid, rotation, chain, repository
            )
            # Restore only ever writes inside a real, active libvirt storage pool
            # on the target hypervisor — never an arbitrary caller-supplied path.
            # Resolve the pool's target dir (over ssh, so off the loop) and land
            # this VM's images in a per-VM subdir under it.
            if not catalog._components_safe(vm.uuid):
                raise ValueError(f"unsafe VM uuid '{vm.uuid}'")
            pool_path = await asyncio.to_thread(
                discovery.resolve_pool_path,
                hv,
                pool,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
            )
            output_dir = pool_path / vm.uuid
            define = mode == "define"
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
            uri = discovery.resolve_uri(
                hv, cfg.config.system.qemu_ssh, cfg.config.system.qemu_tls
            )
            restore_ssh_user, restore_ssh_key = self._ssh_credentials(uri)
            allocated_port = self._alloc_port()
            rspec = RestoreSpec(
                command_template=cfg.config.runner.restore_command,
                uri=uri,
                input_dir=catalog.chain_path(src_repo.dir, vm.uuid, rot, ch),
                output_dir=output_dir,
                nbd_ip=hv.nbd_ip or hv.fqdn,
                nbd_port=allocated_port,
                nbd_tls=hv.nbd_tls,
                until=until,
                define=define,
                name=name,
                raw=vm.raw,
                backup_dir=src_repo.dir,
                ssh_dir=cfg.config.system.qemu_ssh,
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
                argvs = [build_restore_argv(replace(rspec, disk=d)) for d in selected]
            else:
                argvs = [build_restore_argv(rspec)]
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
            hypervisor=hv.name,
            requested_by=requested_by,
            repository=src_repo.name,
            repository_dir=src_repo.dir,
            nbd_port=rspec.nbd_port,
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        for argv in probes:
            self._add_command(job, "discovery", argv)
        await self._persist_job(job)
        self._emit_event("job.queued", job)
        job.run_task = asyncio.create_task(
            self._run(job, argvs[0], [output_dir], "restore", extra_phases=argvs[1:])
        )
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
        """Verify a backup chain on demand (`virtnbdrestore -o verify`).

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
            argv = build_verify_argv(
                cfg.config.runner.restore_command,
                catalog.chain_path(src_repo.dir, vm.uuid, rot, ch),
                backup_dir=src_repo.dir,
                ssh_dir=cfg.config.system.qemu_ssh,
                uuid=vm.uuid,
            )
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
            requested_by=requested_by,
            repository=src_repo.name,
            repository_dir=src_repo.dir,
            level=f"{rot}/{ch}",  # which chain, for display
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        await self._persist_job(job)
        self._emit_event("job.queued", job)
        job.run_task = asyncio.create_task(self._run(job, argv, [], "verify"))
        return job

    async def list_pools(self, hv: Hypervisor) -> "list[discovery.StoragePool]":
        """Writable storage pools (dir/fs/netfs) on a hypervisor — the valid
        `pool` choices for a restore that targets this host."""
        cfg = self._config()
        return await asyncio.to_thread(
            discovery.list_pools,
            hv,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=cfg.config.system.qemu_ssh,
            tls_dir=cfg.config.system.qemu_tls,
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
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
            )
            return location.hypervisor
        except (discovery.DomainNotFound, discovery.DomainAmbiguous):
            return cluster.hypervisors[0]

    def _resolve_restore_chain(
        self,
        backup_dir: pathlib.Path,
        uuid: str,
        rotation: str | None,
        chain: str | None,
    ) -> tuple[str, str]:
        if rotation and chain:
            if not catalog.chain_path(backup_dir, uuid, rotation, chain).is_dir():
                raise ValueError(
                    f"no such backup chain {rotation}/{chain} for VM '{uuid}'"
                )
            return rotation, chain
        if rotation or chain:
            raise ValueError("specify both 'rotation' and 'chain', or neither (latest)")
        chains = catalog.list_chains(backup_dir, uuid)  # newest first
        if not chains:
            raise ValueError(f"no backups found for VM '{uuid}'")
        return chains[0]["rotation"], chains[0]["chain"]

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

    def _last_job_broken(self, uuid: str) -> bool:
        """True if the VM's most recent job didn't complete cleanly (chain suspect).

        A cancel that surgically reverted its leaf checkpoint (`chain_intact`)
        is *not* broken: its chain is continuable, so the next backup runs an
        incremental instead of a fresh full.
        """
        store = self._job_store()
        if store is None:
            return False
        recent = store.query(uuid=uuid, limit=1)
        if not recent:
            return False
        last = recent[0]
        if last["status"] == "cancelled" and last.get("chain_intact"):
            return False
        return last["status"] in ("failed", "cancelled", "interrupted")

    def _resolve_chain(
        self,
        vm: Vm,
        level_req: str | None,
        now: datetime.datetime,
        last_broken: bool,
        backup_dir: pathlib.Path,
    ) -> tuple[pathlib.Path, str]:
        """Choose the chain folder (under `backup_dir`, the VM's repository) +
        effective level.

        A new full (its own chain folder) is started when full/copy is requested,
        for `copy` VMs, when the rotation period has no chain yet, or when the
        VM's last job was broken (`last_broken`, from `_last_job_broken`).
        Otherwise the latest chain is continued (inc).
        """
        period = backup_dir / vm.uuid / rotation_dir_name(vm, now)
        requested = level_req or vm.type.value
        chains = (
            sorted(p for p in period.glob("*") if p.is_dir()) if period.exists() else []
        )
        latest = chains[-1] if chains else None

        new_full = (
            requested in ("full", "copy")
            or vm.type == BackupType.COPY
            or latest is None
            or last_broken
        )
        # Toggling compression on↔off makes the existing chain unmappable (an inc
        # of a different compression state than its base), so start a fresh chain.
        # A missing marker (unmarked legacy chain) is "unknown" → leave it be; it
        # self-heals when the chain next rotates to a full. Level-only changes are
        # mappability-neutral, so we compare the on/off state only.
        if latest is not None and not new_full:
            prev = catalog.chain_is_compressed(latest)
            if prev is not None and prev != bool(vm.compress):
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
    def _chain_checkpoints(output_dir: pathlib.Path, domain: str) -> list[str]:
        """The virtnbdbackup checkpoint names recorded in a chain's `.cpt` file.

        Empty for a missing/unreadable/unexpected file (a fresh or unmarked
        chain) — the caller then treats the whole chain as new-this-run.
        """
        cpt = output_dir / f"{domain}.cpt"
        try:
            data = json.loads(cpt.read_text())
        except (OSError, ValueError):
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
        uri = discovery.resolve_uri(
            hv, cfg.config.system.qemu_ssh, cfg.config.system.qemu_tls
        )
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
            # A copy is a standalone full with NO checkpoints/bitmaps (the only
            # mode a qcow2-v2 image, which can't store bitmaps, supports). It
            # must NOT share the per-VM checkpoint store: virtnbdbackup redefines
            # whatever checkpoints live there at startup, and a stale/absent
            # bitmap (e.g. from an earlier full) makes that redefine fail. Give
            # copy its own empty per-backup dir so there's nothing to redefine.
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
            ssh_dir=cfg.config.system.qemu_ssh,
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

        virtnbdbackup/virtnbdrestore open their own paramiko ssh session to the
        hypervisor, independent of the libvirt control transport, to move NBD
        data. That session reads neither the URI's userinfo (a `+tls` URI's
        username is a libvirt/x509 identity, not the ssh login) nor its pinned
        `keyfile=`, so both must be passed as flags. Remote transports only
        (`*+ssh` / `*+tls`); a local `qemu:///` URI needs no ssh. The user comes
        from the URI's userinfo (already validated by `Hypervisor`), omitted
        when absent; the key is the standard one in `system.qemu_ssh`.
        """
        parts = urlsplit(uri)
        if not parts.scheme.endswith(("+ssh", "+tls")):
            return None, None
        key = hostkeys.private_key(self._config().config.system.qemu_ssh)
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
        cfg = self._config()
        hypervisors = self._cluster_hypervisors(job.cluster)
        # The scratch dir is shared by all VMs and virtnbdbackup's scratch/
        # socket files aren't namespaced per domain, so clearing it while
        # another job is running would destroy that job's live state. Only
        # clear scratch when this job is the only active one.
        others_active = any(u != job.uuid for u in self._active)
        # The per-VM checkpoint store belongs to a *chained* backup. Empty it on
        # recovery so its stale definitions (whose bitmaps we removed) can't fail
        # the next full's redefine. A copy owns no shared store (its checkpointdir
        # is per-backup, removed with the partial output), and a restore mustn't
        # touch the backup chain — so only pass it for chained backup jobs.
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
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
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
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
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

    def _start_sampler(self, job: Job, kind: str) -> "_ResourceSampler | None":
        """Start a resource sampler for this job's process, or None if disabled."""
        if not self._config().config.system.metrics_enabled:
            return None
        metrics = self._metrics()
        if metrics is None:
            return None
        interval = self._config().config.system.metrics_sample_seconds
        sampler = _ResourceSampler(job, metrics, interval, kind, bus=self._bus)
        sampler.start()
        return sampler

    async def _finalize_job_metrics(
        self, job: Job, sampler: "_ResourceSampler | None"
    ) -> None:
        """Best-effort: vm_state last-backup/-verify, chain sizes, job summary."""
        metrics = self._metrics()
        if metrics is None:
            return
        try:
            if job.kind == "backup":
                await asyncio.to_thread(self._record_last_backup, metrics, job)
            if job.kind == "restore":
                await asyncio.to_thread(self._record_last_restore, metrics, job)
            await asyncio.to_thread(self._record_last_verify, metrics, job)
            chain_sizes: dict[str, Any] | None = None
            if job.kind == "backup" and job.status == "succeeded":
                # Authoritative sizes (dump + stat) — computed once per chain
                # write; every later read is a chain_stats lookup.
                chain_sizes = await asyncio.to_thread(
                    self._record_chain_sizes, metrics, job
                )
            if sampler is not None and job.status == "succeeded":
                row = await asyncio.to_thread(
                    self._record_summary,
                    metrics,
                    job,
                    sampler.samples,
                    sampler.duration,
                    chain_sizes,
                )
                if self._bus is not None:
                    self._bus.publish("summary", row)
        except Exception:  # metrics must never affect the job outcome
            logger.exception("job %s: metrics finalize failed", job.id)

    def _record_discovery(
        self, cluster_name: str, uuid: str, location: "discovery.DomainLocation"
    ) -> None:
        """Best-effort: freshen vm_state discovery cols for a just-located VM."""
        metrics = self._metrics()
        if metrics is None:
            return
        try:
            metrics.upsert_discovery(
                [
                    {
                        "uuid": uuid,
                        "cluster": cluster_name,
                        "name": location.name,
                        "hypervisor": location.hypervisor.name,
                        "state": location.state,
                        "discovered_at": _now(),
                    }
                ]
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("could not record discovery for %s", uuid)

    @staticmethod
    def _record_last_backup(metrics: MetricsStore, job: Job) -> None:
        metrics.upsert_last_backup(
            {
                "uuid": job.uuid,
                "cluster": job.cluster,
                "name": job.name,
                "last_backup_at": job.ended_at,
                "last_backup_status": job.status,
                "last_backup_level": job.level,
                "last_backup_job_id": job.id,
            }
        )

    @staticmethod
    def _record_last_restore(metrics: MetricsStore, job: Job) -> None:
        metrics.upsert_last_restore(
            {
                "uuid": job.uuid,
                "cluster": job.cluster,
                "name": job.name,
                "last_restore_at": job.ended_at,
                "last_restore_status": job.status,
                "last_restore_level": job.level,
                "last_restore_job_id": job.id,
            }
        )

    @staticmethod
    def _record_last_verify(metrics: MetricsStore, job: Job) -> None:
        """vm_state last-verify from a standalone verify job or a backup's
        inline verify phase (`succeeded` is only set after that phase passes;
        `verify_failed` marks a clean backup whose verify failed). A backup
        whose VM disabled verify records nothing — no verify ran."""
        if job.kind == "verify":
            status = job.status
        elif job.kind == "backup" and job.status == "succeeded" and job.verify:
            status = "succeeded"
        elif job.kind == "backup" and job.verify_failed:
            status = "failed"
        else:
            return
        metrics.upsert_last_verify(
            {
                "uuid": job.uuid,
                "cluster": job.cluster,
                "name": job.name,
                "last_verify_at": job.ended_at,
                "last_verify_status": status,
                "last_verify_job_id": job.id,
            }
        )

    def _record_chain_sizes(
        self, metrics: MetricsStore, job: Job
    ) -> dict[str, Any] | None:
        """Authoritative sizes for the chain this backup wrote (dump + stat).

        Upserts the finalize-owned chain_stats columns (chain totals) and
        returns this job's own delta — an increment's logical/stored bytes are
        the chain totals minus the previous ones, so the per-backup summary
        reflects that run's compression, not the whole chain's.
        """
        out_dir = job.output_dir
        if out_dir is None or job.repository is None:
            return None
        rotation, chain = out_dir.parent.name, out_dir.name
        cfg = self._config()
        argv = build_dump_argv(
            cfg.config.runner.restore_command,
            out_dir,
            backup_dir=job.repository_dir or pathlib.Path("/"),
            uuid=job.uuid,
        )
        dump: str | None = None
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=600)
            dump = result.stdout if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            logger.debug("job %s: chain dump failed", job.id, exc_info=True)
        stats = catalog.parse_dump_stats(dump)
        logical = stats["logical_bytes"] if stats else None
        stored = catalog.chain_stored_bytes(out_dir)
        if logical is None and stored is None:
            return None
        prev = metrics.get_chain(job.repository, job.uuid, rotation, chain)
        metrics.upsert_chain_sizes(
            {
                "repository": job.repository,
                "uuid": job.uuid,
                "rotation": rotation,
                "chain": chain,
                "logical_bytes": logical,
                "stored_bytes": stored,
                "compression_ratio": (logical / stored if logical and stored else None),
                "computed_at": _now(),
            }
        )

        def delta(now: int | None, before: Any) -> int | None:
            if now is None:
                return None
            if isinstance(before, int) and 0 < before <= now:
                return now - before
            return now

        job_logical = delta(logical, prev.get("logical_bytes") if prev else None)
        job_stored = delta(stored, prev.get("stored_bytes") if prev else None)
        return {
            "logical_bytes": job_logical,
            "stored_bytes": job_stored,
            "compression_ratio": (
                job_logical / job_stored if job_logical and job_stored else None
            ),
        }

    @staticmethod
    def _record_summary(
        metrics: MetricsStore,
        job: Job,
        samples: "list[tuple[float, resource.Sample]]",
        duration: float,
        chain_sizes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute + store one coarse per-job aggregate from the fine samples.

        Disk bytes are physical block counters on a local repo, or the
        syscall-minus-socket approximation on a network share. Byte totals come
        from the last (cumulative) sample; peak from the max inter-sample rate.
        `chain_sizes` (backups only) carries this run's authoritative
        logical/stored bytes + compression from the chain dump. Returns the
        recorded row (for SSE fan-out).
        """
        fs = storage.filesystem_info(job.repository_dir or "/")
        net_in = net_out = disk_read = disk_write = 0
        peak_disk_write = peak_net = 0.0
        if samples:
            _, last = samples[-1]
            net_in, net_out = last.sock_rx, last.sock_tx
            if fs.block_io:
                disk_read, disk_write = last.read_bytes, last.write_bytes
            else:
                disk_read = max(0, last.rchar - last.sock_rx)
                disk_write = max(0, last.wchar - last.sock_tx)
            prev: tuple[float, resource.Sample] | None = None
            for cur in samples:
                if prev is not None:
                    dt = cur[0] - prev[0]
                    if dt > 0:
                        if fs.block_io:
                            dw = cur[1].write_bytes - prev[1].write_bytes
                        else:
                            dw = (cur[1].wchar - cur[1].sock_tx) - (
                                prev[1].wchar - prev[1].sock_tx
                            )
                        dn = (cur[1].sock_rx + cur[1].sock_tx) - (
                            prev[1].sock_rx + prev[1].sock_tx
                        )
                        peak_disk_write = max(peak_disk_write, max(0.0, dw) / dt)
                        peak_net = max(peak_net, max(0.0, dn) / dt)
                prev = cur
        sizes = chain_sizes or {}
        # A short job (<2 samples) records no rate and maybe no totals; fall back
        # to the chain dump's authoritative bytes so the summary tiles aren't 0.
        if not disk_write and sizes.get("stored_bytes"):
            disk_write = sizes["stored_bytes"]
        if not net_in and sizes.get("logical_bytes"):
            net_in = sizes["logical_bytes"]
        avg_disk_write = disk_write / duration if duration > 0 else 0.0
        avg_net = (net_in + net_out) / duration if duration > 0 else 0.0
        # Verify time for this run: the stamped `verify` phase(s) — a backup's
        # inline verify or a standalone verify job. None when no verify ran.
        verify_seconds = sum(
            c["duration_seconds"]
            for c in job.commands
            if c.get("phase") == "verify" and c.get("duration_seconds") is not None
        )
        ran_verify = any(c.get("phase") == "verify" for c in job.commands)
        row = {
            "job_id": job.id,
            "uuid": job.uuid,
            "repository": job.repository,
            "level": job.level,
            "kind": job.kind,
            "ts": job.ended_at,
            "duration_seconds": duration,
            "fstype": fs.fstype,
            "block_io": 1 if fs.block_io else 0,
            "net_in_bytes": net_in,
            "net_out_bytes": net_out,
            "disk_read_bytes": disk_read,
            "disk_write_bytes": disk_write,
            "avg_disk_write_bps": avg_disk_write,
            "peak_disk_write_bps": peak_disk_write,
            "avg_net_bps": avg_net,
            "peak_net_bps": peak_net,
            "logical_bytes": sizes.get("logical_bytes"),
            "stored_bytes": sizes.get("stored_bytes"),
            "compression_ratio": sizes.get("compression_ratio"),
            "verify_seconds": verify_seconds if ran_verify else None,
        }
        metrics.record_summary(row)
        return row

    def backfill_last_backup(self) -> int:
        """Seed vm_state last-backup from job history for VMs missing it.

        Makes the VMs list correct on a fresh metrics DB without waiting for the
        next backup. Only fills VMs that have no last-backup recorded yet.
        """
        metrics = self._metrics()
        store = self._job_store()
        if metrics is None or store is None:
            return 0
        count = 0
        for cluster in self._config().clusters:
            for vm in cluster.vms:
                existing = metrics.get_vm(vm.uuid)
                if existing and existing.get("last_backup_at"):
                    continue
                rows = store.query(uuid=vm.uuid, kind="backup", limit=1)
                if not rows:
                    continue
                r = rows[0]
                metrics.upsert_last_backup(
                    {
                        "uuid": vm.uuid,
                        "cluster": cluster.name,
                        "name": vm.name,
                        "last_backup_at": r.get("ended_at") or r.get("created_at"),
                        "last_backup_status": r.get("status"),
                        "last_backup_level": r.get("level"),
                        "last_backup_job_id": r.get("id"),
                    }
                )
                count += 1
        return count

    def prune_history(self, before_ts: str) -> int:
        """Prune job rows older than `before_ts` and remove their on-disk logs."""
        store = self._job_store()
        if store is None:
            return 0
        ids = store.prune(before_ts)
        for job_id in ids:
            # The log path is keyed by uuid+job_id; the row is gone, so glob the
            # per-uuid log dirs for this id and unlink any match.
            log_root = self._config().config.system.state_dir / "logs"
            for path in log_root.glob(f"*/{job_id}.log"):
                path.unlink(missing_ok=True)
        return len(ids)

    # ---- free-space guard --------------------------------------------------

    async def _estimate_backup_size(
        self,
        spec: BackupSpec,
        level: str,
        hv: Hypervisor,
        vm: Vm,
        exclude_disks: list[str],
        probes: list[list[str]],
    ) -> int:
        """Estimate the bytes this backup will write (0 if the guard is off).

        Increments/differentials: ask virtnbdbackup for the dirty-data size
        (`--printonly`). Fulls/copies (or if that fails): sum the included
        disks' on-disk sizes. Best-effort — a failure returns 0 (this job then
        reserves nothing, but the floor still holds against known reservations).
        """
        if self._config().config.backup.min_free_percent <= 0:
            return 0  # guard disabled → skip the (subprocess) estimate entirely
        if level in ("inc", "diff"):
            size = await asyncio.to_thread(self._printonly_estimate, spec)
            if size is not None:
                return size
        return await asyncio.to_thread(
            self._disk_size_estimate, hv, vm.uuid, exclude_disks, probes
        )

    def _printonly_estimate(self, spec: BackupSpec) -> int | None:
        argv = build_backup_argv(spec) + ["--printonly"]
        timeout = self._config().config.runner.discovery_timeout
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("size estimate (--printonly) failed to run: %s", exc)
            return None
        if result.returncode != 0:
            logger.warning(
                "size estimate (--printonly) exited %s: %s",
                result.returncode,
                result.stderr.strip()[:200],
            )
            return None
        match = _ESTIMATE_RE.search(result.stdout)
        return int(match.group(1)) if match else None

    def _disk_size_estimate(
        self,
        hv: Hypervisor,
        uuid: str,
        exclude_disks: list[str],
        probes: list[list[str]],
    ) -> int:
        cfg = self._config()
        try:
            sizes = discovery.disk_sizes(
                hv,
                uuid,
                cfg.config.runner.virsh_command,
                record=probes.append,
                timeout=cfg.config.runner.discovery_timeout,
                ssh_dir=cfg.config.system.qemu_ssh,
                tls_dir=cfg.config.system.qemu_tls,
            )
        except Exception as exc:  # best-effort: never block a backup on estimation
            logger.warning("disk size estimate for %s failed: %s", uuid, exc)
            return 0
        excluded = set(exclude_disks)
        return sum(size for dev, size in sizes.items() if dev not in excluded)

    def _check_free_space(self, job: Job) -> None:
        """Refuse a backup that would breach its repository volume's free-space floor.

        Reserves space for this job *and* every other running/queued backup
        WRITING TO THE SAME REPOSITORY, so as they all complete that volume still
        keeps `min_free_percent` free. Raises JobError (→ the job fails with the
        reason) when it wouldn't.
        """
        cfg = self._config()
        backup_dir = job.repository_dir
        min_pct = cfg.config.backup.min_free_percent
        if backup_dir is None or min_pct <= 0:
            return
        try:
            usage = storage.volume_usage(backup_dir)
        except OSError as exc:  # can't stat → don't block; log it
            logger.warning("job %s: could not stat backup volume: %s", job.id, exc)
            return
        total, free = usage["total_bytes"], usage["free_bytes"]
        # Only reservations for the same repository compete for this volume.
        reserved = sum(
            b for repo, b in self._reservations.values() if repo == job.repository
        )
        floor = total * min_pct / 100.0
        if free - reserved < floor:
            raise JobError(
                f"insufficient free space in repository '{job.repository}' "
                f"({backup_dir}): {free:,} B free, {reserved:,} B reserved for "
                f"running/queued backups, must keep {min_pct:g}% ({floor:,.0f} B) free"
            )

    # ---- execution ---------------------------------------------------------

    async def _exec_phase(
        self,
        job: Job,
        argv: list[str],
        phase: str,
        log_file: "TextIO | None",
    ) -> tuple[int, bool]:
        """Launch one subprocess for `phase`, stream its output, return (rc, timed_out).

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
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # own process group → addressable for cancel
            )
        except OSError as exc:
            raise JobError(f"failed to launch {argv[0]}: {exc}") from exc
        job.proc = proc
        if job.status == "cancelling" and job.kill_task is None:
            # A cancel that raced the launch — it ran after the gate above but
            # before job.proc was set, so cancel() saw no process to signal.
            # Tear the just-launched process down now.
            self._signal(proc, signal.SIGTERM)
            job.kill_task = asyncio.create_task(self._kill_after_grace(job))

        async def consume() -> int:
            assert proc.stdout is not None
            # Progress bars stream live as "progress" (rendered in place) but are
            # NEVER persisted — otherwise the log and UI fill with thousands of
            # near-identical frames. A frame is either a \r-redraw OR a tqdm bar
            # line (matched by its "<pct>%|" signature): virtnbdbackup's
            # positioned multi-disk bars end each frame with \n, not \r, so the
            # terminator alone isn't enough.
            async for text, term in _iter_output(proc.stdout):
                # Strip ANSI control sequences (tqdm multi-bar emits cursor-move
                # escapes like ESC[A even with --nocolor); left in, they show up
                # as literal "[A" in the log/stream.
                text = _ANSI_RE.sub("", text)
                if term == "\r" or _PROGRESS_RE.search(text):
                    if text.strip():  # skip empty / escape-only frames
                        self._publish(job, "progress", text)
                    continue
                if not text.strip():
                    continue  # drop tqdm clear/padding (blank) lines
                if log_file is not None:
                    # Block-buffered: a memcpy; disk writes per ~8 KiB.
                    log_file.write(text + "\n")
                self._publish(job, "line", text)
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
    def _threshold_skipped(job: Job) -> bool:
        """True if virtnbdbackup skipped the backup (increment below --threshold).

        Detected from its output line, since it exits 0 either way. Only the
        current run's lines are present at this point (before any verify phase).
        """
        return any(_SKIPPED_RE.search(line) for line in job.lines)

    @staticmethod
    def _classify_failure(job: Job) -> _FailureClass | None:
        """Match the job's captured output against known failure signatures.

        Returns the first `_FailureClass` whose pattern appears anywhere in the
        output, or None. Scanned newest-line-first so that when a retry appended
        a second attempt's output, its failure wins.
        """
        for line in reversed(job.lines):
            for cls in _FAILURE_CLASSES:
                if cls.pattern.search(line):
                    return cls
        return None

    def _failure_reason(
        self, job: Job, rc: int, failure: "_FailureClass | None" = None
    ) -> str:
        """An actionable error for a failed job — the classifier hint, or the code.

        Pass `failure` to reuse an already-computed classification for the same
        `job.lines`; omit it to classify on demand.
        """
        if failure is None:
            failure = self._classify_failure(job)
        return failure.hint if failure is not None else f"exit code {rc}"

    async def _remediate_and_retry(
        self,
        job: Job,
        argv: list[str],
        phase: str,
        log_file: "TextIO | None",
        failure: _FailureClass,
    ) -> tuple[int, bool]:
        """Run the failure's one-shot recovery, then re-run the backup once.

        Returns the retry's (rc, timed_out). `abort-retry` (stale block job)
        clears only the state-change lock, keeping the chain so an inc can
        continue. `clear-bitmap-retry` (dangling bitmap) runs the full
        chain-abandoning recovery — which removes the stranded `virtnbdbackup.*`
        bitmap via `recovery._clear_backup_bitmaps` — before retrying the
        (always-full) backup. Neither passes `output_dir`, so the fresh chain
        this run created is never deleted.
        """
        checkpoints = failure.remediation != "abort-retry"
        action = (
            "clearing the stale block job"
            if failure.remediation == "abort-retry"
            else "clearing the dangling bitmap"
        )
        logger.info("job %s: %s; %s and retrying once", job.id, failure.name, action)
        self._publish(
            job, "line", f"[nc-backup] {failure.name}: {action} and retrying once"
        )
        await self._run_recovery(job, checkpoints=checkpoints)
        return await self._exec_phase(job, argv, phase, log_file)

    async def _verify_after_backup(
        self, job: Job, mkdirs: list[pathlib.Path], log_file: "TextIO | None"
    ) -> None:
        """Verify the just-written chain in place; a failure fails the job.

        Runs `virtnbdrestore -o verify` on the chain dir (mkdirs[0]). On failure
        the job is marked `failed` and flagged `verify_failed` so the finally
        alerts but keeps the chain and skips hypervisor recovery (the backup
        process exited cleanly — there's no leftover state to undo).
        """
        chain_dir = mkdirs[0] if mkdirs else None
        if chain_dir is None:
            return
        cfg = self._config()
        argv = build_verify_argv(
            cfg.config.runner.restore_command,
            chain_dir,
            backup_dir=job.repository_dir or pathlib.Path("/"),
            ssh_dir=cfg.config.system.qemu_ssh,
            uuid=job.uuid,
        )
        # The "verify" command event marks the phase boundary in the stream/UI;
        # no banner line (it would land in job.lines → the stored log).
        # Sample the verify subprocess into its own series (kind="verify"): its
        # /proc counters restart at 0, so its samples must stay separate from the
        # backup phase's (both for per-process rates and the backup summary math).
        sampler = self._start_sampler(job, "verify")
        try:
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
                else f"backup verification failed (exit code {rc})"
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
    ) -> None:
        log_file = None
        sampler: _ResourceSampler | None = None
        try:
            # Prepare the job workspace *inside* the try: creating the per-VM log
            # dir/file can fail (e.g. the backup dir isn't writable by the service
            # user). Keeping it here means such a failure marks the job `failed`
            # with a reason, instead of killing the task and freezing it at
            # `queued` with a swallowed exception.
            log_path = self._log_path(job.uuid, job.id)
            if log_path is not None:
                try:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_file = log_path.open("w", encoding="utf-8")
                except OSError as exc:
                    raise JobError(
                        f"cannot write job log under {log_path.parent}: {exc}"
                    ) from exc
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
                # Sample the data-moving process's disk/network counters for the
                # duration of this phase only. A backup's inline verify phase gets
                # its own sampler (see _verify_after_backup), tagged kind="verify",
                # so it draws as a separate series and stays out of this phase's
                # summary math. Standalone verify jobs are sampled too — without a
                # sampler no summary (and no verify_seconds) records.
                if phase in ("backup", "restore", "verify"):
                    sampler = self._start_sampler(job, phase)
                rc, timed_out = await self._exec_phase(job, argv, phase, log_file)
                if sampler is not None:
                    await sampler.stop()
                # A backup that failed on a recoverable condition gets one
                # automatic recovery + in-place retry, so a crashed prior run (or
                # a stranded bitmap) doesn't force the operator to wait for the
                # next scheduled backup. One retry only — a failure that survives
                # it is a real problem, reported via the classifier hint.
                classified: "_FailureClass | None" = None
                if (
                    phase == "backup"
                    and rc != 0
                    and not timed_out
                    and job.status != "cancelling"
                ):
                    classified = self._classify_failure(job)
                    if classified is not None and classified.remediation is not None:
                        rc, timed_out = await self._remediate_and_retry(
                            job, argv, phase, log_file, classified
                        )
                        classified = (
                            None  # retry appended output — reclassify on demand
                        )
                job.exit_code = rc
                if job.status == "cancelling":
                    job.status = "cancelled"
                elif rc == 0 and not timed_out:
                    # Stay `running` until every phase of this job has finished;
                    # `succeeded` is set only at the very end, so a mid-job phase
                    # (verify, per-disk restore) never surfaces as done.
                    if phase == "backup" and self._threshold_skipped(job):
                        # virtnbdbackup exits 0 without writing anything when an
                        # increment's dirty data is below the VM's --threshold.
                        # Not a real backup: mark `skipped`, don't verify (no new
                        # data, existing chain untouched).
                        job.status = "skipped"
                    elif phase == "backup":
                        # A backup is only trustworthy once verified: run verify
                        # as a second phase in the SAME job (same lock/log/stream),
                        # unless the VM opts out (`verify: false`).
                        # It flips the job to `failed` on failure (finally alerts,
                        # chain kept — see `verify_failed`); otherwise the job
                        # stays `running` and we mark it succeeded below.
                        # The chain is fully written now, so it is no longer
                        # "partial": drop cleanup_output so a cancel or crash
                        # during verify keeps the good chain instead of deleting it.
                        job.cleanup_output = None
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
                        if job.status == "running":
                            job.status = "succeeded"
                else:
                    job.status = "failed"
                    job.error = job.error or self._failure_reason(job, rc, classified)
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
            # Post-run cleanup / recovery. Guarded so a cleanup failure can never
            # leak the per-VM lock or the nbd port (which would wedge the VM at
            # "already running" forever). A SIGTERM cancel that exited cleanly
            # (virtnbdbackup tore itself down) needs only the partial output
            # removed; a hard failure additionally recovers the hypervisor and
            # alerts. (SIGKILL-escalated cancels recover in `_kill_after_grace`.)
            try:
                if job.kill_task is not None:
                    # A SIGKILL-escalated cancel owns hypervisor recovery; wait
                    # for it so the per-VM lock isn't released (and no new job
                    # starts) while that cleanup is still in flight.
                    await job.kill_task
                if job.status == "cancelled":
                    if job.recovered:
                        # A SIGKILL-escalated cancel already ran full hypervisor
                        # recovery (chain abandoned) — next backup is a full.
                        pass
                    elif job.level in ("inc", "diff") and job.output_dir is not None:
                        # Clean SIGTERM cancel of a chain-continuing inc/diff:
                        # surgically revert the interrupted leaf checkpoint so the
                        # chain stays continuable and the next backup runs an inc.
                        # If the revert fails, chain_intact stays falsey → the next
                        # backup's pre-flight recovery abandons the chain and it
                        # falls back to a full (fail closed).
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
                    if not job.recovered:  # not already done by a SIGKILL escalation
                        await self._run_recovery(job, output_dir=job.cleanup_output)
                    await self._notify_failure(job)
                elif job.status == "failed":
                    self._remove_partial(job)
                elif job.status == "succeeded" and job.kind == "backup":
                    # A clean backup clears the VM's successive-failure streak.
                    await self._reset_failure_streak(job.uuid)
                    # A new chain's base (full/copy) records the compression it
                    # was written with, so mounts of a compressed chain can be
                    # denied and a later compression toggle forces a fresh chain.
                    # inc/diff continue an existing chain and must not overwrite.
                    if job.level in ("full", "copy") and job.output_dir is not None:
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
        proc = job.proc
        if proc is not None and proc.returncode is None:
            self._signal(proc, signal.SIGTERM)
            job.kill_task = asyncio.create_task(self._kill_after_grace(job))
        elif (
            proc is None
            and job.status == "cancelling"
            and job.run_task is not None
            and not job.run_task.done()
        ):
            # Still parked on a concurrency gate with no process to signal:
            # interrupt the wait so it resolves to `cancelled` now instead of
            # hanging until a slot frees; _run's CancelledError handler
            # finalizes it. The `status == "cancelling"` guard is load-bearing:
            # if the parked task woke during the persist above and already
            # resolved to `cancelled` (it's now running its `finally`), we must
            # NOT cancel it — doing so would interrupt that teardown before it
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
        proc = job.proc
        if proc is None:
            return
        try:
            await asyncio.wait_for(proc.wait(), _CANCEL_GRACE_SECONDS)
            return  # exited within the grace period — SIGTERM teardown worked
        except TimeoutError:
            pass
        logger.warning(
            "job %s: still running %.0fs after SIGTERM; escalating to SIGKILL "
            "+ hypervisor recovery",
            job.id,
            _CANCEL_GRACE_SECONDS,
        )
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
    def _signal(proc: asyncio.subprocess.Process, sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except ProcessLookupError:
            pass

    # ---- pub/sub -----------------------------------------------------------

    @staticmethod
    def _offer(queue: asyncio.Queue[Any], item: Any) -> None:
        """Non-blocking enqueue; on overflow drop the oldest entry.

        A subscriber that stops draining (stalled SSE client) loses its
        oldest events instead of growing its queue without bound.
        """
        while True:
            try:
                queue.put_nowait(item)
                return
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue

    def _publish(self, job: Job, kind: str, data: Any) -> None:
        if kind == "line":
            job.lines.append(data)
        elif kind == "command":
            job.commands.append(data)
        elif kind == "progress":
            # Overwrite, don't accumulate — it's an in-place redraw.
            job.progress = data
        for queue in list(job.subscribers):
            self._offer(queue, (kind, data))

    async def event_stream(self, job: Job) -> AsyncIterator[Event]:
        """Replay the buffered lines then follow live until terminal.

        The snapshot-then-register is done without awaiting, so it is atomic
        against `_publish` on the single event loop — no lines are missed or
        duplicated.
        """
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=_SUBSCRIBER_BUFFER)
        backlog: list[Event] = [("command", c) for c in job.commands]
        backlog += [("line", line) for line in job.lines]
        if job.progress is not None:  # current bar frame, once
            backlog.append(("progress", job.progress))
        finished = job.status in TERMINAL
        if finished:
            backlog.append(("status", job.status))
        else:
            job.subscribers.add(queue)
        try:
            for event in backlog:
                yield event
            if finished:
                return
            while True:
                event = await queue.get()
                yield event
                if event[0] == "status" and event[1] in TERMINAL:
                    return
        finally:
            job.subscribers.discard(queue)

    async def replay(self, job_id: str) -> AsyncIterator[Event]:
        """Re-emit a finished job's stored log + terminal status (from disk).

        Runs on the event loop (SSE generator), so the store read and the
        whole-log read are offloaded.
        """
        store = await asyncio.to_thread(self._job_store)
        record = await asyncio.to_thread(store.get, job_id) if store else None
        if record is None:
            return
        for command in json.loads(record["commands"]) if record.get("commands") else []:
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

    def _alloc_port(self) -> int:
        port = _NBD_PORT_BASE
        while port in self._used_ports:
            port += 1
        self._used_ports.add(port)
        return port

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
