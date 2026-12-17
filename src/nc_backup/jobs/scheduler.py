"""Backup scheduler (APScheduler `AsyncIOScheduler`).

Two trigger kinds, both calling `JobManager.submit_backup` on the event loop:

- **recurring** — one `CronTrigger` per VM with a `schedule`. Misfire grace +
  coalescing make a window missed while the service was down fire once on
  restart rather than storming. Rebuilt from config whenever it changes.
- **one-off** — a `DateTrigger` per pending `oneoff_backups` row. The store is
  the source of truth, so these are re-registered on start and after every
  reload and survive a restart; a claim guard prevents a double-fire.

A submit locates its VM on the cluster's hosts, so at most `_MAX_SUBMITS` run
at once: the rest of a shared cron minute or a batch of one-offs wait their turn.

`rotation` stays on croniter (folder math); this owns only *when to fire*.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
from collections.abc import Callable

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from ..config import AppConfig, Cluster, Vm
from ..hypervisor.discovery import DomainNotFound
from .manager import Job, JobConflict, JobManager

logger = logging.getLogger(__name__)

_ONEOFF_PREFIX = "oneoff:"  # APScheduler job-id namespace for one-off triggers
_MAX_SUBMITS = 8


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
        self._gate = asyncio.Semaphore(_MAX_SUBMITS)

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
        for cluster in cfg.clusters:
            for vm in cluster.vms:
                if not vm.schedule:
                    continue
                self._scheduler.add_job(
                    self._fire,
                    CronTrigger.from_crontab(vm.schedule, timezone="UTC"),
                    args=[cluster.name, vm.uuid],
                    id=vm.uuid,
                    replace_existing=True,
                    coalesce=True,
                    misfire_grace_time=grace,
                )
        for row in self._jobs.list_oneoff(status="pending", limit=1000):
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
        # Waits its turn while still pending, so it can be cancelled and
        # survives a restart.
        async with self._gate:
            await self._run_oneoff(oneoff_id)

    async def _run_oneoff(self, oneoff_id: str) -> None:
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
        outcome, job = await self._submit(
            cluster, vm, row.get("level"), requested_by, f"one-off backup {oneoff_id}"
        )
        self._jobs.set_oneoff_status(oneoff_id, outcome, job_id=job.id if job else None)

    async def _fire(self, cluster_name: str, uuid: str) -> None:
        # Re-resolve from current config; the VM may have moved/changed since scheduling.
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        vm = next((v for v in cluster.vms if v.uuid == uuid), None) if cluster else None
        if cluster is None or vm is None:
            return
        async with self._gate:
            await self._submit(
                cluster, vm, None, "scheduler", f"scheduled backup for {uuid}"
            )

    async def _submit(
        self,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        requested_by: str,
        what: str,
    ) -> tuple[str, Job | None]:
        """Submit a scheduled backup; record a skipped/failed job on refusal.

        A scheduled run that can't even start (e.g. the VM isn't defined on any
        configured hypervisor) must not fail invisibly: it becomes a failed job
        so it shows in history and triggers the alert. Returns ("fired", job),
        ("skipped", None) or ("missed", None).
        """
        try:
            job = await self._jobs.submit_backup(
                cluster, vm, level, requested_by=requested_by
            )
            return "fired", job
        except JobConflict:
            await self._record_skipped(
                cluster,
                vm,
                "skipped: a backup is already running for this VM",
                requested_by,
                what,
            )
            return "skipped", None
        except Exception as exc:
            if (
                isinstance(exc, DomainNotFound)
                and cluster.protection.skip_stopped
                and self._stopped is not None
                and self._stopped(cluster, vm.uuid)
            ):
                await self._record_skipped(
                    cluster, vm, "skipped: the VM is stopped", requested_by, what
                )
                return "skipped", None
            logger.exception("%s failed to start", what)
            try:
                await self._jobs.record_failed_submission(
                    cluster, vm, exc, requested_by=requested_by
                )
            except Exception:  # pragma: no cover - defensive
                logger.exception("could not record failed %s", what)
            return "missed", None

    async def _record_skipped(
        self, cluster: Cluster, vm: Vm, reason: str, requested_by: str, what: str
    ) -> None:
        logger.info("%s %s", what, reason)
        try:
            await self._jobs.record_skipped_backup(
                cluster, vm, reason, requested_by=requested_by
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("could not record skipped %s", what)

    def next_runs(self) -> dict[str, str | None]:
        runs: dict[str, str | None] = {}
        for job in self._scheduler.get_jobs():
            nr = getattr(job, "next_run_time", None)  # absent while pending (pre-start)
            runs[job.id] = nr.isoformat() if isinstance(nr, datetime.datetime) else None
        return runs
