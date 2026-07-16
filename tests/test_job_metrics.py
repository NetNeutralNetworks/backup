"""JobManager metrics: per-backup summary, disk/net split, vm_state last-backup."""

import asyncio

from conftest import fake_locate

from nc_backup import discovery, resource, storage
from nc_backup.config import AppConfig
from nc_backup.jobs import Job, JobManager
from nc_backup.metrics import MetricsStore

_SAMPLES = [
    (0.0, resource.Sample()),
    (10.0, resource.Sample(
        rchar=1000, wchar=800, read_bytes=200, write_bytes=480,
        sock_rx=900, sock_tx=20,
    )),
]


def _summary_for(tmp_path, monkeypatch, block_io, job_id):
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job = Job(
        id=job_id, uuid="u1", cluster="c1", kind="backup", level="full",
        repository="r1", repository_dir=tmp_path,
    )
    job.ended_at = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        storage, "filesystem_info", lambda p: storage.FilesystemInfo(
            "ext4" if block_io else "nfs4", block_io
        )
    )
    jm._record_summary(store, job, _SAMPLES, 10.0)
    return store.get_summary(job_id)


def test_summary_local_uses_block_counters(tmp_path, monkeypatch):
    s = _summary_for(tmp_path, monkeypatch, block_io=True, job_id="j-local")
    assert s["block_io"] == 1
    assert s["disk_read_bytes"] == 200 and s["disk_write_bytes"] == 480  # physical
    assert s["net_in_bytes"] == 900 and s["net_out_bytes"] == 20
    assert s["avg_disk_write_bps"] == 48.0  # 480 / 10s


def test_summary_share_uses_syscall_minus_socket(tmp_path, monkeypatch):
    s = _summary_for(tmp_path, monkeypatch, block_io=False, job_id="j-nfs")
    assert s["block_io"] == 0
    # NFS approximation: rchar-sock_rx, wchar-sock_tx.
    assert s["disk_read_bytes"] == 100 and s["disk_write_bytes"] == 780
    assert s["net_in_bytes"] == 900 and s["net_out_bytes"] == 20


def _backup_cfg(tmp_path):
    return AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]},
        config={"runner": {"backup_command": "true", "restore_command": "true"}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )


def test_succeeded_backup_records_summary_and_last_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", fake_locate)
    store = MetricsStore(tmp_path / "m.db")
    cfg = _backup_cfg(tmp_path)

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    # vm_state carries both discovery (from locate) and last-backup.
    vm = store.get_vm("u-1")
    assert vm["last_backup_status"] == "succeeded"
    assert vm["last_backup_job_id"] == job.id
    assert vm["hypervisor"] == "h"  # recorded on locate
    # A summary row exists for the succeeded backup.
    assert store.get_summary(job.id) is not None


def test_failed_backup_updates_last_backup_only(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", fake_locate)
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]},
        config={"runner": {"backup_command": "false"}},  # exits nonzero → failed
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert store.get_vm("u-1")["last_backup_status"] == "failed"
    assert store.get_summary(job.id) is None  # no summary for a failed backup
