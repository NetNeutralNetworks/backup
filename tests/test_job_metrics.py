"""JobManager metrics: per-backup summary, disk/net split, vm_state last-backup."""

import asyncio
import os

import pytest

from conftest import fake_locate

from nc_backup.config import AppConfig
from nc_backup.hypervisor import discovery
from nc_backup.jobs.manager import Job, JobManager
from nc_backup.metrics import resource
from nc_backup.metrics.store import MetricsStore
from nc_backup.repository import storage

_SAMPLES = [
    (0.0, resource.Sample()),
    (
        10.0,
        resource.Sample(
            rchar=1000,
            wchar=800,
            read_bytes=200,
            write_bytes=480,
            sock_rx=900,
            sock_tx=20,
        ),
    ),
]


def _summary_for(tmp_path, monkeypatch, block_io, job_id):
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job = Job(
        id=job_id,
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
        repository="r1",
        repository_dir=tmp_path,
    )
    job.ended_at = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        storage,
        "filesystem_info",
        lambda p: storage.FilesystemInfo("ext4" if block_io else "nfs4", block_io),
    )
    jm._record_summary(store, job, _SAMPLES, 10.0)
    return store.get_summary(job_id)


def test_summary_local_uses_block_counters(tmp_path, monkeypatch):
    s = _summary_for(tmp_path, monkeypatch, block_io=True, job_id="j-local")
    assert s["block_io"] == 1
    assert s["disk_read_bytes"] == 200 and s["disk_write_bytes"] == 480  # physical
    assert s["net_in_bytes"] == 900 and s["net_out_bytes"] == 20
    assert s["avg_disk_write_bps"] == 48.0  # 480 / 10s


def test_summary_verify_seconds_from_verify_phase(tmp_path, monkeypatch):
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    monkeypatch.setattr(
        storage, "filesystem_info", lambda p: storage.FilesystemInfo("ext4", True)
    )

    def job(job_id, kind, commands):
        j = Job(
            id=job_id,
            uuid="11111111-1111-1111-1111-111111111111",
            cluster="c1",
            kind=kind,
            level="full",
            repository="r1",
            repository_dir=tmp_path,
        )
        j.ended_at = "2026-01-01T00:00:00+00:00"
        j.commands = commands
        return j

    # Backup with an inline verify phase → the phase's stamped duration.
    jm._record_summary(
        store,
        job(
            "j-b",
            "backup",
            [
                {"phase": "backup", "argv": [], "duration_seconds": 30.0},
                {"phase": "verify", "argv": [], "duration_seconds": 12.5},
            ],
        ),
        _SAMPLES,
        42.5,
    )
    assert store.get_summary("j-b")["verify_seconds"] == 12.5
    # Standalone (manual) verify job → its verify phase duration.
    jm._record_summary(
        store,
        job(
            "j-v", "verify", [{"phase": "verify", "argv": [], "duration_seconds": 7.0}]
        ),
        _SAMPLES,
        7.0,
    )
    assert store.get_summary("j-v")["verify_seconds"] == 7.0
    # No verify ran (per-VM verify disabled) → NULL, not 0.
    jm._record_summary(
        store,
        job(
            "j-n", "backup", [{"phase": "backup", "argv": [], "duration_seconds": 30.0}]
        ),
        _SAMPLES,
        30.0,
    )
    assert store.get_summary("j-n")["verify_seconds"] is None


