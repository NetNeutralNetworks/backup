"""Job manager: run backups/restores as async subprocesses, one per VM.

This module runs a job: its phases, clean cancellation (SIGTERM grace →
SIGKILL + hypervisor recovery), failure recovery/alerting and retention.
Mixins hold the rest: taking a job on (`submit`), the per-UUID lock, NBD
ports and slots (`gates`), live output pub/sub (`events`) and durable history
via the SQLite `JobStore` (`history`).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import pathlib
import re
import shutil
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, BinaryIO, TextIO

from ..config import (
    AppConfig,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from ..hypervisor import recovery
from ..metrics.store import MetricsStore
from ..repository import catalog
from ..store import JobStore
from ..util import utcnow_iso as _now
from . import cloudstack as cs_jobs
from .engine import (
    ANSI_RE,
    PROGRESS_RE,
    LogRecord,
    build_local_chain_argv,
    iter_output,
    parse_log_record,
    split_log_records,
    with_nbd_port,
)
from .errors import JobError, VmReservation
from .events import JobEventsMixin
from .gates import JobGatesMixin
from .history import JobHistoryMixin
from .job import TERMINAL, Job, _FailureClass, _Plan, _Skipped
from .metrics import JobMetricsMixin, _ResourceSampler
from .notifications import Notifier
from .rbd import RbdJobsMixin
from .slots import Slots
from .space import JobSpaceMixin
from .submit import JobSubmitMixin

logger = logging.getLogger(__name__)

# virtnbdbackup's log message when an increment is below --threshold (exit 0,
# no data written). Its text is the only signal that a backup was skipped.
_SKIPPED_RE = re.compile(r"skipping backup", re.IGNORECASE)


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
    # libnbd's error when the kernel drops the connection (--nbd-timeout); over
    # TLS it reports any failed read or write of the socket this way. Not
    # nbd_connect_*: the tools log those while they retry the connection.
    _FailureClass(
        name="nbd-connection-lost",
        pattern=re.compile(
            r"nbd_(?!connect)\w+: .*(timed out|Error in the (pull|push) function)",
            re.IGNORECASE,
        ),
        hint=(
            "the NBD data connection to the hypervisor was lost or stalled for "
            "longer than runner.nbd_timeout; check the network between the "
            "backup server and the hypervisor's NBD address, then run the job "
            "again"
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

_CANCEL_GRACE_SECONDS = 60.0
_KILL_WAIT_SECONDS = 10.0
_MAX_PLANNING = 8  # backups finding their VM at once
# Finished jobs kept in the live registry for cheap detail/stream replay;
# older ones are evicted (their record + log live on in the store / on disk).
_FINISHED_JOBS_KEPT = 100


class JobManager(
    JobHistoryMixin,
    JobEventsMixin,
    JobGatesMixin,
    JobSubmitMixin,
    JobMetricsMixin,
    JobSpaceMixin,
    RbdJobsMixin,
    cs_jobs.CloudStackJobsMixin,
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
        # Catalog mutations also run in worker threads.
        self._active_lock = threading.Lock()
        self._active: dict[str, str | VmReservation] = {}
        # Submissions whose store write is under way (`_accept`).
        self._submissions: set[asyncio.Future] = set()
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
        # The gates read their limits from the config as it is now.
        self._sem = Slots(
            lambda: self._config().config.system.max_workers or os.cpu_count() or 4
        )
        # Backups planned at once: each logs in to its cluster's hosts.
        self._planning = asyncio.Semaphore(_MAX_PLANNING)
        # Concurrent backups per hypervisor and per repository, by name.
        self._hv_sems: dict[str, Slots] = {}
        self._repo_sems: dict[str, Slots] = {}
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

    async def start(self) -> None:
        """Bind to the service loop and require durable history for audit and scheduling."""
        self._loop = asyncio.get_running_loop()
        if await asyncio.to_thread(self._job_store) is None:
            raise RuntimeError("history database unavailable, refusing to start")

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
        with self._active_lock:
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
        logger.info("job %s: running %s", job.id, " ".join(command["argv"]))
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
                records: list[LogRecord | None] = [record]
                if record is None and (term == "\r" or PROGRESS_RE.search(text)):
                    # A record logged into the frame is one all the same.
                    frame, records = split_log_records(text)
                    if frame.strip():
                        self._publish(job, "progress", prefix + frame)
                for record in records:
                    self._note_output(job, record.message if record else text, record)
                    for line in (record.text if record else text).splitlines():
                        line = prefix + line
                        if log_file is not None:
                            # Block-buffered: a memcpy; disk writes per ~8 KiB.
                            log_file.write(line + "\n")
                        self._publish(job, "line", line)
            return await proc.wait()

        consume_task = asyncio.create_task(consume())
        job.readers.add(consume_task)
        try:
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
                    self._say(job, log_file, f"[nc-backup] {job.error}; terminating")
                    self._signal(proc, signal.SIGTERM)
                    if job.kill_task is None:
                        job.kill_task = asyncio.create_task(self._kill_after_grace(job))
            rc = await consume_task
        except BaseException:
            # A failed log write or a cancelled reader must not leave the
            # process writing to a chain after we release its VM.
            if job.stuck:
                raise JobError("process did not exit after SIGKILL") from None
            consume_task.cancel()
            await asyncio.gather(consume_task, return_exceptions=True)
            self._signal(proc, signal.SIGTERM)

            async def drain() -> None:
                stream = proc.stderr if stdout else proc.stdout
                assert stream is not None
                while await stream.read(65536):
                    pass
                await proc.wait()

            try:
                await asyncio.wait_for(drain(), _CANCEL_GRACE_SECONDS)
            except TimeoutError:
                self._signal(proc, signal.SIGKILL)
                await self._docker_kill(job)
                try:
                    await asyncio.wait_for(drain(), _KILL_WAIT_SECONDS)
                except TimeoutError:
                    job.stuck = True
                    raise JobError("process did not exit after SIGKILL") from None
            raise
        finally:
            job.readers.discard(consume_task)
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
        `job.threshold_skipped` — it exits 0 either way. The first error
        record is kept in `job.logged_error`.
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
        if record is not None and record.level in ("ERROR", "CRITICAL"):
            # Never empty: an exception without a message logs none.
            last = (record.exception or "").strip().rpartition("\n")[2]
            if job.logged_error is None:
                job.logged_error = record.message.strip() or last or "no message"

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
        self._say(
            job, log_file, f"[nc-backup] {failure.name}: {action} and retrying once"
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
        phase succeeded; the job fails when it raises. A backup or restore
        comes with `plan` instead, which yields those once it has asked the
        hypervisor."""
        self._loop = asyncio.get_running_loop()
        preserve_queue = primary_started = False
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
                extra_phases, finish = planned.extra_phases, planned.finish
            # Only a dir we create this run is safe to delete on failure/cancel;
            # continuing an existing chain must never remove its earlier backups.
            output_target = mkdirs[0] if mkdirs else None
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
                        if directory == output_target:
                            try:
                                directory.mkdir(parents=True)
                            except FileExistsError:
                                if not directory.is_dir():
                                    raise
                            else:
                                job.cleanup_output = directory
                        else:
                            directory.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise JobError(f"cannot create backup output dir: {exc}") from exc
                if phase == "backup":
                    self._check_free_space(job)
                if phase == "backup" and recover_preflight:
                    logger.info(
                        "job %s: last run for %s was broken; recovering pre-flight",
                        job.id,
                        job.uuid,
                    )
                    await self._run_recovery(job)  # no output_dir: keep the fresh chain
                if phase in ("backup", "restore"):
                    # Settle the NBD port now, not at submit: this job may have
                    # been queued for hours, and the hypervisor may have picked up
                    # a listener on the reserved port since.
                    argv, *rest = await self._rebind_nbd_port(
                        job, [argv, *(extra_phases or [])], nbd_host, log_file
                    )
                    extra_phases = rest or None
                # Sample this phase only; a backup's inline verify gets its own
                # sampler (see _verify_after_backup) so it draws as a separate series
                # and stays out of this phase's summary math. Standalone verify jobs
                # need one too — without a sampler no summary records.
                if phase in ("backup", "restore", "verify"):
                    sampler = self._start_sampler(job, phase)
                try:
                    if primary is not None:
                        primary_started = True
                        rc, timed_out = await primary(log_file)
                    else:
                        rc, timed_out = await self._exec_phase(
                            job, argv, phase, log_file
                        )
                finally:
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
                        job.backup_complete = True
                        job.cleanup_output = None
                        await self._cloudstack_save_spec(job, log_file)
                        if job.verify:
                            await self._verify_after_backup(job, mkdirs, log_file)
                        else:
                            self._say(
                                job,
                                log_file,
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
                preserve_queue = job.kind == "backup" and job.status == "queued"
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
            if preserve_queue:
                self._release_job(job)
                self._jobs.pop(job.id, None)
            else:
                untouched = plan is not None and (
                    not job.planned
                    or (phase == "backup" and not primary_started and not job.procs)
                )
                await self._finish_job(job, sampler, untouched)

    def _release_job(self, job: Job) -> None:
        self._release_vm(job.uuid)
        self._reservations.pop(job.id, None)
        if job.nbd_port is not None:
            self._used_ports.discard(job.nbd_port)

    async def _finish_job(
        self,
        job: Job,
        sampler: _ResourceSampler | None,
        untouched: bool,
    ) -> None:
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
            if job.stuck:
                job.status = "failed"
                job.error = "process did not exit after SIGKILL, VM remains locked"
                logger.error("job %s: %s", job.id, job.error)
                if job.kind == "backup":
                    await self._notify_failure(job)
            elif untouched:
                self._remove_partial(job)
                # It touched neither the hypervisor nor the chain, which is
                # as the previous job left it.
                job.chain_intact = not job.last_broken
                if job.status == "failed" and job.kind == "backup":
                    await self._notify_failure(job)
            elif job.status == "cancelled":
                if job.backup_complete:
                    job.chain_intact = True
                elif job.recovered:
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
                if job.shutdown_requested and job.kind == "backup":
                    await self._notify_failure(job)
            elif job.verify_failed or (job.backup_complete and job.status == "failed"):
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
                        compress_chunk_size=job.compress_chunk_size,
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
            self._publish(job, "status", job.status)
            try:
                await self._persist_job(job)
            except Exception:  # pragma: no cover - defensive
                logger.exception("job %s: could not persist final state", job.id)
            finally:
                if not job.stuck:
                    self._release_job(job)
            self._emit_event("job.finished", job)
            try:
                await self._finalize_job_metrics(job, sampler)
            finally:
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

    async def shutdown(self) -> None:
        """Drain active jobs, leaving queued backups for resume_queued."""
        # A submission under way starts its jobs once stored: they are drained
        # with the rest. Shielded: cancelling the shutdown must not stop one.
        await asyncio.gather(
            *map(asyncio.shield, self._submissions), return_exceptions=True
        )
        await asyncio.sleep(0)  # let newly submitted tasks enter _run
        tasks = []
        for job in list(self._jobs.values()):
            task = job.run_task
            if task is None or task.done():
                continue
            if job.kind == "backup" and job.status == "queued":
                task.cancel()
            elif job.status not in TERMINAL and job.status != "cancelling":
                job.shutdown_requested = True
                job.error = "interrupted by service shutdown"
                tasks.append(self.cancel(job.id))
            tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel(self, job_id: str) -> bool | None:
        """None → no such job; False → already finished; True → cancelling."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.status in TERMINAL:
            return False
        if job.status == "cancelling":
            return True
        logger.info("job %s: cancellation requested", job_id)
        job.status = "cancelling"
        self._publish(job, "status", "cancelling")
        live = self._live_procs(job)
        if live:
            for proc in live:
                self._signal(proc, signal.SIGTERM)
            if job.kill_task is None:
                job.kill_task = asyncio.create_task(self._kill_after_grace(job))
        elif job.started_at is None and job.run_task is not None:
            # Give a just-submitted task a chance to enter its try/finally.
            await asyncio.sleep(0)
            if job.status == "cancelling" and job.started_at is None:
                job.run_task.cancel()
        try:
            await self._persist_job(job)
        except Exception:
            logger.exception("job %s: could not persist cancellation", job.id)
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
        # A task in uninterruptible kernel I/O can survive SIGKILL. Keep
        # its VM and port reserved and leave the chain alone in that case.
        pending = set()
        if job.readers:
            _, pending = await asyncio.wait(
                job.readers.copy(), timeout=_KILL_WAIT_SECONDS
            )
        if pending or self._live_procs(job):
            job.stuck = True
            for reader in pending:
                reader.cancel()
            return
        if job.backup_complete or job.kind == "verify":
            return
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
            try:
                await asyncio.wait_for(proc.wait(), _KILL_WAIT_SECONDS)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                logger.error("job %s: docker kill timed out", job.id)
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
            os.killpg(proc.pid, sig)
