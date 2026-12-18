"""Step 9: backup failure recovery + notifications, and SIGKILL-escalation cleanup."""

import asyncio

from conftest import json_log
from nc_backup.hypervisor import discovery, recovery
from nc_backup.jobs import manager as jobs, space as jobs_space
from nc_backup.config import AppConfig
from nc_backup.jobs.manager import JobManager
from nc_backup.metrics.store import MetricsStore


class FakeNotifier:
    def __init__(self):
        self.alerts = []

    @property
    def enabled(self):
        return True

    async def alert(self, message, description=None, priority="P3", alias=None):
        self.alerts.append((message, description, priority, alias))
        return True


class FakeRecover:
    """Records each recovery call; emits one virsh command via `record`."""

    def __init__(self):
        self.calls = []

    def __call__(
        self,
        hypervisors,
        uuid,
        *,
        virsh_command="virsh",
        scratch_dir=None,
        output_dir=None,
        checkpoint_dir=None,
        checkpoints=True,
        record=None,
        timeout=None,
        ssh_dir=None,
        tls_dir=None,
    ):
        self.calls.append(
            {
                "uuid": uuid,
                "output_dir": output_dir,
                "scratch_dir": scratch_dir,
                "checkpoints": checkpoints,
                "checkpoint_dir": checkpoint_dir,
            }
        )
        if record is not None:
            record(["virsh", "-c", "uri", "domjobabort", "domA"])
        return recovery.RecoveryResult(ok=True, domain="domA", hypervisor="h")


def _fake_locate(
    hypervisors,
    uuid,
    virsh_command="virsh",
    *,
    runner=None,
    record=None,
    timeout=None,
    ssh_dir=None,
    tls_dir=None,
    first=None,
):
    return discovery.DomainLocation(hypervisors[0], name="domA", state="shut off")


def _config(tmp_path, command):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        # warning_threshold=1: these tests assert the alert *mechanics* on a
        # single failure, so they pin the threshold rather than depend on the
        # shipped default (which suppresses the first failure).
        config={
            "runner": {"backup_command": command},
            "notifications": {"warning_threshold": 1},
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"}
                ],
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
    # A chained (full) backup → its per-VM checkpoint store is cleared too.
    assert (
        recover.calls[0]["checkpoint_dir"]
        == tmp_path / "b" / "a1a1a1a1-1111-1111-1111-111111111111" / "checkpoints"
    )
    # A failure alert was sent, and the recovery virsh command is attributed.
    assert len(notifier.alerts) == 1
    assert "a1a1a1a1-1111-1111-1111-111111111111" in notifier.alerts[0][0]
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


def _threshold_cfg(tmp_path, backup_stub, *, warning, critical):
    """Config with a passing verify stub and per-VM failure alert thresholds."""
    verify = tmp_path / "vnbrestore-ok"
    verify.write_text("#!/bin/bash\nexit 0\n")
    verify.chmod(0o755)
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {
                "backup_command": str(backup_stub),
                "restore_command": str(verify),
            },
            "notifications": {
                "warning_threshold": warning,
                "critical_threshold": critical,
            },
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"}
                ],
            }
        ],
    )


def test_successive_failures_escalate_and_reset(tmp_path, monkeypatch):
    """With warning=2/critical=3: the first failure is suppressed, the second
    alerts warning (P3), the third+ escalate to critical (P2), and a success
    resets the streak so the next single failure is suppressed again."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # A stub that fails unless a `succeed` marker exists next to it; on success
    # it writes a minimal chain so the backup (and its verify) pass.
    stub = tmp_path / "vnb-toggle"
    stub.write_text(
        "#!/bin/bash\n"
        'ctrl="$(dirname "$0")"\n'
        'if [ -e "$ctrl/succeed" ]; then\n'
        '  while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        '  mkdir -p "$out"; echo data > "$out/vda.full.data"; exit 0\n'
        "fi\n"
        "echo failing; exit 3\n"
    )
    stub.chmod(0o755)
    cfg = _threshold_cfg(tmp_path, stub, warning=2, critical=3)
    notifier = FakeNotifier()

    async def run_backup(jm, cluster):
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=FakeRecover())
        cluster = cfg.clusters[0]
        for _ in range(4):  # four successive failures
            await run_backup(jm, cluster)
        (tmp_path / "succeed").touch()  # next run succeeds → resets streak
        succ = await run_backup(jm, cluster)
        (tmp_path / "succeed").unlink()  # fail again from a clean streak
        await run_backup(jm, cluster)
        return succ

    succ = asyncio.run(scenario())
    assert succ.status == "succeeded"
    # Failures 1..4: #1 suppressed (<2), #2 warning P3, #3 & #4 critical P2.
    # The post-reset single failure (#5) is suppressed again.
    priorities = [a[2] for a in notifier.alerts]
    assert priorities == ["P3", "P2", "P2"]
    # Every alert de-duplicates on the VM's alias.
    assert {a[3] for a in notifier.alerts} == {
        "nc-backup-backup-failure/a1a1a1a1-1111-1111-1111-111111111111"
    }


def test_failure_alert_fails_open_when_history_unavailable(tmp_path, monkeypatch):
    """If the history DB is unavailable the streak can't be counted; rather than
    go silent, alert every failure at warning priority (a missed alert is worse
    than an extra one) — even when the warning threshold is above 1."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _threshold_cfg(tmp_path, _failing_stub(tmp_path), warning=5, critical=10)
    notifier = FakeNotifier()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=FakeRecover())
        monkeypatch.setattr(jm, "_job_store", lambda: None)  # history disabled
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    # One failure, threshold is 5 — but with no counter we fail open at warning.
    assert [a[2] for a in notifier.alerts] == ["P3"]