def test_finalize_records_last_restore_for_restore_job(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job = Job(
        id="r9",
        uuid="99999999-9999-9999-9999-999999999999",
        cluster="c1",
        kind="restore",
        level="files_only",
        repository="r1",
        repository_dir=tmp_path,
    )
    job.ended_at = "2026-01-01T00:00:00+00:00"
    job.status = "succeeded"
    # No sampler → the summary is skipped, but last-restore must still land.
    asyncio.run(jm._finalize_job_metrics(job, None))
    row = store.get_vm("99999999-9999-9999-9999-999999999999")
    assert row["last_restore_status"] == "succeeded"
    assert row["last_restore_level"] == "files_only"
    assert row["last_restore_job_id"] == "r9"


def test_summary_share_uses_syscall_minus_socket(tmp_path, monkeypatch):
    s = _summary_for(tmp_path, monkeypatch, block_io=False, job_id="j-nfs")
    assert s["block_io"] == 0
    # NFS approximation: rchar-sock_rx, wchar-sock_tx.
    assert s["disk_read_bytes"] == 100 and s["disk_write_bytes"] == 780
    assert s["net_in_bytes"] == 900 and s["net_out_bytes"] == 20


def _backup_cfg(tmp_path):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": "true", "restore_command": "true"}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )


def test_a_backup_asks_the_host_the_vm_was_last_seen_on_first(tmp_path, monkeypatch):
    hints = []

    def locate(*args, first=None, **kwargs):
        hints.append(first)
        return fake_locate(*args, **kwargs)

    monkeypatch.setattr(discovery, "locate", locate)
    store = MetricsStore(tmp_path / "m.db")
    cfg = _backup_cfg(tmp_path)

    async def scenario():
        jm = JobManager(
            lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store
        )
        cluster = cfg.clusters[0]
        for _ in range(2):
            job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
            await asyncio.wait_for(job.done.wait(), timeout=15)

    asyncio.run(scenario())
    assert hints == [None, "h"]


def test_succeeded_backup_records_summary_and_last_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", fake_locate)
    store = MetricsStore(tmp_path / "m.db")
    cfg = _backup_cfg(tmp_path)

    async def scenario():
        jm = JobManager(
            lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store
        )
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    # vm_state carries both discovery (from locate) and last-backup.
    vm = store.get_vm("a1a1a1a1-1111-1111-1111-111111111111")
    assert vm["last_backup_status"] == "succeeded"
    assert vm["last_backup_job_id"] == job.id
    assert vm["last_backup_ok_at"] == job.ended_at  # anchor advanced
    assert vm["hypervisor"] == "h"  # recorded on locate
    # A summary row exists for the succeeded backup.
    assert store.get_summary(job.id) is not None


def test_succeeded_manual_verify_records_summary_with_verify_seconds(tmp_path):
    """A standalone (manual) verify job records a kind='verify' summary row
    carrying verify_seconds, so the VM page's verify-duration chart sees it."""
    store = MetricsStore(tmp_path / "m.db")
    cfg = _backup_cfg(tmp_path)
    (
        tmp_path
        / "b"
        / "a1a1a1a1-1111-1111-1111-111111111111"
        / "20240101_000000"
        / "20240101_000000"
    ).mkdir(parents=True)

    async def scenario():
        jm = JobManager(
            lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store
        )
        cluster = cfg.clusters[0]
        job = await jm.submit_verify(cluster, cluster.vms[0])
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    s = store.get_summary(job.id)
    assert s is not None and s["kind"] == "verify"
    assert s["verify_seconds"] is not None


def test_failed_backup_updates_last_backup_only(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", fake_locate)
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": "false"}},  # exits nonzero → failed
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )

    async def scenario():
        jm = JobManager(
            lambda: cfg, recover=lambda *a, **k: None, metrics=lambda: store
        )
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    vm = store.get_vm("a1a1a1a1-1111-1111-1111-111111111111")
    assert vm["last_backup_status"] == "failed"
    assert vm["last_backup_ok_at"] is None  # a failure never anchors staleness
    assert store.get_summary(job.id) is None  # no summary for a failed backup


# ---- authoritative chain sizes (dump + stat) + last-verify -------------------


class _FakeDump:
    """Stands in for subprocess.run: returns a canned `-o dump` output."""

    def __init__(self, text, rc=0):
        self.stdout, self.returncode = text, rc

    def __call__(self, argv, **kwargs):
        assert "dump" in argv  # sanity: only the dump probe runs here
        return self


def _chain_job(tmp_path, job_id="j1"):
    out = (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20260101_000000"
        / "20260101_000000"
    )
    out.mkdir(parents=True, exist_ok=True)
    job = Job(
        id=job_id,
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
        repository="r1",
        repository_dir=tmp_path / "b",
        output_dir=out,
    )
    job.ended_at = "2026-01-01T01:00:00+00:00"
    return job, out


def test_record_chain_sizes_upserts_and_returns_delta(tmp_path, monkeypatch):
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job, out = _chain_job(tmp_path)
    (out / "vda.full.data").write_bytes(b"x" * 100)

    monkeypatch.setattr(
        jobs_metrics.subprocess,
        "run",
        _FakeDump('[{"dataSize": 300, "diskName": "vda", "virtualSize": 1000}]'),
    )
    first = jm._record_chain_sizes(store, job)
    assert first == {
        "logical_bytes": 300,
        "stored_bytes": 100,
        "compression_ratio": 3.0,
    }
    row = store.get_chain(
        "r1",
        "11111111-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    assert row["logical_bytes"] == 300 and row["stored_bytes"] == 100

    # An increment lands: chain totals grow; the job's own numbers are the delta.
    (out / "vda.inc.virtnbdbackup.1.data").write_bytes(b"x" * 20)
    monkeypatch.setattr(
        jobs_metrics.subprocess,
        "run",
        _FakeDump(
            '[{"dataSize": 300, "diskName": "vda", "virtualSize": 1000},'
            ' {"dataSize": 80, "diskName": "vda", "virtualSize": 1000}]'
        ),
    )
    job2, _ = _chain_job(tmp_path, job_id="j2")
    second = jm._record_chain_sizes(store, job2)
    assert second == {"logical_bytes": 80, "stored_bytes": 20, "compression_ratio": 4.0}
    row = store.get_chain(
        "r1",
        "11111111-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    assert row["logical_bytes"] == 380 and row["stored_bytes"] == 120


def test_record_chain_sizes_dump_failure_still_stats(tmp_path, monkeypatch):
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job, out = _chain_job(tmp_path)
    (out / "vda.full.data").write_bytes(b"x" * 100)
    monkeypatch.setattr(jobs_metrics.subprocess, "run", _FakeDump("garbage", rc=1))
    result = jm._record_chain_sizes(store, job)
    # No logical size, but the stored bytes are still authoritative.
    assert result == {
        "logical_bytes": None,
        "stored_bytes": 100,
        "compression_ratio": None,
    }


def test_summary_carries_kind_and_chain_sizes(tmp_path, monkeypatch):
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job = Job(
        id="j9",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="inc",
        repository="r1",
        repository_dir=tmp_path,
    )
    job.ended_at = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        storage,
        "filesystem_info",
        lambda p: storage.FilesystemInfo("ext4", True),
    )
    jm._record_summary(
        store,
        job,
        _SAMPLES,
        10.0,
        {
            "logical_bytes": 80,
            "stored_bytes": 20,
            "compression_ratio": 4.0,
        },
    )
    s = store.get_summary("j9")
    assert s["kind"] == "backup"
    assert s["logical_bytes"] == 80 and s["stored_bytes"] == 20
    assert s["compression_ratio"] == 4.0


def test_summary_fallback_from_chain_sizes_when_no_samples(tmp_path, monkeypatch):
    """A short job (<2 samples) still gets non-zero tiles from the chain dump."""
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    jm = JobManager(lambda: cfg, metrics=lambda: store)
    job = Job(
        id="short",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
        repository="r1",
        repository_dir=tmp_path,
    )
    job.ended_at = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        storage, "filesystem_info", lambda p: storage.FilesystemInfo("ext4", True)
    )
    row = jm._record_summary(
        store,
        job,
        [],
        4.0,
        {
            "logical_bytes": 300,
            "stored_bytes": 100,
            "compression_ratio": 3.0,
        },
    )
    assert row["disk_write_bytes"] == 100 and row["net_in_bytes"] == 300
    assert row["avg_disk_write_bps"] == 25.0  # 100 / 4s
    assert row["peak_disk_write_bps"] == 0.0  # no rate basis
    assert store.get_summary("short")["disk_write_bytes"] == 100


def test_finalize_publishes_summary_event(tmp_path, monkeypatch):
    """A succeeded backup's finalize fans a `summary` event onto the bus."""
    store = MetricsStore(tmp_path / "m.db")
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r1", "dir": str(tmp_path / "b")}]}
    )
    published = []

    class _Bus:
        def publish(self, kind, data):
            published.append((kind, data))

    jm = JobManager(lambda: cfg, metrics=lambda: store, bus=_Bus())
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
        repository="r1",
        repository_dir=tmp_path,
    )
    job.status, job.ended_at = "succeeded", "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        storage, "filesystem_info", lambda p: storage.FilesystemInfo("ext4", True)
    )
    # Isolate the summary path from the chain dump (subprocess/FS).
    monkeypatch.setattr(
        JobManager, "_record_chain_sizes", staticmethod(lambda *a, **k: None)
    )

    class _Sampler:
        samples = _SAMPLES
        duration = 10.0

    asyncio.run(jm._finalize_job_metrics(job, _Sampler()))
    kinds = [k for k, _ in published]
    assert "summary" in kinds
    summary = next(d for k, d in published if k == "summary")
    assert summary["job_id"] == "j1" and summary["disk_write_bytes"] == 480


