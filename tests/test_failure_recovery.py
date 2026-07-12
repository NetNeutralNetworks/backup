"""Step 9: backup failure recovery + notifications, and SIGKILL-escalation cleanup."""

import asyncio
import datetime

import pytest

from nc_backup import discovery, jobs, recovery
from nc_backup.config import AppConfig
from nc_backup.jobs import JobManager


class FakeNotifier:
    def __init__(self):
        self.alerts = []

    @property
    def enabled(self):
        return True

    async def alert(self, message, description=None, priority="P3"):
        self.alerts.append((message, description))
        return True


class FakeRecover:
    """Records each recovery call; emits one virsh command via `record`."""

    def __init__(self):
        self.calls = []

    def __call__(
        self, hypervisors, uuid, *, virsh_command="virsh", scratch_dir=None,
        output_dir=None, record=None, timeout=None, ssh_dir=None,
    ):
        self.calls.append(
            {"uuid": uuid, "output_dir": output_dir, "scratch_dir": scratch_dir}
        )
        if record is not None:
            record(["virsh", "-c", "uri", "domjobabort", "domA"])
        return recovery.RecoveryResult(ok=True, domain="domA", hypervisor="h")


def _fake_locate(
    hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None,
    timeout=None, ssh_dir=None,
):
    return discovery.DomainLocation(hypervisors[0], name="domA", state="shut off")


def _config(tmp_path, command):
    return AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": command},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [{"uuid": "u-1", "type": "auto"}],
            }
        ],
    )


def _failing_stub(tmp_path):
    stub = tmp_path / "vnb-fail"
    stub.write_text("#!/bin/bash\necho starting\nexit 3\n")
    stub.chmod(0o755)
    return stub


def test_failure_triggers_recovery_and_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _config(tmp_path, str(_failing_stub(tmp_path)))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    # Recovery ran once, targeting the fresh partial chain this run created.
    assert len(recover.calls) == 1
    assert recover.calls[0]["output_dir"] == job.cleanup_output
    # The only active job → the shared scratch dir is safe to clear.
    assert recover.calls[0]["scratch_dir"] is not None
    # A failure alert was sent, and the recovery virsh command is attributed.
    assert len(notifier.alerts) == 1
    assert "u-1" in notifier.alerts[0][0]
    assert any(c["phase"] == "recovery" for c in job.commands)


def test_preflight_recovery_when_last_failed_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _config(tmp_path, str(_failing_stub(tmp_path)))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job1 = await jm.submit_backup(cluster, cluster.vms[0], None)
        await asyncio.wait_for(job1.done.wait(), timeout=15)
        job2 = await jm.submit_backup(cluster, cluster.vms[0], None)
        await asyncio.wait_for(job2.done.wait(), timeout=15)
        return job1, job2

    job1, job2 = asyncio.run(scenario())
    assert job1.status == "failed" and job2.status == "failed"
    # job1: on-failure recovery (1). job2: pre-flight (last failed) + on-failure (2).
    # The extra call over job1 proves pre-flight ran; total is bounded at 3 — no
    # unbounded retry loop (each run recovers at most pre-flight + on-failure).
    assert len(recover.calls) == 3
    assert len(notifier.alerts) == 2


