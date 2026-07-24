import asyncio

from nc_backup.config import AppConfig
from nc_backup.jobs import JobConflict, JobManager
from nc_backup.scheduler import BackupScheduler


def _cfg(tmp_path, schedule="0 0 * * *"):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "schedule": schedule,
                    },
                    {
                        "uuid": "a2a2a2a2-2222-2222-2222-222222222222",
                        "type": "copy",
                    },  # no schedule → not scheduled
                ],
            }
        ],
    )


def test_reload_schedules_only_vms_with_schedule(tmp_path):
    cfg = _cfg(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.reload()
    assert set(sched.next_runs()) == {"a1a1a1a1-1111-1111-1111-111111111111"}


def test_fire_submits_backup(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    seen = {}

    async def fake_submit(cluster, vm, level, *, requested_by=None):
        seen["uuid"] = vm.uuid
        seen["requested_by"] = requested_by

    monkeypatch.setattr(jm, "submit_backup", fake_submit)
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire("c1", "a1a1a1a1-1111-1111-1111-111111111111"))
    assert seen["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
    assert seen["requested_by"] == "scheduler"  # scheduled runs are attributed


def test_fire_skips_busy_vm_records_skipped(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)

    async def busy(cluster, vm, level, *, requested_by=None):
        raise JobConflict(vm.uuid, "running-job")

    monkeypatch.setattr(jm, "submit_backup", busy)
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(
        sched._fire("c1", "a1a1a1a1-1111-1111-1111-111111111111")
    )  # JobConflict swallowed, no raise
    # ...but recorded as a `skipped` job so it's visible in history.
    recorded = [
        j for j in jm._jobs.values() if j.uuid == "a1a1a1a1-1111-1111-1111-111111111111"
    ]
    assert len(recorded) == 1 and recorded[0].status == "skipped"


def test_fire_unknown_vm_is_noop(tmp_path):
    cfg = _cfg(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    asyncio.run(sched._fire("c1", "does-not-exist"))
    asyncio.run(sched._fire("no-cluster", "a1a1a1a1-1111-1111-1111-111111111111"))


def test_fire_discovery_failure_records_failed_job_and_alerts(tmp_path, monkeypatch):
    """A scheduled run that can't start leaves a failed job + a failure alert
    (a manual submission surfaces the same error as an HTTP response instead)."""
    import nc_backup.discovery as discovery

    class FakeNotifier:
        def __init__(self):
            self.alerts = []

        @property
        def enabled(self):
            return True

        async def alert(self, message, description=None, priority="P3", alias=None):
            self.alerts.append((message, description))
            return True

    def not_found(hypervisors, uuid, *a, **k):
        raise discovery.DomainNotFound(uuid)

    monkeypatch.setattr(discovery, "locate", not_found)
    cfg = _cfg(tmp_path)
    notifier = FakeNotifier()
    jm = JobManager(lambda: cfg, notifier=notifier)
    sched = BackupScheduler(jm, lambda: cfg)

    asyncio.run(sched._fire("c1", "a1a1a1a1-1111-1111-1111-111111111111"))

    (record,) = jm.history()
    assert record["status"] == "failed"
    assert record["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
    assert "not defined on any hypervisor" in record["error"]
    assert (
        notifier.alerts
        and "a1a1a1a1-1111-1111-1111-111111111111" in notifier.alerts[0][0]
    )
    assert not jm.is_active(
        "a1a1a1a1-1111-1111-1111-111111111111"
    )  # the VM is not left locked


def test_no_internal_jobs_scheduled(tmp_path):
    """Only VM cron triggers are registered — no heartbeat/internal jobs."""
    from nc_backup.config import JiraServiceManagementConfig

    cfg = _cfg(tmp_path)
    cfg.config.notifications.enabled = True
    cfg.config.notifications.provider = JiraServiceManagementConfig(api_key="k")
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.reload()
    assert {j.id for j in sched._scheduler.get_jobs()} == {
        "a1a1a1a1-1111-1111-1111-111111111111"
    }