def test_short_job_gets_at_least_one_sample(tmp_path, monkeypatch):
    """Sample-first cadence: a sub-interval job still records ≥1 sample."""
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    monkeypatch.setattr(jobs_metrics, "_EARLY_INTERVAL", 0.02)
    monkeypatch.setattr(
        resource,
        "sample",
        lambda pid: resource.Sample(
            rchar=10,
            wchar=8,
            read_bytes=2,
            write_bytes=4,
            sock_rx=9,
            sock_tx=1,
            cpu_seconds=0.1,
            rss_bytes=1024,
        ),
    )

    class _Proc:
        pid = os.getpid()
        returncode = None

    job = Job(
        id="short",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
    )
    job.procs.append(_Proc())

    async def scenario():
        # interval=3s, but the early cadence (0.02s here) samples right away.
        sampler = jobs_metrics._ResourceSampler(job, store, 3.0, "backup")
        sampler.start()
        await asyncio.sleep(0.1)  # < the 3s configured interval
        job.procs[0].returncode = 0  # process exits
        await sampler.stop()
        return sampler

    sampler = asyncio.run(scenario())
    assert len(sampler.samples) >= 1
    assert store.resource_window()  # rows landed in the store


def test_sampler_adds_up_the_processes_a_job_runs_in_turn(tmp_path, monkeypatch):
    """An RBD backup runs one process per disk, each counting from 0."""
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    monkeypatch.setattr(jobs_metrics, "_EARLY_INTERVAL", 0.01)
    # pid → that process's own counters, growing by one step per reading.
    steps = {1: 100, 2: 7}
    reads: dict[int, int] = {}

    def sample(pid):
        reads[pid] = reads.get(pid, 0) + 1
        n = steps[pid] * reads[pid]
        return resource.Sample(wchar=n, sock_rx=n, cpu_seconds=0.5, rss_bytes=pid)

    monkeypatch.setattr(resource, "sample", sample)

    class _Proc:
        returncode = None

        def __init__(self, pid):
            self.pid = pid

    job = Job(id="two", uuid="u", cluster="c1", kind="backup", level="full")

    async def scenario():
        sampler = jobs_metrics._ResourceSampler(job, store, 3.0, "backup")
        sampler.start()
        for pid in (1, 2):
            job.procs.append(_Proc(pid))
            while reads.get(pid, 0) < 3:
                await asyncio.sleep(0.005)
            job.procs[-1].returncode = 0
        await sampler.stop()
        return [s for _, s in sampler.samples]

    samples = asyncio.run(scenario())
    totals = [s.sock_rx for s in samples]
    assert totals == sorted(totals)  # never falls back to 0 at the second process
    assert samples[-1].sock_rx == samples[-1].wchar == 100 * reads[1] + 7 * reads[2]
    assert samples[-1].rss_bytes == 2  # memory is the running process's own


