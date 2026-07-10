import asyncio

from nc_backup.config import AppConfig
from nc_backup.jobs import JobConflict, JobManager
from nc_backup.scheduler import _HEARTBEAT_JOB_ID, BackupScheduler


def _cfg(tmp_path, schedule="0 0 * * *"):
    return AppConfig(
        backup={"dir": str(tmp_path / "b")},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "u-1", "type": "copy", "schedule": schedule},
                    {"uuid": "u-2", "type": "copy"},  # no schedule → not scheduled
                ],
            }
        ],
    )


def test_reload_schedules_only_vms_with_schedule(tmp_path):
    cfg = _cfg(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.reload()
    assert set(sched.next_runs()) == {"u-1"}


def test_fire_submits_backup(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    seen = {}

    async def fake_submit(cluster, vm, level):
        seen["uuid"] = vm.uuid

    monkeypatch.setattr(jm, "submit_backup", fake_submit)
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire("c1", "u-1"))
    assert seen["uuid"] == "u-1"


def test_fire_skips_busy_vm(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)

    async def busy(cluster, vm, level):
        raise JobConflict(vm.uuid, "running-job")

    monkeypatch.setattr(jm, "submit_backup", busy)
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire("c1", "u-1"))  # JobConflict swallowed, no raise


def test_fire_unknown_vm_is_noop(tmp_path):
    cfg = _cfg(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    asyncio.run(sched._fire("c1", "does-not-exist"))
    asyncio.run(sched._fire("no-cluster", "u-1"))


def _heartbeat_registered(sched):
    return any(j.id == _HEARTBEAT_JOB_ID for j in sched._scheduler.get_jobs())


def test_heartbeat_job_registered_only_when_notifications_enabled(tmp_path):
    cfg = _cfg(tmp_path)  # notifications disabled by default
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.reload()
    assert not _heartbeat_registered(sched)
    assert _HEARTBEAT_JOB_ID not in sched.next_runs()  # excluded from VM next_runs

    from nc_backup.config import JiraServiceManagementConfig

    cfg.notifications.enabled = True
    cfg.notifications.provider = JiraServiceManagementConfig(api_key="k")
    sched.reload()
    assert _heartbeat_registered(sched)
    assert _HEARTBEAT_JOB_ID not in sched.next_runs()
