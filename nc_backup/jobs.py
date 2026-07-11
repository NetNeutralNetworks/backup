"""In-memory job manager: run backups as async subprocesses, one per VM.

Step 4 scope: manual backup trigger, live line streaming (pub/sub), and clean
cancellation. History persistence (SQLite) and real host discovery arrive in
later steps — here the host is resolved by a placeholder (first hypervisor).
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import platform
import shutil
import signal
import uuid as uuidlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from . import catalog, discovery, recovery
from .config import AppConfig, BackupType, Cluster, Hypervisor, Vm
from .engine import (
    BackupSpec,
    RestoreSpec,
    build_backup_argv,
    build_restore_argv,
    chain_dir_name,
    redact_argv,
    rotation_dir_name,
)
from .notifications import Notifier
from .store import JobStore

logger = logging.getLogger(__name__)

TERMINAL = {"succeeded", "failed", "cancelled"}
_NBD_PORT_BASE = 20000
_CANCEL_GRACE_SECONDS = 10.0

# (kind, data) event; kind is "line" | "status" (data: str) or "command"
# (data: {"phase", "argv"}).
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
    kind: str  # "backup" (restore later)
    level: str
    hypervisor: str | None = None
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
    lines: list[str] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)  # {phase, argv}
    subscribers: set[asyncio.Queue[Event]] = field(default_factory=set)
    proc: asyncio.subprocess.Process | None = None
    # The SIGKILL-escalation task a cancel starts; `_run` awaits it before
    # releasing the per-VM lock so its recovery can't race a new submit.
    kill_task: asyncio.Task[None] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def summary(self) -> dict[str, Any]:
        keys = (
            "id", "uuid", "cluster", "hypervisor", "kind", "level", "status",
            "created_at", "started_at", "ended_at", "exit_code", "error",
        )
        data = {k: getattr(self, k) for k in keys}
        data["commands"] = list(self.commands)
        return data


class JobManager:
    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        *,
        notifier: Notifier | None = None,
        recover: Callable[..., recovery.RecoveryResult] | None = None,
    ) -> None:
        self._config = config_getter
        self._jobs: dict[str, Job] = {}  # live jobs (this process)
        self._active: dict[str, str] = {}  # uuid -> job_id
        self._used_ports: set[int] = set()
        self._events: set[asyncio.Queue[dict[str, Any]]] = set()  # global lifecycle stream
        # Failure alerts and conservative hypervisor cleanup. Both are
        # injectable so tests can substitute mocks.
        self.notifier = notifier if notifier is not None else Notifier(config_getter)
        self._recover = recover if recover is not None else recovery.recover
        workers = config_getter().system.max_workers or (os.cpu_count() or 4)
        self._sem = asyncio.Semaphore(workers)
        # Durable history — created lazily on first use (once a backup dir exists),
        # so merely constructing the app never touches the filesystem.
        self._store: JobStore | None = None
        self._store_initialized = False

    def _job_store(self) -> JobStore | None:
        if not self._store_initialized:
            self._store_initialized = True
            backup_dir = self._config().backup.dir
            if backup_dir is not None:
                self._store = JobStore(backup_dir / "state" / "jobs.db")
                self._store.recover_orphans()  # a prior crash left jobs "active"
        return self._store  # a prior crash left jobs "active"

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

    def history(self, **filters: Any) -> list[dict[str, Any]]:
        """Newest-first job history (from the store; in-memory fallback)."""
        store = self._job_store()
        if store is not None:
            rows = store.query(**filters)
            for row in rows:  # lean list — commands only in per-job detail
                row.pop("commands", None)
            return rows
        jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        summaries = [j.summary() for j in jobs][: filters.get("limit") or 50]
        for s in summaries:
            s.pop("commands", None)
        return summaries

    def _log_path(self, uuid: str, job_id: str) -> pathlib.Path | None:
        backup_dir = self._config().backup.dir
        if backup_dir is None:
            return None
        return backup_dir / uuid / "logs" / f"{job_id}.log"

    def _record(self, job: Job) -> None:
        store = self._job_store()
        if store is not None:
            row = job.summary()
            row["commands"] = json.dumps(row.get("commands") or [])
            store.upsert(row)

    def _add_command(self, job: Job, phase: str, argv: list[str]) -> None:
        """Record + broadcast an executed command (kept separate from output)."""
        self._publish(job, "command", {"phase": phase, "argv": redact_argv(argv)})

    def _emit_event(self, event_type: str, job: Job) -> None:
        payload = {"type": event_type, "job": job.summary()}
        for queue in list(self._events):
            queue.put_nowait(payload)

    # ---- submission --------------------------------------------------------

    async def submit_backup(self, cluster: Cluster, vm: Vm, level: str | None) -> Job:
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        cfg = self._config()
        # Reserve the uuid before the (awaited) discovery so a concurrent submit
        # for the same VM is rejected rather than racing.
        self._active[vm.uuid] = "pending"
        probes: list[list[str]] = []
        try:
            location = await asyncio.to_thread(
                discovery.locate, cluster.hypervisors, vm.uuid, cfg.runner.virsh_command,
                runner=discovery._default_runner, record=probes.append,
            )
            # "Back up only these disks" → exclude the complement (virtnbdbackup
            # --include is single-disk; --exclude takes a list).
            exclude_disks: list[str] = []
            if vm.disks:
                all_disks = await asyncio.to_thread(
                    discovery.list_disks,
                    location.hypervisor,
                    vm.uuid,
                    cfg.runner.virsh_command,
                    record=probes.append,
                )
                wanted = set(vm.disks)
                exclude_disks = [d for d in all_disks if d not in wanted]
            now = datetime.datetime.now(datetime.UTC)
            # Pick the chain folder + effective level (new full vs continue chain).
            output_dir, eff_level = self._resolve_chain(vm, level, now)
            # Pre-flight recovery when the VM's last run was broken (read before
            # this job is recorded, so it reflects the *previous* job).
            preflight = self._last_job_broken(vm.uuid)
            spec = self._build_spec(
                location.hypervisor, vm, location.name, output_dir, eff_level,
                exclude_disks,
            )
        except BaseException:
            self._active.pop(vm.uuid, None)
            raise
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            cluster=cluster.name,
            kind="backup",
            level=eff_level,
            hypervisor=location.hypervisor.name,
            nbd_port=spec.nbd_port,
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        for argv in probes:
            self._add_command(job, "discovery", argv)
        self._record(job)
        self._emit_event("job.queued", job)
        asyncio.create_task(
            self._run(
                job, build_backup_argv(spec),
                [spec.output_dir, spec.checkpoint_dir], "backup",
                recover_preflight=preflight,
            )
        )
        return job

    async def record_failed_submission(
        self, cluster: Cluster, vm: Vm, error: Exception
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
            cluster=cluster.name,
            kind="backup",
            level=str(vm.type),
            status="failed",
            ended_at=_now(),  # never started; created_at/ended_at bound it
            error=f"failed to start: {error}",
        )
        self._jobs[job.id] = job
        try:
            self._record(job)
        except Exception:  # pragma: no cover - defensive
            logger.exception("job %s: could not persist failed submission", job.id)
        self._emit_event("job.finished", job)
        await self._notify_failure(job)
        job.done.set()
        return job

    def is_active(self, uuid: str) -> bool:
        """Whether a job (backup or restore) is currently running for the VM."""
        return uuid in self._active

    async def submit_restore(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        output_path: str,
        rotation: str | None = None,
        chain: str | None = None,
        until: str | None = None,
        target_hypervisor: str | None = None,
        mode: str = "define",
        redefine: bool = False,
    ) -> Job:
        if vm.uuid in self._active:
            raise JobConflict(vm.uuid, self._active[vm.uuid])
        cfg = self._config()
        if cfg.backup.dir is None:
            raise ValueError("backup.dir is not configured")
        self._active[vm.uuid] = "pending"
        probes: list[list[str]] = []
        try:
            hv = await self._restore_target(cluster, vm, target_hypervisor, cfg, probes)
            rot, ch = self._resolve_restore_chain(cfg.backup.dir, vm.uuid, rotation, chain)
            output_dir = pathlib.Path(output_path)
            define = mode == "define"
            name = None
            if define:
                base = vm.name or vm.uuid
                name = base if redefine else f"{base}-restored"  # isolated by default
            rspec = RestoreSpec(
                command_template=cfg.runner.restore_command,
                uri=discovery.resolve_uri(hv),
                input_dir=catalog.chain_path(cfg.backup.dir, vm.uuid, rot, ch),
                output_dir=output_dir,
                nbd_ip=hv.nbd_ip or hv.fqdn,
                nbd_port=self._alloc_port(),
                nbd_tls=hv.nbd_tls,
                until=until,
                define=define,
                name=name,
                raw=vm.raw,
                backup_dir=cfg.backup.dir,
                ssh_dir=cfg.system.ssh_dir,
                hostname=platform.node(),
                uuid=vm.uuid,
            )
        except BaseException:
            self._active.pop(vm.uuid, None)
            raise
        job = Job(
            id=uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            cluster=cluster.name,
            kind="restore",
            level=mode,
            hypervisor=hv.name,
            nbd_port=rspec.nbd_port,
        )
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id
        for argv in probes:
            self._add_command(job, "discovery", argv)
        self._record(job)
        self._emit_event("job.queued", job)
        asyncio.create_task(
            self._run(job, build_restore_argv(rspec), [output_dir], "restore")
        )
        return job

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
                raise ValueError(f"unknown hypervisor '{target}' in cluster '{cluster.name}'")
            return hv
        if not cluster.hypervisors:
            raise ValueError(f"cluster '{cluster.name}' has no hypervisors")
        # Default to the current owner; a to-be-restored VM often isn't defined
        # anywhere, so fall back to the first hypervisor.
        try:
            location = await asyncio.to_thread(
                discovery.locate, cluster.hypervisors, vm.uuid, cfg.runner.virsh_command,
                runner=discovery._default_runner, record=probes.append,
            )
            return location.hypervisor
        except (discovery.DomainNotFound, discovery.DomainAmbiguous):
            return cluster.hypervisors[0]

    def _resolve_restore_chain(
        self, backup_dir: pathlib.Path, uuid: str, rotation: str | None, chain: str | None
    ) -> tuple[str, str]:
        if rotation and chain:
            if not catalog.chain_path(backup_dir, uuid, rotation, chain).is_dir():
                raise ValueError(f"no such backup chain {rotation}/{chain} for VM '{uuid}'")
            return rotation, chain
        if rotation or chain:
            raise ValueError("specify both 'rotation' and 'chain', or neither (latest)")
        chains = catalog.list_chains(backup_dir, uuid)  # newest first
        if not chains:
            raise ValueError(f"no backups found for VM '{uuid}'")
        return chains[0]["rotation"], chains[0]["chain"]

    def _last_job_broken(self, uuid: str) -> bool:
        """True if the VM's most recent job didn't complete cleanly (chain suspect)."""
        store = self._job_store()
        if store is None:
            return False
        recent = store.query(uuid=uuid, limit=1)
        return bool(recent) and recent[0]["status"] in (
            "failed", "cancelled", "interrupted"
        )

    def _resolve_chain(
        self, vm: Vm, level_req: str | None, now: datetime.datetime
    ) -> tuple[pathlib.Path, str]:
        """Choose the chain folder + effective level.

        A new full (its own chain folder) is started when full/copy is requested,
        for `copy` VMs, when the rotation period has no chain yet, or when the
        VM's last job was broken. Otherwise the latest chain is continued (inc).
        """
        cfg = self._config()
        if cfg.backup.dir is None:
            raise ValueError("backup.dir is not configured")
        period = cfg.backup.dir / vm.uuid / rotation_dir_name(vm, now)
        requested = level_req or vm.type.value
        chains = sorted(p for p in period.glob("*") if p.is_dir()) if period.exists() else []
        latest = chains[-1] if chains else None

        new_full = (
            requested in ("full", "copy")
            or vm.type == BackupType.COPY
            or latest is None
            or self._last_job_broken(vm.uuid)
        )
        if new_full:
            output = period / chain_dir_name(now)
            level = requested if requested in ("full", "copy") else (
                "copy" if vm.type == BackupType.COPY else "full"
            )
        else:
            output = latest
            level = requested if requested in ("inc", "diff") else "inc"
        return output, level

    def _build_spec(
        self,
        hv: Hypervisor,
        vm: Vm,
        domain: str,
        output_dir: pathlib.Path,
        level: str,
        exclude_disks: list[str] | None = None,
    ) -> BackupSpec:
        cfg = self._config()
        backup_dir = cfg.backup.dir
        if backup_dir is None:  # _resolve_chain already checked
            raise ValueError("backup.dir is not configured")
        return BackupSpec(
            command_template=cfg.runner.backup_command,
            uri=discovery.resolve_uri(hv),
            domain=domain,
            level=level,
            nbd_ip=hv.nbd_ip or hv.fqdn,
            nbd_port=self._alloc_port(),
            nbd_tls=hv.nbd_tls,
            output_dir=output_dir,
            checkpoint_dir=backup_dir / vm.uuid / "checkpoints",
            compress=vm.compress,
            start_domain=cfg.runner.start_domain,
            scratch_dir=cfg.runner.scratch_dir,
            backup_dir=backup_dir,
            ssh_dir=cfg.system.ssh_dir,
            hostname=platform.node(),
            uuid=vm.uuid,
            raw=vm.raw,
            exclude_disks=exclude_disks or None,
        )

    # ---- recovery & notifications -----------------------------------------

    def _cluster_hypervisors(self, cluster_name: str) -> list[Hypervisor]:
        cluster = next(
            (c for c in self._config().clusters if c.name == cluster_name), None
        )
        return list(cluster.hypervisors) if cluster is not None else []

    async def _run_recovery(
        self, job: Job, *, output_dir: pathlib.Path | None = None
    ) -> recovery.RecoveryResult | None:
        """Run conservative hypervisor cleanup for the job's VM (off the loop).

        Records each executed virsh command against the job (phase "recovery")
        so it shows up in the job detail + stream.
        """
        cfg = self._config()
        hypervisors = self._cluster_hypervisors(job.cluster)
        # The scratch dir is shared by all VMs and virtnbdbackup's scratch/
        # socket files aren't namespaced per domain, so clearing it while
        # another job is running would destroy that job's live state. Only
        # clear scratch when this job is the only active one.
        others_active = any(u != job.uuid for u in self._active)
        probes: list[list[str]] = []
        try:
            result = await asyncio.to_thread(
                self._recover,
                hypervisors,
                job.uuid,
                virsh_command=cfg.runner.virsh_command,
                scratch_dir=None if others_active else cfg.runner.scratch_dir,
                output_dir=output_dir,
                record=probes.append,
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

    async def _notify_failure(self, job: Job) -> None:
        message = f"nc-backup: backup failed for VM {job.uuid}"
        description = (
            f"cluster={job.cluster} hypervisor={job.hypervisor} level={job.level} "
            f"job={job.id} error={job.error or 'unknown'}"
        )
        await self.notifier.alert(message, description)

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

        No-op when retention resolves to None (keep forever) or the VM/backup
        dir is gone from config. `catalog.apply_retention` never deletes the
        newest functional chain, so the backup that just succeeded is safe.
        """
        cfg = self._config()
        backup_dir = cfg.backup.dir
        if backup_dir is None:
            return
        vm = next(
            (v for c in cfg.clusters for v in c.vms if v.uuid == job.uuid), None
        )
        if vm is None:
            return
        policy = cfg.retention_for(vm)
        if policy is None:
            return
        removed = catalog.apply_retention(
            backup_dir, job.uuid, policy.count, str(policy.unit)
        )
        for chain in removed:
            logger.info(
                "job %s: retention (%s %s) removed chain %s/%s",
                job.id, policy.count, policy.unit, chain["rotation"], chain["chain"],
            )

    # ---- execution ---------------------------------------------------------

    async def _run(
        self,
        job: Job,
        argv: list[str],
        mkdirs: list[pathlib.Path],
        phase: str,
        *,
        recover_preflight: bool = False,
    ) -> None:
        log_file = None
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
            async with self._sem:
                if job.status == "cancelling":
                    # Cancelled while still queued (waiting for a worker slot):
                    # don't start the process at all.
                    job.status = "cancelled"
                    return
                job.status = "running"
                job.started_at = _now()
                self._publish(job, "status", "running")
                self._add_command(job, phase, argv)
                self._record(job)
                self._emit_event("job.started", job)
                try:
                    for directory in mkdirs:
                        directory.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise JobError(f"cannot create backup output dir: {exc}") from exc
                if phase == "backup" and recover_preflight:
                    logger.info(
                        "job %s: last run for %s was broken; recovering pre-flight",
                        job.id, job.uuid,
                    )
                    await self._run_recovery(job)  # no output_dir: keep the fresh chain
                logger.info("job %s: running %s", job.id, " ".join(argv))
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *argv,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,  # own process group → addressable for cancel
                    )
                except OSError as exc:
                    job.error = f"failed to launch {argv[0]}: {exc}"
                    job.status = "failed"
                    return
                job.proc = proc
                assert proc.stdout is not None
                async for raw in proc.stdout:
                    line = raw.decode(errors="replace").rstrip("\n")
                    if log_file is not None:
                        log_file.write(line + "\n")
                    self._publish(job, "line", line)
                rc = await proc.wait()
                job.exit_code = rc
                if job.status == "cancelling":
                    job.status = "cancelled"
                elif rc == 0:
                    job.status = "succeeded"
                else:
                    job.status = "failed"
                    job.error = f"exit code {rc}"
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
                    self._remove_partial(job)
                elif job.status == "failed" and job.kind == "backup":
                    await self._run_recovery(job, output_dir=job.cleanup_output)
                    await self._notify_failure(job)
                elif job.status == "failed":
                    self._remove_partial(job)
                elif job.status == "succeeded" and job.kind == "backup":
                    # Retention runs while the per-VM lock is still held, so
                    # it can never race another job for this VM.
                    await asyncio.to_thread(self._apply_retention, job)
            except Exception:  # pragma: no cover - defensive
                logger.exception("job %s: post-run cleanup failed", job.id)
            finally:
                # These must happen no matter what, or the VM stays locked.
                self._active.pop(job.uuid, None)
                if job.nbd_port is not None:
                    self._used_ports.discard(job.nbd_port)
                self._publish(job, "status", job.status)
                try:
                    self._record(job)
                except Exception:  # pragma: no cover - defensive
                    logger.exception("job %s: could not persist final state", job.id)
                self._emit_event("job.finished", job)
                job.done.set()

    # ---- cancellation ------------------------------------------------------

    async def cancel(self, job_id: str) -> bool | None:
        """None → no such job; False → already finished; True → cancelling."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.status in TERMINAL:
            return False
        job.status = "cancelling"
        self._publish(job, "status", "cancelling")
        self._record(job)
        proc = job.proc
        if proc is not None and proc.returncode is None:
            self._signal(proc, signal.SIGTERM)
            job.kill_task = asyncio.create_task(self._kill_after_grace(job))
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
        self._signal(proc, signal.SIGKILL)
        await self._docker_kill(job)
        await self._run_recovery(job, output_dir=job.cleanup_output)

    async def _docker_kill(self, job: Job) -> None:
        """Best-effort `docker kill nc-backup-{uuid}` for a docker-runner job."""
        cfg = self._config()
        template = (
            cfg.runner.backup_command if job.kind == "backup"
            else cfg.runner.restore_command
        )
        if "docker" not in template:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "kill", f"nc-backup-{job.uuid}",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except OSError:
            pass

    @staticmethod
    def _signal(proc: asyncio.subprocess.Process, sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except ProcessLookupError:
            pass

    # ---- pub/sub -----------------------------------------------------------

    def _publish(self, job: Job, kind: str, data: Any) -> None:
        if kind == "line":
            job.lines.append(data)
        elif kind == "command":
            job.commands.append(data)
        for queue in list(job.subscribers):
            queue.put_nowait((kind, data))

    async def event_stream(self, job: Job) -> AsyncIterator[Event]:
        """Replay the buffered lines then follow live until terminal.

        The snapshot-then-register is done without awaiting, so it is atomic
        against `_publish` on the single event loop — no lines are missed or
        duplicated.
        """
        queue: asyncio.Queue[Event] = asyncio.Queue()
        backlog: list[Event] = [("command", c) for c in job.commands]
        backlog += [("line", line) for line in job.lines]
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
        """Re-emit a finished job's stored log + terminal status (from disk)."""
        store = self._job_store()
        record = store.get(job_id) if store else None
        if record is None:
            return
        for command in json.loads(record["commands"]) if record.get("commands") else []:
            yield ("command", command)
        log_path = self._log_path(record["uuid"], job_id)
        if log_path is not None and log_path.exists():
            for line in log_path.read_text(encoding="utf-8").splitlines():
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
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._events.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._events.discard(queue)

    def _alloc_port(self) -> int:
        port = _NBD_PORT_BASE
        while port in self._used_ports:
            port += 1
        self._used_ports.add(port)
        return port