def test_sampler_adds_up_processes_that_run_side_by_side(tmp_path, monkeypatch):
    """An RBD backup exports its disks at once: one process each."""
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    monkeypatch.setattr(jobs_metrics, "_EARLY_INTERVAL", 0.01)
    counters = {1: 100, 2: 7}
    monkeypatch.setattr(
        resource,
        "sample",
        lambda pid: resource.Sample(sock_rx=counters[pid], rss_bytes=pid),
    )

    class _Proc:
        returncode = None

        def __init__(self, pid):
            self.pid = pid

    job = Job(id="par", uuid="u", cluster="c1", kind="backup", level="full")
    job.procs = [_Proc(1), _Proc(2)]

    async def scenario():
        sampler = jobs_metrics._ResourceSampler(job, store, 3.0, "backup")
        sampler.start()
        while not sampler.samples:
            await asyncio.sleep(0.005)
        job.procs[0].returncode = 0
        counters[2] = 50
        while sampler.samples[-1][1].sock_rx != 150:
            await asyncio.sleep(0.005)
        await sampler.stop()
        return [s for _, s in sampler.samples]

    samples = asyncio.run(scenario())
    assert (samples[0].sock_rx, samples[0].rss_bytes) == (107, 3)
    assert (samples[-1].sock_rx, samples[-1].rss_bytes) == (150, 2)