def _verify_cfg_from_backup(tmp_path, backup_stub):
    """Config using a pre-built backup stub + a trivial passing verify stub."""
    verify = tmp_path / "vnbrestore-ok"
    verify.write_text("#!/bin/bash\nexit 0\n")
    verify.chmod(0o755)
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {
                "backup_command": str(backup_stub),
                "restore_command": str(verify),
            }
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"}
                ],
            }
        ],
    )


def test_state_change_lock_is_retried_and_can_succeed(tmp_path, monkeypatch):
    """A backup that hits the state-change lock is retried once after domjobabort;
    the retry (block job cleared) succeeds and the job ends `succeeded`."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # Fails the first run with the lock error, succeeds on the second — keyed on
    # a marker file so the two invocations differ.
    stub = tmp_path / "vnb-lock"
    stub.write_text(
        "#!/bin/bash\n"
        'flag="$(dirname "$0")/tried"\n'
        'if [ ! -e "$flag" ]; then touch "$flag"\n'
        + json_log(
            "Timed out during operation: cannot acquire state change lock", "ERROR"
        )
        + "  exit 1\n"
        "fi\n"
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n'
    )
    stub.chmod(0o755)
    cfg = _verify_cfg_from_backup(tmp_path, stub)
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    # Exactly one recovery ran (the pre-retry domjobabort), and it left the
    # checkpoints intact so an in-place retry keeps its chain.
    assert len(recover.calls) == 1
    assert recover.calls[0]["checkpoints"] is False
    assert not notifier.alerts  # it ultimately succeeded — no failure alert


def test_state_change_lock_retry_that_still_fails_is_classified(tmp_path, monkeypatch):
    """When the lock is still held after the retry, the job fails with the
    actionable classifier hint (not a bare exit code)."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-lock-stuck"
    stub.write_text(
        "#!/bin/bash\n"
        + json_log(
            "Timed out during operation: cannot acquire state change lock", "ERROR"
        )
        + "exit 1\n"
    )
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert "cannot acquire state change lock" not in (job.error or "")  # not raw
    assert "domjobabort" in (job.error or "") and "virsh domjobinfo" in (
        job.error or ""
    )
    # Pre-retry domjobabort (checkpoints=False) + the terminal on-failure recovery.
    assert [c["checkpoints"] for c in recover.calls] == [False, True]
    assert len(notifier.alerts) == 1


