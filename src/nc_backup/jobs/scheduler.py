"""Backup scheduler (APScheduler `AsyncIOScheduler`).

Two trigger kinds, both calling `JobManager.submit_backup` on the event loop:

- **recurring** — one `CronTrigger` per VM with a `schedule`. Misfire grace +
  coalescing make a window missed while the service was down fire once on
  restart rather than storming. Rebuilt from config whenever it changes.
- **one-off** — a `DateTrigger` per pending `oneoff_backups` row. The store is
  the source of truth, so these are re-registered on start and after every
  reload and survive a restart; a claim guard prevents a double-fire.

A submit only queues the job, which finds its VM itself (`JobManager`).

`rotation` stays on croniter (folder math); this owns only *when to fire*.
"""

from __future__ import annotations

import contextlib
import datetime
import logging
from collections.abc import Callable

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from ..config import AppConfig, Cluster, Vm, schedule_crontab, schedule_trigger
from ..hypervisor.discovery import DomainNotFound
from .errors import JobConflict
from .job import Job
from .manager import JobManager

logger = logging.getLogger(__name__)

_ONEOFF_PREFIX = "oneoff:"  # APScheduler job-id namespace for one-off triggers


class BackupScheduler:
    def __init__(
        self,
        job_manager: JobManager,
        config_getter: Callable[[], AppConfig],
        *,
        stopped: Callable[[Cluster, str], bool] | None = None,
    ) -> None:
        self._jobs = job_manager
        self._config = config_getter  # the config as it is backed up
        self._stopped = stopped  # whether CloudStack reports a VM stopped
        self._scheduler = AsyncIOScheduler(timezone="UTC")

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def start(self) -> None:
        self.reload()
        self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def reload(self) -> None:
        """(Re)build all triggers: one cron per scheduled VM + pending one-offs.

        The `oneoff_backups` store is the source of truth for one-offs, so
        rebuilding from it here is what makes them survive a config reload (and,
        via `start`, a restart)."""
        self._scheduler.remove_all_jobs()
        cfg = self._config()
        grace = cfg.config.backup.misfire_grace_time
        store = self._jobs.store
        previous = store.recurring() if store else {}
        runs = []
        now = datetime.datetime.now(datetime.UTC)
        cutoff = now - datetime.timedelta(seconds=grace)
        for cluster in cfg.clusters:
            for vm in cluster.vms:
                if not vm.schedule:
                    continue
                trigger = schedule_trigger(vm.schedule)
                # Keyed by the expression as run, so a saved run time only
                # carries over while it means the same days.
                expr = schedule_crontab(vm.schedule)
                saved = previous.get(vm.uuid)
                start = now
                if saved and saved[0] == expr:
                    start = max(cutoff, self._parse_run_at(saved[1]))
                due = trigger.get_next_fire_time(None, start)
                if due is None:
                    continue
                runs.append((vm.uuid, expr, due.isoformat()))
                self._scheduler.add_job(
                    self._fire,
                    trigger,
                    next_run_time=due,
                    args=[cluster.name, vm.uuid],
                    id=vm.uuid,
                    replace_existing=True,
                    coalesce=True,
                    misfire_grace_time=max(1, grace),
                )
        if store:
            store.replace_recurring(runs)
        for row in self._jobs.list_oneoff(status="pending", limit=None):
            self._register_oneoff(row["id"], row["run_at"])

    # -- one-off (future) backups ------------------------------------------

    @staticmethod
    def _parse_run_at(run_at: str) -> datetime.datetime:
        """ISO run_at → tz-aware UTC datetime (a naive value is assumed UTC)."""
        dt = datetime.datetime.fromisoformat(run_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return dt.astimezone(datetime.UTC)

    def _register_oneoff(self, oneoff_id: str, run_at: str) -> None:
        """Add (or replace) the date trigger for one pending one-off.

        `misfire_grace_time=None` so a one-off whose time passed while the
        service was down still fires once on recovery rather than being dropped —
        a deliberate single request shouldn't vanish."""
        self._scheduler.add_job(
            self._fire_oneoff,
            DateTrigger(run_date=self._parse_run_at(run_at), timezone="UTC"),
            args=[oneoff_id],
            id=f"{_ONEOFF_PREFIX}{oneoff_id}",
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=None,
        )

    def schedule_oneoff(self, oneoff_id: str, run_at: str) -> None:
        """Register a live one-off trigger (the row is already persisted)."""
        self._register_oneoff(oneoff_id, run_at)

    def unschedule_oneoff(self, oneoff_id: str) -> None:
        """Remove a one-off's trigger; a no-op if it already fired/never ran."""
        with contextlib.suppress(JobLookupError):
            self._scheduler.remove_job(f"{_ONEOFF_PREFIX}{oneoff_id}")

    async def _fire_oneoff(self, oneoff_id: str) -> None:
        # Claim atomically: a re-registered/duplicate trigger can't double-fire.
        if not self._jobs.claim_oneoff(oneoff_id):
            return
        row = self._jobs.get_oneoff(oneoff_id)
        if row is None:  # pragma: no cover - claimed then vanished
            return
        requested_by = row.get("requested_by") or "scheduler"
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == row["cluster"]), None)
        vm = (
            next((v for v in cluster.vms if v.uuid == row["uuid"]), None)
            if cluster
            else None
        )
        if cluster is None or vm is None:
            logger.warning(
                "one-off backup %s: VM %s no longer configured; marking missed",
                oneoff_id,
                row["uuid"],
            )
            self._jobs.set_oneoff_status(oneoff_id, "missed")
            return
        try:
            outcome, job = await self._submit(
                cluster,
                vm,
                row.get("level"),
                requested_by,
                f"one-off backup {oneoff_id}",
                job_id=row["job_id"],
            )
        except Exception:
            # Not left `firing`: nothing would resolve it before a restart.
            logger.exception("one-off backup %s could not be submitted", oneoff_id)
            self._jobs.set_oneoff_status(oneoff_id, "missed")
            return
        self._jobs.set_oneoff_status(oneoff_id, outcome, job_id=job.id if job else None)

    async def _fire(self, cluster_name: str, uuid: str) -> None:
        # Re-resolve from current config; the VM may have moved/changed since scheduling.
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        vm = next((v for v in cluster.vms if v.uuid == uuid), None) if cluster else None
        if cluster is None or vm is None:
            return
        # Commit the next trigger alongside the queued job, even on a crash.
        scheduled = self._scheduler.get_job(uuid)
        recurring = None
        if scheduled and vm.schedule and scheduled.next_run_time:
            recurring = (
                schedule_crontab(vm.schedule),
                scheduled.next_run_time.isoformat(),
            )
        await self._submit(
            cluster,
            vm,
            None,
            "scheduler",
            f"scheduled backup for {uuid}",
            recurring=recurring,
        )

    async def _submit(
        self,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        requested_by: str,
        what: str,
        job_id: str | None = None,
        recurring: tuple[str, str] | None = None,
    ) -> tuple[str, Job | None]:
        """Queue a scheduled backup. A VM that is busy gets a skipped job. A
        backup that then can't start fails its job, so it shows in history and
        alerts, or skips it when the VM is stopped and the cluster leaves
        stopped VMs out. Returns ("fired", job) or ("skipped", None)."""

        def skip_reason(exc: Exception) -> str | None:
            stopped = (
                isinstance(exc, DomainNotFound)
                and cluster.protection.skip_stopped
                and self._stopped is not None
                and self._stopped(cluster, vm.uuid)
            )
            return "skipped: the VM is stopped" if stopped else None

        try:
            job = await self._jobs.submit_backup(
                cluster,
                vm,
                level,
                requested_by=requested_by,
                skip_reason=skip_reason,
                job_id=job_id,
                recurring=recurring,
            )
            return "fired", job
        except JobConflict as exc:
            await self._record_skipped(
                cluster,
                vm,
                f"skipped: {exc}",
                requested_by,
                what,
                recurring,
            )
            return "skipped", None

    async def _record_skipped(
        self,
        cluster: Cluster,
        vm: Vm,
        reason: str,
        requested_by: str,
        what: str,
        recurring: tuple[str, str] | None,
    ) -> None:
        logger.info("%s %s", what, reason)
        try:
            await self._jobs.record_skipped_backup(
                cluster, vm, reason, requested_by=requested_by, recurring=recurring
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("could not record skipped %s", what)

    def next_runs(self) -> dict[str, str | None]:
        runs: dict[str, str | None] = {}
        for job in self._scheduler.get_jobs():
            if job.id.startswith(_ONEOFF_PREFIX):  # keyed by VM uuid only
                continue
            nr = getattr(job, "next_run_time", None)  # absent while pending (pre-start)
            runs[job.id] = nr.isoformat() if isinstance(nr, datetime.datetime) else None
        return runs
