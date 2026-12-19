import asyncio

from nc_backup.config import AppConfig
from nc_backup.jobs.errors import JobConflict
from nc_backup.jobs.manager import JobManager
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
    cfg = _cfg(tmp_path, schedule="* * 2,15 * *")
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.reload()
    assert set(sched.next_runs()) == {"a1a1a1a1-1111-1111-1111-111111111111"}


def test_fire_submits_backup(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    seen = {}

    async def fake_submit(cluster, vm, level, *, requested_by=None, **_):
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

    async def busy(cluster, vm, level, *, requested_by=None, **_):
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


def test_fire_unknown_vm_is_noop(tmp_path, monkeypatch):
    """A cron fire for a VM or cluster no longer in the config starts nothing."""
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    submitted = []

    async def submit(*args, **kwargs):
        submitted.append(args)

    monkeypatch.setattr(jm, "submit_backup", submit)
    sched = BackupScheduler(jm, lambda: cfg)
    asyncio.run(sched._fire("c1", "does-not-exist"))
    asyncio.run(sched._fire("no-cluster", "a1a1a1a1-1111-1111-1111-111111111111"))
    assert submitted == [] and jm._jobs == {}


# ---- one-off (future) backups ----------------------------------------------

_U1 = "a1a1a1a1-1111-1111-1111-111111111111"


class _FakeJob:
    id = "job000111222x"


def test_oneoff_reload_registers_pending(tmp_path):
    cfg = _cfg(tmp_path)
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
    assert set(sched.next_runs()) == {_U1}  # VM uuids only


def test_fire_oneoff_submits_and_marks_fired(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    seen = {}

    async def fake_submit(cluster, vm, level, *, requested_by=None, **_):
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
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    calls = []

    async def fake_submit(cluster, vm, level, *, requested_by=None, **_):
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
    cfg = _cfg(tmp_path)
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


def test_fire_oneoff_submit_error_marks_missed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)

    async def broken_submit(*_, **__):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(jm, "submit_backup", broken_submit)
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
    assert jm.get_oneoff("off1")["status"] == "missed"  # not left `firing`


def test_unschedule_oneoff_removes_trigger(tmp_path):
    cfg = _cfg(tmp_path)
    sched = BackupScheduler(JobManager(lambda: cfg), lambda: cfg)
    sched.schedule_oneoff("off1", "2999-01-01T00:00:00+00:00")
    assert "oneoff:off1" in {j.id for j in sched._scheduler.get_jobs()}
    sched.unschedule_oneoff("off1")
    assert "oneoff:off1" not in {j.id for j in sched._scheduler.get_jobs()}
    sched.unschedule_oneoff("off1")  # idempotent — no error when already gone


def test_restart_coalesces_only_missed_runs_within_grace(tmp_path, monkeypatch):
    import datetime

    cfg = _cfg(tmp_path, "* * * * *")
    jm = JobManager(lambda: cfg)
    vm = cfg.clusters[0].vms[0]
    past = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=3)
    jm.store.replace_recurring([(vm.uuid, vm.schedule, past.isoformat())])
    seen = []

    async def submit(cluster, vm, level, **kw):
        await jm.record_skipped_backup(cluster, vm, "busy", recurring=kw["recurring"])
        seen.append(True)

    monkeypatch.setattr(jm, "submit_backup", submit)

    async def scenario():
        sched = BackupScheduler(jm, lambda: cfg)
        sched.start()
        try:
            async with asyncio.timeout(3):
                while not seen:
                    await asyncio.sleep(0.01)
            assert seen == [True]
            assert datetime.datetime.fromisoformat(
                jm.store.recurring()[_U1][1]
            ) > datetime.datetime.now(datetime.UTC)
        finally:
            sched.shutdown()

    asyncio.run(scenario())
    cfg.config.backup.misfire_grace_time = 0
    jm.store.replace_recurring([(vm.uuid, vm.schedule, past.isoformat())])
    sched = BackupScheduler(jm, lambda: cfg)
    sched.reload()
    assert datetime.datetime.fromisoformat(
        jm.store.recurring()[_U1][1]
    ) >= datetime.datetime.now(datetime.UTC)


def test_reload_includes_oneoffs_beyond_api_limit(tmp_path):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    jm.add_oneoff(
        *[
            dict(
                id=str(i),
                uuid=_U1,
                cluster="c1",
                status="pending",
                created_at="2026-01-01",
                run_at="2999-01-01T00:00:00+00:00",
            )
            for i in range(1001)
        ]
    )
    sched = BackupScheduler(jm, lambda: cfg)
    sched.reload()
    assert len(sched._scheduler.get_jobs()) == 1002


def test_scheduled_backup_reports_catalog_conflict(tmp_path):
    cfg = _cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    with jm.catalog_write(_U1):
        asyncio.run(BackupScheduler(jm, lambda: cfg)._fire("c1", _U1))
    (job,) = jm._jobs.values()
    assert job.status == "skipped" and "catalog maintenance" in job.error


def test_schedule_weekdays_match_cron():
    """Schedules fire on the days croniter, and so rotation, gives."""
    import datetime

    import pytest
    from croniter import croniter

    from nc_backup.config import (
        _validate_cron,
        _validate_schedule,
        schedule_crontab,
        schedule_trigger,
    )

    start = datetime.datetime(2026, 12, 20, tzinfo=datetime.UTC)
    for expr in (
        "0 1 * * 0",
        "0 1 * * 7",
        "0 1 * * 1-5",
        "0 1 * * mon-fri",
        "0 1 * * */2",
        "0 1 * * 5-7",
        "0 1 * * 0,3",
        "0 1 * * 2/2",
        "0 1 * * sat",
        # Ranges ending on Sunday.
        "0 1 * * fri-sun",
        "0 1 * * mon-sun",
        "0 1 * * sat-sun",
        # Steps.
        "0 1 * * 1-7/2",
        "0 1 * * 1/2",
        "0 1 * * 5/2",
        "0 1 * * mon/2",
        "0 1 * * 7/2",
    ):
        assert _validate_schedule(_validate_cron(expr)) == expr
        trigger = schedule_trigger(expr)
        want = croniter(expr, start)
        rotation = croniter(schedule_crontab(expr), start)
        fire = start
        for _ in range(8):
            fire = trigger.get_next_fire_time(
                None, fire + datetime.timedelta(seconds=1)
            )
            assert fire == want.get_next(datetime.datetime), expr
            assert fire == rotation.get_next(datetime.datetime), expr
    for bad in ("0 1 * * 8", "0 1 * * 5-2", "0 1 * * 1-", "0 1 * * 8/2", "0 1 * * 1/0"):
        with pytest.raises(ValueError):
            _validate_schedule(_validate_cron(bad))
    # Rotation keeps the rest of croniter's syntax.
    for rotation in ("0 1 * * mon#4", "0 1 * * 1#1", "0 1 * * fri-mon", "0 1 * * 5-2"):
        assert _validate_cron(rotation) == rotation


def test_saved_run_kept_only_while_weekdays_mean_the_same(tmp_path):
    import datetime

    cfg = _cfg(tmp_path, "0 1 * * 1")
    jm = JobManager(lambda: cfg)
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    # A run saved under another reading of "1" is not carried over.
    jm.store.replace_recurring([(_U1, "0 1 * * 1", later.isoformat())])
    BackupScheduler(jm, lambda: cfg).reload()
    expr, due = jm.store.recurring()[_U1]
    assert expr == "0 1 * * mon"
    assert datetime.datetime.fromisoformat(due) < later
    assert datetime.datetime.fromisoformat(due).weekday() == 0  # Monday