def test_qcow2_v2_failure_is_classified_without_retry(tmp_path, monkeypatch):
    """A permanent failure (qcow2 v2) fails with an actionable hint and is NOT
    retried — only the single terminal on-failure recovery runs."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-qcow2v2"
    stub.write_text(
        "#!/bin/bash\n"
        + json_log(
            "internal error: unable to execute QEMU command dirty bitmaps in "
            "qcow2 v2 files",
            "ERROR",
        )
        + "exit 1\n"
    )
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert "qcow3" in (job.error or "") and "copy" in (job.error or "")
    # No retry: exactly the terminal on-failure recovery (checkpoints intact).
    assert [c["checkpoints"] for c in recover.calls] == [True]
    assert len(notifier.alerts) == 1


def test_checkpoint_redefine_failure_is_classified(tmp_path, monkeypatch):
    """A checkpoint whose qcow2 bitmap is missing/broken (e.g. a qcow2 v2 image
    that can't store bitmaps) fails virtnbdbackup's redefine with an actionable
    hint rather than a bare exit code."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-redefine"
    stub.write_text(
        "#!/bin/bash\n"
        + json_log(
            "checkpoint inconsistent: missing or broken bitmap 'virtnbdbackup.0' "
            "for disk 'vda'",
            "ERROR",
        )
        + json_log("Failed to redefine checkpoints.", "ERROR")
        + "exit 1\n"
    )
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert "redefine" in (job.error or "") and "copy" in (job.error or "")


def test_dangling_bitmap_is_cleared_and_retry_succeeds(tmp_path, monkeypatch):
    """A full that fails with 'Bitmap already exists' triggers a chain-abandoning
    recovery (which clears the dangling bitmap) and an in-place retry; the retry
    succeeds and the job ends `succeeded`."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-bitmap"
    stub.write_text(
        "#!/bin/bash\n"
        'flag="$(dirname "$0")/tried-bm"\n'
        'if [ ! -e "$flag" ]; then touch "$flag"\n'
        + json_log(
            "Failed to start backup: [Bitmap already exists: virtnbdbackup.0]", "ERROR"
        )
        + "  exit 1\n"
        "fi\n"
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n'
    )
    stub.chmod(0o755)
    cfg = _verify_cfg_from_backup(tmp_path, stub)
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    # One chain-abandoning recovery (checkpoints=True → clears the dangling
    # bitmap), keeping the fresh chain (no output_dir removal).
    assert len(recover.calls) == 1
    assert recover.calls[0]["checkpoints"] is True
    assert recover.calls[0]["output_dir"] is None
    assert not notifier.alerts


def test_dangling_bitmap_retry_that_still_fails_is_classified(tmp_path, monkeypatch):
    """When the bitmap can't be cleared and the retry still collides, the job
    fails with the actionable hint (not a bare exit code) and does not loop."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-bitmap-stuck"
    stub.write_text(
        "#!/bin/bash\n"
        + json_log(
            "Failed to start backup: [Bitmap already exists: virtnbdbackup.0]", "ERROR"
        )
        + "exit 1\n"
    )
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert "dirty bitmap" in (job.error or "") and "block-dirty-bitmap-remove" in (
        job.error or ""
    )
    # Pre-retry clear (checkpoints=True) + terminal on-failure recovery.
    assert [c["checkpoints"] for c in recover.calls] == [True, True]
    assert len(notifier.alerts) == 1


def test_recovery_withholds_scratch_while_another_job_runs(tmp_path, monkeypatch):
    """The scratch dir is shared and not namespaced per VM: recovering one VM
    must not clear it while another VM's job is still using it."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = tmp_path / "vnb-mixed"
    stub.write_text(
        '#!/bin/bash\ncase "$*" in *a1a1a1a1-1111-1111-1111-111111111111*) echo failing; exit 3;;'
        " *) echo running; sleep 10;; esac\n"
    )
    stub.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": str(stub)},
            "notifications": {"warning_threshold": 1},  # alert on this one failure
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"},
                    {"uuid": "a2a2a2a2-2222-2222-2222-222222222222", "type": "auto"},
                ],
            }
        ],
    )
    recover = FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=recover)
        cluster = cfg.clusters[0]
        slow = await jm.submit_backup(
            cluster, cluster.vms[1], "full"
        )  # a2a2a2a2-2222-2222-2222-222222222222 runs
        while slow.status != "running":
            await asyncio.sleep(0.02)
        fast = await jm.submit_backup(
            cluster, cluster.vms[0], "full"
        )  # a1a1a1a1-1111-1111-1111-111111111111 fails
        await asyncio.wait_for(fast.done.wait(), timeout=15)
        await jm.cancel(slow.id)
        await asyncio.wait_for(slow.done.wait(), timeout=15)
        return fast

    job = asyncio.run(scenario())
    assert job.status == "failed"
    assert len(recover.calls) == 1
    assert (
        recover.calls[0]["scratch_dir"] is None
    )  # a2a2a2a2-2222-2222-2222-222222222222 was still running


def test_sigkill_escalation_runs_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    monkeypatch.setattr(jobs, "_CANCEL_GRACE_SECONDS", 0.3)
    # A stub that traps SIGTERM and keeps running, forcing SIGKILL escalation.
    stub = tmp_path / "vnb-stubborn"
    stub.write_text(
        "#!/bin/bash\ntrap 'echo trapped' TERM\necho running\nwhile true; do sleep 0.1; done\n"
    )
    stub.chmod(0o755)
    cfg = _config(tmp_path, str(stub))
    recover = FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        # Wait for the stub's own output, not just the job status: only then is
        # its SIGTERM trap installed, so the cancel has to escalate.
        while "running" not in job.lines and not job.done.is_set():
            await asyncio.sleep(0.02)
        await jm.cancel(job.id)
        await asyncio.wait_for(job.done.wait(), timeout=15)
        # The escalation's recovery is awaited before the job is torn down, so
        # by `done` it has already run and the per-VM lock is free again.
        assert not jm.is_active("a1a1a1a1-1111-1111-1111-111111111111")
        return job

    job = asyncio.run(scenario())
    assert job.status == "cancelled"
    assert len(recover.calls) == 1  # SIGKILL escalation triggered hypervisor cleanup


def test_timeout_escalation_recovers_only_once(tmp_path, monkeypatch):
    """A job that times out and escalates to SIGKILL recovers once — the kill
    path owns recovery, so the post-run handler must not run it again."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    monkeypatch.setattr(jobs, "_CANCEL_GRACE_SECONDS", 0.3)
    stub = tmp_path / "vnb-stubborn"
    stub.write_text(
        "#!/bin/bash\ntrap 'echo trapped' TERM\necho running\n"
        "while true; do sleep 0.1; done\n"
    )
    stub.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": str(stub), "job_timeout": 0.3},
            "notifications": {"warning_threshold": 1},  # alert on this one failure
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"}
                ],
            }
        ],
    )
    recover, notifier = FakeRecover(), FakeNotifier()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job, jm

    job, jm = asyncio.run(scenario())
    assert job.status == "failed" and "timed out" in (job.error or "")
    assert not jm.is_active("a1a1a1a1-1111-1111-1111-111111111111")
    assert len(recover.calls) == 1  # not double-recovered
    assert len(notifier.alerts) == 1


