import asyncio

from nc_backup.config import AppConfig
from nc_backup.jobs.manager import JobConflict, JobManager
from nc_backup.jobs.scheduler import BackupScheduler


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
    import nc_backup.hypervisor.discovery as discovery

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
    # Assert the alert mechanics on a single failure, not the default policy
    # (which suppresses the first one).
    cfg.config.notifications.warning_threshold = 1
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


# ---- one-off (future) backups ----------------------------------------------

_U1 = "a1a1a1a1-1111-1111-1111-111111111111"


def _cfg_with_state(tmp_path):
    cfg = _cfg(tmp_path)
    return cfg


class _FakeJob:
    id = "job000111222x"


def test_oneoff_reload_registers_pending(tmp_path):
    cfg = _cfg_with_state(tmp_path)
    jm = JobManager(lambda: cfg)
    jm.add_oneoff(
        {
            "id": "off1",
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm",
            "level": None,
            "run_at": "2999-01-01T00:00:00+00:00",
            "status": "pending",
            "requested_by": "alice",
            "created_at": "2026-07-30T00:00:00+00:00",
            "job_id": None,
        }
    )
    sched = BackupScheduler(jm, lambda: cfg)
    sched.reload()
    ids = {j.id for j in sched._scheduler.get_jobs()}
    assert _U1 in ids and "oneoff:off1" in ids  # cron VM + the pending one-off


def test_fire_oneoff_submits_and_marks_fired(tmp_path, monkeypatch):
    cfg = _cfg_with_state(tmp_path)
    jm = JobManager(lambda: cfg)
    seen = {}

    async def fake_submit(cluster, vm, level, *, requested_by=None):
        seen["uuid"] = vm.uuid
        seen["requested_by"] = requested_by
        return _FakeJob()

    monkeypatch.setattr(jm, "submit_backup", fake_submit)
    jm.add_oneoff(
        {
            "id": "off1",
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm",
            "level": "full",
            "run_at": "2026-07-30T00:00:00+00:00",
            "status": "pending",
            "requested_by": "alice",
            "created_at": "2026-07-30T00:00:00+00:00",
            "job_id": None,
        }
    )
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire_oneoff("off1"))
    assert seen == {"uuid": _U1, "requested_by": "alice"}
    row = jm.get_oneoff("off1")
    assert row["status"] == "fired" and row["job_id"] == "job000111222x"


def test_fire_oneoff_claim_prevents_double_fire(tmp_path, monkeypatch):
    cfg = _cfg_with_state(tmp_path)
    jm = JobManager(lambda: cfg)
    calls = []

    async def fake_submit(cluster, vm, level, *, requested_by=None):
        calls.append(vm.uuid)
        return _FakeJob()

    monkeypatch.setattr(jm, "submit_backup", fake_submit)
    jm.add_oneoff(
        {
            "id": "off1",
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm",
            "level": None,
            "run_at": "2026-07-30T00:00:00+00:00",
            "status": "pending",
            "requested_by": None,
            "created_at": "2026-07-30T00:00:00+00:00",
            "job_id": None,
        }
    )
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire_oneoff("off1"))
    asyncio.run(sched._fire_oneoff("off1"))  # already fired → claim fails, no-op
    assert calls == [_U1]  # submitted exactly once


def test_fire_oneoff_unknown_vm_marks_missed(tmp_path):
    cfg = _cfg_with_state(tmp_path)
    jm = JobManager(lambda: cfg)
    jm.add_oneoff(
        {
            "id": "off1",
            "uuid": "does-not-exist",
            "cluster": "c1",
            "name": "x",
            "level": None,
            "run_at": "2026-07-30T00:00:00+00:00",
            "status": "pending",
            "requested_by": None,
            "created_at": "2026-07-30T00:00:00+00:00",
            "job_id": None,
        }
    )
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire_oneoff("off1"))
    assert jm.get_oneoff("off1")["status"] == "missed"


def test_unschedule_oneoff_removes_trigger(tmp_path):
    cfg = _cfg_with_state(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.schedule_oneoff("off1", "2999-01-01T00:00:00+00:00")
    assert "oneoff:off1" in {j.id for j in sched._scheduler.get_jobs()}
    sched.unschedule_oneoff("off1")
    assert "oneoff:off1" not in {j.id for j in sched._scheduler.get_jobs()}
    sched.unschedule_oneoff("off1")  # idempotent — no error when already gone


def test_submits_are_bounded(tmp_path, monkeypatch):
    """Many one-offs due at once: only so many submits run side by side, and
    one still waiting can be cancelled."""
    from nc_backup.jobs import scheduler as scheduler_mod

    monkeypatch.setattr(scheduler_mod, "_MAX_SUBMITS", 2)
    cfg = _cfg_with_state(tmp_path)
    jm = JobManager(lambda: cfg)
    running, peak, fired = 0, 0, []

    async def fake_submit(cluster, vm, level, *, requested_by=None):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        fired.append(vm.uuid)
        return _FakeJob()

    monkeypatch.setattr(jm, "submit_backup", fake_submit)
    ids = [f"off{i}" for i in range(6)]
    jm.add_oneoff(
        *(
            {
                "id": oneoff_id,
                "uuid": _U1,
                "cluster": "c1",
                "run_at": "2026-07-30T00:00:00+00:00",
                "status": "pending",
                "created_at": "2026-07-30T00:00:00+00:00",
            }
            for oneoff_id in ids
        )
    )
    sched = BackupScheduler(jm, lambda: cfg)

    async def fire_all():
        tasks = [asyncio.ensure_future(sched._fire_oneoff(i)) for i in ids]
        await asyncio.sleep(0)  # the first two hold the gate, the rest wait
        assert jm.cancel_oneoff("off5")  # still pending while it waits
        await asyncio.gather(*tasks)

    asyncio.run(fire_all())
    assert peak == 2
    assert len(fired) == 5
    assert jm.get_oneoff("off5")["status"] == "cancelled"
