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
        self.last_heartbeat = None

    @property
    def enabled(self):
        return True

    async def alert(self, message, description=None, priority="P3"):
        self.alerts.append((message, description))
        return True

    async def heartbeat(self, now=None):
        return True


class FakeRecover:
    """Records each recovery call; emits one virsh command via `record`."""

    def __init__(self):
        self.calls = []

    def __call__(
        self, hypervisors, uuid, *, virsh_command="virsh", scratch_dir=None,
        output_dir=None, record=None,
    ):
        self.calls.append({"uuid": uuid, "output_dir": output_dir})
        if record is not None:
            record(["virsh", "-c", "uri", "domjobabort", "domA"])
        return recovery.RecoveryResult(ok=True, domain="domA", hypervisor="h")


def _fake_locate(hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None):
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
        # _kill_after_grace runs recovery after SIGKILL, possibly after done.set().
        for _ in range(200):
            if recover.calls:
                break
            await asyncio.sleep(0.02)
        return job

    job = asyncio.run(scenario())
    assert job.status == "cancelled"
    assert len(recover.calls) == 1  # SIGKILL escalation triggered hypervisor cleanup
