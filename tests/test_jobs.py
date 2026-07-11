import asyncio
import datetime
import os

import pytest

from nc_backup import discovery
from nc_backup.config import AppConfig, Vm
from nc_backup.jobs import JobManager

_UTC = datetime.UTC


def _mgr(tmp_path):
    cfg = AppConfig(backup={"dir": str(tmp_path / "b")})
    return JobManager(lambda: cfg)


def test_resolve_chain_new_period_starts_full(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="u1", type="auto", rotation="0 0 1 * *")
    now = datetime.datetime(2024, 7, 15, 12, 0, tzinfo=_UTC)
    output, level = jm._resolve_chain(vm, None, now, last_broken=False)
    assert level == "full"
    assert output == tmp_path / "b" / "u1" / "20240701_000000" / "20240715_120000"


def test_resolve_chain_continues_healthy_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="u1", type="auto", rotation="0 0 1 * *")
    chain = tmp_path / "b" / "u1" / "20240701_000000" / "20240701_000000"
    chain.mkdir(parents=True)  # an existing chain in the period
    output, level = jm._resolve_chain(
        vm, None, datetime.datetime(2024, 7, 16, 0, 0, tzinfo=_UTC), last_broken=False
    )
    assert level == "inc"
    assert output == chain


def test_resolve_chain_new_full_when_last_broken(tmp_path, monkeypatch):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="u1", type="auto", rotation="0 0 1 * *")
    (tmp_path / "b" / "u1" / "20240701_000000" / "20240701_000000").mkdir(parents=True)
    now = datetime.datetime(2024, 7, 16, 8, 0, tzinfo=_UTC)
    output, level = jm._resolve_chain(vm, None, now, last_broken=True)
    assert level == "full"
    assert output == tmp_path / "b" / "u1" / "20240701_000000" / "20240716_080000"


def test_resolve_chain_manual_full_starts_new_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="u1", type="auto", rotation="0 0 1 * *")
    (tmp_path / "b" / "u1" / "20240701_000000" / "20240701_000000").mkdir(parents=True)
    output, level = jm._resolve_chain(
        vm, "full", datetime.datetime(2024, 7, 16, 9, 0, tzinfo=_UTC), last_broken=False
    )
    assert level == "full"
    assert output.name == "20240716_090000"


def test_resolve_chain_copy_always_new_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="u1", type="copy", rotation="0 0 1 * *")
    (tmp_path / "b" / "u1" / "20240701_000000" / "20240701_000000").mkdir(parents=True)
    output, level = jm._resolve_chain(
        vm, None, datetime.datetime(2024, 7, 16, 10, 0, tzinfo=_UTC), last_broken=False
    )
    assert level == "copy"
    assert output.name == "20240716_100000"


def test_global_events_lifecycle(tmp_path, monkeypatch):
    def fake_locate(hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None, timeout=None):
        return discovery.DomainLocation(hypervisors[0], name=uuid, state="shut off")

    monkeypatch.setattr(discovery, "locate", fake_locate)
    stub = tmp_path / "vnb"
    stub.write_text("#!/bin/bash\necho hi\nexit 0\n")
    stub.chmod(0o755)
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": str(stub)},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg)
        seen: list[str] = []

        async def collect():
            async for event in jm.events():
                seen.append(event["type"])
                if event["type"] == "job.finished":
                    return

        task = asyncio.create_task(collect())
        await asyncio.sleep(0.05)  # let the subscriber register
        cluster = cfg.clusters[0]
        await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(task, timeout=15)
        return seen

    seen = asyncio.run(scenario())
    assert seen == ["job.queued", "job.started", "job.finished"]


def test_unwritable_backup_dir_fails_job_with_reason(tmp_path, monkeypatch):
    """A workspace it cannot create → a `failed` job carrying the reason, not a
    task that dies silently leaving the job frozen at `queued` (and the VM
    locked forever)."""
    if os.geteuid() == 0:
        pytest.skip("filesystem permission bits don't apply to root")

    def fake_locate(hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None, timeout=None):
        return discovery.DomainLocation(hypervisors[0], name=uuid, state="shut off")

    monkeypatch.setattr(discovery, "locate", fake_locate)

    backup_dir = tmp_path / "b"
    backup_dir.mkdir()  # writable, so the job store initialises fine
    # …but the VM's own subtree can't be created (r-x, no write), so preparing
    # the per-job log dir raises PermissionError.
    vm_dir = backup_dir / "u-1"
    vm_dir.mkdir()
    vm_dir.chmod(0o500)

    cfg = AppConfig(
        backup={"dir": str(backup_dir)},
        runner={"backup_command": "true"},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job, jm

    try:
        job, jm = asyncio.run(scenario())
        assert job.status == "failed"
        assert job.started_at is None  # it never actually started
        assert job.error and "Permission denied" in job.error  # says why
        assert "u-1" in job.error  # and where
        assert not jm.is_active("u-1")  # per-VM lock was released
    finally:
        vm_dir.chmod(0o700)  # let pytest clean up the tmp tree


def test_job_timeout_terminates_hung_run(tmp_path, monkeypatch):
    """runner.job_timeout bounds a wedged run: past the ceiling it is torn
    down via the normal SIGTERM path and marked failed — the worker slot,
    per-VM lock and NBD port come back."""
    from nc_backup import jobs as jobs_mod

    def fake_locate(hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None, timeout=None):
        return discovery.DomainLocation(hypervisors[0], name=uuid, state="shut off")

    monkeypatch.setattr(discovery, "locate", fake_locate)
    monkeypatch.setattr(jobs_mod, "_CANCEL_GRACE_SECONDS", 0.3)
    stub = tmp_path / "vnb-hang"
    stub.write_text("#!/bin/bash\necho running\nsleep 60\n")
    stub.chmod(0o755)
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": str(stub), "job_timeout": 0.3},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job, jm

    job, jm = asyncio.run(scenario())
    assert job.status == "failed"
    assert "timed out" in (job.error or "")
    assert not jm.is_active("u-1")