def test_recovery_withholds_scratch_while_another_job_runs(tmp_path, monkeypatch):
    """The scratch dir is shared and not namespaced per VM: recovering one VM
    must not clear it while another VM's job is still using it."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-mixed"
    stub.write_text(
        '#!/bin/bash\ncase "$*" in *u-1*) echo failing; exit 3;;'
        " *) echo running; sleep 10;; esac\n"
    )
    stub.chmod(0o755)
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": str(stub)},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [{"uuid": "u-1", "type": "auto"}, {"uuid": "u-2", "type": "auto"}],
            }
        ],
    )
    recover = FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=recover)
        cluster = cfg.clusters[0]
        slow = await jm.submit_backup(cluster, cluster.vms[1], "full")  # u-2 runs
        while slow.status != "running":
            await asyncio.sleep(0.02)
        fast = await jm.submit_backup(cluster, cluster.vms[0], "full")  # u-1 fails
        await asyncio.wait_for(fast.done.wait(), timeout=15)
        await jm.cancel(slow.id)
        await asyncio.wait_for(slow.done.wait(), timeout=15)
        return fast

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert len(recover.calls) == 1
    assert recover.calls[0]["scratch_dir"] is None  # u-2 was still running


def test_sigkill_escalation_runs_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    monkeypatch.setattr(jobs, "_CANCEL_GRACE_SECONDS", 0.3)
    # A stub that traps SIGTERM and keeps running, forcing SIGKILL escalation.
    stub = tmp_path / "vnb-stubborn"
    stub.write_text("#!/bin/bash\ntrap 'echo trapped' TERM\necho running\nwhile true; do sleep 0.1; done\n")
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    recover = FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        while job.status != "running":
            await asyncio.sleep(0.02)
        await jm.cancel(job.id)
        await asyncio.wait_for(job.done.wait(), timeout=15)
        # The escalation's recovery is awaited before the job is torn down, so
        # by `done` it has already run and the per-VM lock is free again.
        assert not jm.is_active("u-1")
        return job

    job = asyncio.run(scenario())
    assert job.status == "cancelled"
    assert len(recover.calls) == 1  # SIGKILL escalation triggered hypervisor cleanup


def _verify_cfg(tmp_path, backup_body, verify_body):
    """Config whose backup + verify (restore_command) are separate stub scripts."""
    backup = tmp_path / "vnb"
    backup.write_text("#!/bin/bash\n" + backup_body)
    backup.chmod(0o755)
    verify = tmp_path / "vnbrestore"
    verify.write_text("#!/bin/bash\n" + verify_body)
    verify.chmod(0o755)
    return AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": str(backup), "restore_command": str(verify)},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )


def test_backup_verified_after_success(tmp_path, monkeypatch):
    """A successful backup runs a verify phase in the same job; both succeed."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n',
        "exit 0\n",
    )
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded" and not job.verify_failed
    assert [c["phase"] for c in job.commands] == ["backup", "verify"]
    assert not notifier.alerts and not recover.calls


def test_failed_verify_fails_backup_keeps_chain(tmp_path, monkeypatch):
    """A backup that writes fine but fails verify → job failed + alert, but the
    chain is kept and no hypervisor recovery runs (the tool exited cleanly)."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n',
        "echo 'checksum mismatch'\nexit 1\n",
    )
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed" and job.verify_failed
    assert "verification failed" in (job.error or "")
    assert len(notifier.alerts) == 1  # alerted
    assert not recover.calls  # but NOT recovered — nothing to undo
    assert job.cleanup_output is not None and job.cleanup_output.exists()  # chain kept


def test_insufficient_free_space_fails_backup(tmp_path, monkeypatch):
    """At start time, a backup that would breach the free-space floor fails
    (before the process runs) and alerts."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # Volume almost full → the default 10% floor cannot be met (reserved is 0
    # here since disk_sizes is stubbed to {} by the autouse fixture).
    monkeypatch.setattr(
        jobs.storage, "volume_usage",
        lambda d: {"total_bytes": 1000, "used_bytes": 995, "free_bytes": 5},
    )
    cfg = _config(tmp_path, "true")  # backup_command never runs; guard fails first
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert "insufficient free space" in (job.error or "")
    assert len(notifier.alerts) == 1
    assert not [c for c in job.commands if c["phase"] == "backup"]  # never launched


def test_threshold_skip_marks_job_skipped(tmp_path, monkeypatch):
    """An increment below --threshold: virtnbdbackup logs a skip line and exits
    0. The job is `skipped` (not succeeded), verify does NOT run, no alert."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        'echo "Backup size [10] does not meet required threshold [999], '
        'skipping backup."\nexit 0\n',
        "exit 0\n",
    )
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], None)
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "skipped"
    assert [c["phase"] for c in job.commands] == ["backup"]  # verify NOT run
    assert not notifier.alerts and not recover.calls


def test_submit_verify_runs_standalone_job(tmp_path, monkeypatch):
    """On-demand verify of the newest chain → its own kind='verify' job."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(tmp_path, "exit 0\n", "exit 0\n")
    (tmp_path / "b" / "u-1" / "20240101_000000" / "20240101_000000").mkdir(parents=True)

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=FakeRecover())
        cluster = cfg.clusters[0]
        job = await jm.submit_verify(cluster, cluster.vms[0])
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.kind == "verify" and job.status == "succeeded"
    assert job.level == "20240101_000000/20240101_000000"
    assert [c["phase"] for c in job.commands] == ["verify"]