@pytest.mark.parametrize(
    "kind,expected",
    [
        # rchar, wchar, sock_rx, sock_tx
        ("backup", (100, 160, 100, 5)),
        ("restore", (100, 160, 5, 100)),
        ("verify", (60, 160, 5, 5)),
    ],
)
def test_sampler_ends_no_lower_than_what_the_job_streamed(
    tmp_path, monkeypatch, kind, expected
):
    """A process is last read some time before it ends; the bytes an RBD job
    is known to have streamed top its totals up. Not a verify's: it streams
    nothing."""
    from nc_backup.jobs import metrics as jobs_metrics

    store = MetricsStore(tmp_path / "m.db")
    monkeypatch.setattr(jobs_metrics, "_EARLY_INTERVAL", 0.01)
    read = resource.Sample(rchar=60, wchar=160, sock_rx=5, sock_tx=5)
    monkeypatch.setattr(resource, "sample", lambda pid: read)

    class _Proc:
        pid, returncode = 1, None

    job = Job(id="tail", uuid="u", cluster="c1", kind="backup", level="full")
    job.streamed_bytes = 100

    async def scenario(proc):
        sampler = jobs_metrics._ResourceSampler(job, store, 3.0, kind)
        sampler.start()
        job.procs[:] = [proc] if proc else []
        while proc and not sampler.samples:
            await asyncio.sleep(0.005)
        await sampler.stop()
        return [s for _, s in sampler.samples]

    last = asyncio.run(scenario(_Proc()))[-1]
    assert (last.rchar, last.wchar, last.sock_rx, last.sock_tx) == expected
    # A job too short to be read at all still gets its totals.
    samples = asyncio.run(scenario(None))
    assert [s.rchar for s in samples] == ([] if kind == "verify" else [100])


def test_last_verify_recorded_for_verify_and_backup_jobs(tmp_path):
    store = MetricsStore(tmp_path / "m.db")

    verify = Job(
        id="v1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="verify",
        level="verify",
    )
    verify.status, verify.ended_at = "failed", "2026-01-01T00:00:00+00:00"
    JobManager._record_last_verify(store, verify)
    assert (
        store.get_vm("11111111-1111-1111-1111-111111111111")["last_verify_status"]
        == "failed"
    )

    # A succeeded backup implies its inline verify passed.
    backup = Job(
        id="b1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
    )
    backup.status, backup.ended_at = "succeeded", "2026-01-01T01:00:00+00:00"
    JobManager._record_last_verify(store, backup)
    vm = store.get_vm("11111111-1111-1111-1111-111111111111")
    assert vm["last_verify_status"] == "succeeded"
    assert vm["last_verify_job_id"] == "b1"

    # A clean backup whose verify failed marks the verify failed.
    bad = Job(
        id="b2",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
    )
    bad.status, bad.ended_at = "failed", "2026-01-01T02:00:00+00:00"
    bad.verify_failed = True
    JobManager._record_last_verify(store, bad)
    assert (
        store.get_vm("11111111-1111-1111-1111-111111111111")["last_verify_status"]
        == "failed"
    )

    # Any other failed backup says nothing about verification.
    other = Job(
        id="b3",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="full",
    )
    other.status, other.ended_at = "failed", "2026-01-01T03:00:00+00:00"
    JobManager._record_last_verify(store, other)
    assert (
        store.get_vm("11111111-1111-1111-1111-111111111111")["last_verify_job_id"]
        == "b2"
    )  # unchanged
