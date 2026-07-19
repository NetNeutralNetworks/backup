"""Cron-driven backup scheduler (APScheduler `AsyncIOScheduler`).

One `CronTrigger` per VM that has a `schedule`, calling `JobManager.submit_backup`
on the service's event loop. Misfire grace + coalescing mean a window missed
while the service was down fires once on restart rather than storming. Rebuilt
from config whenever it changes. `rotation` stays on croniter (folder math);
this owns only *when to fire*.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import AppConfig
from .jobs import JobConflict, JobManager

logger = logging.getLogger(__name__)


class BackupScheduler:
    def __init__(
        self, job_manager: JobManager, config_getter: Callable[[], AppConfig]
    ) -> None:
        self._jobs = job_manager
        self._config = config_getter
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
        """(Re)build one cron trigger per scheduled VM from the current config."""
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

    async def _fire(self, cluster_name: str, uuid: str) -> None:
        # Re-resolve from current config; the VM may have moved/changed since scheduling.
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        vm = next((v for v in cluster.vms if v.uuid == uuid), None) if cluster else None
        if cluster is None or vm is None:
            return
        try:
            await self._jobs.submit_backup(cluster, vm, None, requested_by="scheduler")
        except JobConflict:
            logger.info("scheduled backup for %s skipped: already running", uuid)
            try:
                await self._jobs.record_skipped_backup(
                    cluster,
                    vm,
                    "skipped: a backup is already running for this VM",
                    requested_by="scheduler",
                )
            except Exception:  # pragma: no cover - defensive
                logger.exception("could not record skipped backup for %s", uuid)
        except Exception as exc:
            # A scheduled run that can't even start (e.g. the VM isn't defined
            # on any configured hypervisor) must not fail invisibly: record it
            # as a failed job so it shows in history and triggers the alert.
            logger.exception("scheduled backup for %s failed to start", uuid)
            try:
                await self._jobs.record_failed_submission(
                    cluster, vm, exc, requested_by="scheduler"
                )
            except Exception:  # pragma: no cover - defensive
                logger.exception("could not record failed submission for %s", uuid)

    def next_runs(self) -> dict[str, str | None]:
        runs: dict[str, str | None] = {}
        for job in self._scheduler.get_jobs():
            nr = getattr(job, "next_run_time", None)  # absent while pending (pre-start)
            runs[job.id] = nr.isoformat() if isinstance(nr, datetime.datetime) else None
        return runs