def _verify_cfg(tmp_path, backup_body, verify_body):
    """Config whose backup + verify (restore_command) are separate stub scripts."""
    backup = tmp_path / "vnb"
    backup.write_text("#!/bin/bash\n" + backup_body)
    backup.chmod(0o755)
    verify = tmp_path / "vnbrestore"
    verify.write_text("#!/bin/bash\n" + verify_body)
    verify.chmod(0o755)
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": str(backup), "restore_command": str(verify)},
            "notifications": {"warning_threshold": 1},  # alert on this one failure
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )


def test_backup_over_qemu_tls_pins_pkipath(tmp_path, monkeypatch):
    """A qemu+tls hypervisor's backup command carries ?pkipath=<qemu-tls dir> on
    --uri (regression: the backup spec must resolve the URI with the fixed dir)."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    backup = tmp_path / "vnb"
    backup.write_text(
        "#!/bin/bash\n"
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.copy.data"\nexit 0\n'
    )
    backup.chmod(0o755)
    verify = tmp_path / "vnbrestore"
    verify.write_text("#!/bin/bash\nexit 0\n")
    verify.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "backup": {"min_free_percent": 0},
            "runner": {"backup_command": str(backup), "restore_command": str(verify)},
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [
                    {"name": "h", "fqdn": "h", "uri": "qemu+tls://root@{fqdn}/system"}
                ],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=FakeNotifier(), recover=FakeRecover())
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    backup_cmds = [c for c in job.commands if c["phase"] == "backup"]
    assert backup_cmds, job.commands
    argv = backup_cmds[0]["argv"]
    uri = argv[argv.index("--uri") + 1]
    from nc_backup.config import qemu_tls_dir

    assert uri == f"qemu+tls://root@h/system?pkipath={qemu_tls_dir()}", uri


def test_job_stays_running_until_verify_finishes(tmp_path, monkeypatch):
    """`succeeded` must not be set until the verify phase completes, so the
    detail view (in-memory) and the list (persisted `running`) stay consistent
    while verify runs."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n',
        # verify: announce it started, then block until the test releases it.
        'd="$(dirname "$0")"; touch "$d/verify-started"\n'
        'while [ ! -e "$d/verify-release" ]; do sleep 0.02; done\nexit 0\n',
    )
    started, release = tmp_path / "verify-started", tmp_path / "verify-release"
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        for _ in range(500):  # wait until the verify phase is actually running
            if started.exists():
                break
            await asyncio.sleep(0.02)
        assert started.exists(), "verify never started"
        # Regression: mid-verify the job must still be `running`, not succeeded.
        assert job.status == "running"
        release.touch()
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded" and not job.verify_failed
    assert [c["phase"] for c in job.commands] == ["backup", "verify"]
    assert not notifier.alerts and not recover.calls


