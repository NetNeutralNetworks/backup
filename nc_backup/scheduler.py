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
from apscheduler.triggers.interval import IntervalTrigger

from .config import AppConfig
from .jobs import JobConflict, JobManager

logger = logging.getLogger(__name__)

# How often to ping the notifications provider's heartbeat (dead-man's switch).
_HEARTBEAT_INTERVAL_SECONDS = 300
_HEARTBEAT_JOB_ID = "__heartbeat__"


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
        grace = cfg.scheduler.misfire_grace_time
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
        # A dead-man's-switch heartbeat, only while notifications are enabled.
        if self._jobs.notifier.enabled:
            self._scheduler.add_job(
                self._heartbeat,
                IntervalTrigger(seconds=_HEARTBEAT_INTERVAL_SECONDS),
                id=_HEARTBEAT_JOB_ID,
                replace_existing=True,
                coalesce=True,
            )

    async def _heartbeat(self) -> None:
        now = datetime.datetime.now(datetime.UTC).isoformat()
        try:
            await self._jobs.notifier.heartbeat(now=now)
        except Exception:  # pragma: no cover - defensive; notifier already guards
            logger.exception("heartbeat ping failed")

    async def _fire(self, cluster_name: str, uuid: str) -> None:
        # Re-resolve from current config; the VM may have moved/changed since scheduling.
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        vm = next((v for v in cluster.vms if v.uuid == uuid), None) if cluster else None
        if cluster is None or vm is None:
            return
        try:
            await self._jobs.submit_backup(cluster, vm, None)
        except JobConflict:
            logger.info("scheduled backup for %s skipped: already running", uuid)
        except Exception:
            logger.exception("scheduled backup for %s failed to start", uuid)

    def next_runs(self) -> dict[str, str | None]:
        runs: dict[str, str | None] = {}
        for job in self._scheduler.get_jobs():
            if job.id == _HEARTBEAT_JOB_ID:
                continue  # internal; not a VM schedule
            nr = getattr(job, "next_run_time", None)  # absent while pending (pre-start)
            runs[job.id] = nr.isoformat() if isinstance(nr, datetime.datetime) else None
        return runs