def test_cancel_during_verify_is_cancelled_not_failed(tmp_path, monkeypatch):
    """Cancelling while post-backup verify runs must resolve to `cancelled` — no
    false-failure alert, no hypervisor recovery — and the complete chain is kept."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n',
        # verify: announce it started, then block until killed by the cancel.
        'd="$(dirname "$0")"; touch "$d/verify-started"\n'
        "while true; do sleep 0.05; done\n",
    )
    started = tmp_path / "verify-started"
    notifier, recover = FakeNotifier(), FakeRecover()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=recover)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        for _ in range(500):  # wait until the verify phase is actually running
            if started.exists():
                break
            await asyncio.sleep(0.02)
        assert started.exists(), "verify never started"
        assert await jm.cancel(job.id) is True
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.status == "cancelled" and not job.verify_failed
    assert not notifier.alerts  # no false failure alert
    assert not recover.calls  # no hypervisor recovery
    # The fully-written chain survives the cancel (not treated as partial).
    assert list(
        cfg.repositories.default_repo().dir.glob(f"{job.uuid}/**/vda.full.data")
    )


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
    # Chain kept on disk (cleanup_output is cleared once the chain is complete,
    # so a cancel/crash during verify can't delete it).
    assert list(
        cfg.repositories.default_repo().dir.glob(f"{job.uuid}/**/vda.full.data")
    )  # chain kept


def test_insufficient_free_space_fails_backup(tmp_path, monkeypatch):
    """At start time, a backup that would breach the free-space floor fails
    (before the process runs) and alerts."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # Volume almost full → the default 10% floor cannot be met (reserved is 0
    # here since disk_sizes is stubbed to {} by the autouse fixture).
    monkeypatch.setattr(
        jobs_space.storage,
        "volume_usage",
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
    assert job.chain_intact and not recover.calls
    assert len(notifier.alerts) == 1
    assert not [c for c in job.commands if c["phase"] == "backup"]  # never launched


def test_printonly_estimate_reads_the_json_log_record(tmp_path, monkeypatch):
    """`--printonly` logs the estimate as a JSON record on stderr; anything
    else (plain text, a failed run) yields no estimate."""
    from types import SimpleNamespace

    from conftest import json_record

    jm = JobManager(lambda: _config(tmp_path, "virtnbdbackup"))
    monkeypatch.setattr(jobs_space, "build_backup_argv", lambda spec: ["vnb"])

    def run(stderr, rc=0):
        monkeypatch.setattr(
            jobs_space.subprocess,
            "run",
            lambda argv, **kw: SimpleNamespace(returncode=rc, stdout="", stderr=stderr),
        )
        return jm._printonly_estimate(None)

    record = json_record("Estimated checkpoint backup size: [4096] Bytes")
    assert run(json_record("Version: 2.55") + "\n" + record + "\n") == 4096
    assert run("Estimated checkpoint backup size: [4096] Bytes\n") is None
    assert run(record, rc=1) is None


def test_threshold_skip_marks_job_skipped(tmp_path, monkeypatch):
    """An increment below --threshold: virtnbdbackup logs a skip line and exits
    0. The job is `skipped` (not succeeded), verify does NOT run, no alert."""
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(
        tmp_path,
        json_log(
            "Backup size [10] does not meet required threshold [999], skipping backup."
        )
        + "exit 0\n",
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
    (
        tmp_path
        / "b"
        / "a1a1a1a1-1111-1111-1111-111111111111"
        / "20240101_000000"
        / "20240101_000000"
    ).mkdir(parents=True)

    store = MetricsStore(tmp_path / "m.db")

    async def scenario():
        jm = JobManager(
            lambda: cfg,
            notifier=FakeNotifier(),
            recover=FakeRecover(),
            metrics=lambda: store,
        )
        cluster = cfg.clusters[0]
        job = await jm.submit_verify(cluster, cluster.vms[0])
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert job.kind == "verify" and job.status == "succeeded"
    assert job.level == "20240101_000000/20240101_000000"
    assert [c["phase"] for c in job.commands] == ["verify"]
    # Its summary row feeds the VM page's verify-duration chart.
    s = store.get_summary(job.id)
    assert s["kind"] == "verify" and s["verify_seconds"] is not None


def test_shutdown_records_reason_and_alerts_for_active_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = _verify_cfg(tmp_path, "exec sleep 30\n", "exit 0\n")
    notifier = FakeNotifier()

    async def scenario():
        jm = JobManager(lambda: cfg, notifier=notifier, recover=FakeRecover())
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        async with asyncio.timeout(5):
            while not job.procs:
                await asyncio.sleep(0.01)
            await jm.shutdown()
        row = jm.store.get(job.id)
        assert row["status"] == "cancelled" and "shutdown" in row["error"]
        assert len(notifier.alerts) == 1 and "shutdown" in notifier.alerts[0][1]

    asyncio.run(scenario())
