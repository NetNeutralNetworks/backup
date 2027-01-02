import asyncio
import datetime
import os
import shlex
import socket
from types import SimpleNamespace

import pytest
from conftest import fake_locate, json_log, json_record

from nc_backup.config import AppConfig, Vm, state_dir
from nc_backup.hypervisor import discovery
from nc_backup.jobs.engine import parse_log_record
from nc_backup.jobs.errors import JobError
from nc_backup.jobs.manager import Job, JobManager
from nc_backup.routers.common import sse_events

_UTC = datetime.UTC


def _mgr(tmp_path):
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]}
    )
    return JobManager(lambda: cfg)


# ---- job store lives under the fixed state dir (off the backup volumes) -----


def _repo_cfg(tmp_path):
    return AppConfig(
        repositories={"repositories": [{"name": "p", "dir": str(tmp_path / "repo")}]},
    )


def test_job_db_lives_under_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path / "state"))
    cfg = _repo_cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    assert jm._job_store() is not None
    assert (tmp_path / "state" / "history.db").is_file()
    assert not (tmp_path / "repo" / "state").exists()  # nothing under the repo


def test_job_store_degrades_when_state_dir_unwritable(tmp_path, monkeypatch):
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", "/proc/nc-backup-nope")
    cfg = _repo_cfg(tmp_path)
    jm = JobManager(lambda: cfg)
    assert jm._job_store() is None  # logged + degraded, no crash


@pytest.mark.parametrize("expose,present", [(True, True), (False, False)])
def test_global_event_stream_gates_commands(tmp_path, expose, present):
    """The global /jobs/stream publishes summaries straight from the manager, so
    the expose_commands gate has to hold here and not just on the detail routes."""
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"api": {"expose_commands": expose}},
    )
    jm = JobManager(lambda: cfg)
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="copy",
    )
    job.commands.append({"phase": "backup", "argv": ["virtnbdbackup", "-d", "vm"]})
    queue: asyncio.Queue = asyncio.Queue(maxsize=8)
    jm._events.add(queue)
    jm._emit_event("finished", job)
    assert ("commands" in queue.get_nowait()["job"]) is present


def test_event_stream_unsubscribes_on_close(tmp_path):
    """Closing the stream must drop the queue right there, not at generator GC:
    until it is gone `_publish` keeps feeding a dead client and `_evict_finished`
    refuses to evict the job."""

    async def scenario():
        jm = _mgr(tmp_path)
        job = Job(
            id="j1",
            uuid="11111111-1111-1111-1111-111111111111",
            cluster="c1",
            kind="backup",
            level="copy",
        )
        job.status = "running"
        job.lines.append("hello")  # backlog, so the first pull doesn't block
        stream = jm.event_stream(job)
        assert await anext(stream) == ("line", "hello")
        assert len(job.subscribers) == 1
        await stream.aclose()
        assert job.subscribers == set()

    asyncio.run(scenario())


def test_sse_events_closes_its_source(tmp_path):
    """The route wraps its source in `sse_events`; closing the wrapper has to
    close the source, otherwise the unsubscribe above never runs."""

    async def scenario():
        closed = False

        async def source():
            nonlocal closed
            try:
                yield ("line", "hello")
                yield ("line", "world")
            finally:
                closed = True

        state = SimpleNamespace(config=_repo_cfg(tmp_path))
        stream = sse_events(state, source())
        assert await anext(stream) == {"type": "line", "data": "hello"}
        await stream.aclose()
        assert closed

    asyncio.run(scenario())


def test_resolve_chain_new_period_starts_full(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(
        uuid="11111111-1111-1111-1111-111111111111", type="auto", rotation="0 0 1 * *"
    )
    now = datetime.datetime(2024, 7, 15, 12, 0, tzinfo=_UTC)
    output, level = jm._resolve_chain(
        vm, None, now, last_broken=False, backup_dir=tmp_path / "b"
    )
    assert level == "full"
    assert (
        output
        == tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240715_120000"
    )


def test_resolve_chain_continues_healthy_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(
        uuid="11111111-1111-1111-1111-111111111111", type="auto", rotation="0 0 1 * *"
    )
    chain = (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240701_000000"
    )
    chain.mkdir(parents=True)  # an existing chain in the period
    output, level = jm._resolve_chain(
        vm,
        None,
        datetime.datetime(2024, 7, 16, 0, 0, tzinfo=_UTC),
        last_broken=False,
        backup_dir=tmp_path / "b",
    )
    assert level == "inc"
    assert output == chain


def test_resolve_chain_new_full_for_raw_disks(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(uuid="11111111-1111-1111-1111-111111111111", raw=True)
    chain = tmp_path / "b" / vm.uuid / "20240701_000000" / "20240701_000000"
    chain.mkdir(parents=True)
    now = datetime.datetime(2024, 7, 16, 0, 0, tzinfo=_UTC)
    output, level = jm._resolve_chain(vm, None, now, False, tmp_path / "b", raw=True)
    assert level == "full" and output != chain


@pytest.mark.parametrize(
    "vm", [{"raw": True}, {"raw": False}, {"raw": True, "disks": ["vdb"]}]
)
def test_backup_with_raw_disks_refuses_incrementals(tmp_path, monkeypatch, vm):
    """A raw disk has no dirty bitmap: a backup that includes one is a full or
    a copy. Left out (`raw: false`, or not in `disks`), it doesn't count."""
    monkeypatch.setattr(discovery, "locate", fake_locate)
    disks = [
        discovery.Disk("vda", "file", format="raw"),
        discovery.Disk("vdb", "file", format="qcow2"),
    ]
    monkeypatch.setattr(discovery, "list_disks", lambda *a, **k: disks)

    async def submit(level: str) -> Job:
        cfg = AppConfig(
            repositories={"repositories": [{"name": "d", "dir": str(tmp_path / "b")}]},
            config={"runner": {"backup_command": "true", "restore_command": "true"}},
            clusters=[
                {
                    "name": "c1",
                    "hypervisors": [{"name": "h", "fqdn": "h"}],
                    "vms": [{"uuid": "a1a1a1a1-1111-1111-1111-111111111111", **vm}],
                }
            ],
        )
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], level)
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    if vm == {"raw": True}:
        for level in ("inc", "diff"):
            job = asyncio.run(submit(level))
            assert job.status == "failed" and "full or copy only" in job.error
        return

    full = asyncio.run(submit("full"))
    assert full.status == "succeeded", full.error
    inc = asyncio.run(submit("inc"))
    assert inc.status == "succeeded", inc.error
    assert inc.level == "inc" and inc.output_dir == full.output_dir
    (argv,) = [c["argv"] for c in inc.commands if c["phase"] == "backup"]
    if vm["raw"]:
        assert argv[argv.index("--exclude") + 1] == "vda"
    else:
        assert "--raw" not in argv


def test_resolve_chain_new_full_when_last_broken(tmp_path, monkeypatch):
    jm = _mgr(tmp_path)
    vm = Vm(
        uuid="11111111-1111-1111-1111-111111111111", type="auto", rotation="0 0 1 * *"
    )
    (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240701_000000"
    ).mkdir(parents=True)
    now = datetime.datetime(2024, 7, 16, 8, 0, tzinfo=_UTC)
    output, level = jm._resolve_chain(
        vm, None, now, last_broken=True, backup_dir=tmp_path / "b"
    )
    assert level == "full"
    assert (
        output
        == tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240716_080000"
    )


def test_resolve_chain_manual_full_starts_new_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(
        uuid="11111111-1111-1111-1111-111111111111", type="auto", rotation="0 0 1 * *"
    )
    (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240701_000000"
    ).mkdir(parents=True)
    output, level = jm._resolve_chain(
        vm,
        "full",
        datetime.datetime(2024, 7, 16, 9, 0, tzinfo=_UTC),
        last_broken=False,
        backup_dir=tmp_path / "b",
    )
    assert level == "full"
    assert output.name == "20240716_090000"


def test_resolve_chain_copy_always_new_chain(tmp_path):
    jm = _mgr(tmp_path)
    vm = Vm(
        uuid="11111111-1111-1111-1111-111111111111", type="copy"
    )  # copy has no rotation
    (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240701_000000"
        / "20240701_000000"
    ).mkdir(parents=True)
    output, level = jm._resolve_chain(
        vm,
        None,
        datetime.datetime(2024, 7, 16, 10, 0, tzinfo=_UTC),
        last_broken=False,
        backup_dir=tmp_path / "b",
    )
    assert level == "copy"
    assert output.name == "20240716_100000"


def test_copy_uses_isolated_checkpoint_dir(tmp_path):
    """A copy is standalone (a qcow2-v2 image can't store bitmaps), so it must
    not share the per-VM checkpoint store — else virtnbdbackup would redefine a
    chained VM's stale checkpoint and fail. Copy gets its own per-backup dir; a
    chained level keeps the shared store."""
    from nc_backup.config import Hypervisor

    jm = _mgr(tmp_path)
    hv = Hypervisor(name="h", fqdn="h")
    out = (
        tmp_path
        / "b"
        / "11111111-1111-1111-1111-111111111111"
        / "20240716_100000"
        / "20240716_100000"
    )
    shared = tmp_path / "b" / "11111111-1111-1111-1111-111111111111" / "checkpoints"

    bdir = tmp_path / "b"
    copy_spec = jm._build_spec(
        hv,
        Vm(uuid="11111111-1111-1111-1111-111111111111", type="copy"),
        "dom",
        out,
        "copy",
        20000,
        bdir,
    )
    assert copy_spec.checkpoint_dir == out / "checkpoints"  # isolated, per-backup

    full_spec = jm._build_spec(
        hv,
        Vm(uuid="11111111-1111-1111-1111-111111111111", type="auto"),
        "dom",
        out,
        "full",
        20001,
        bdir,
    )
    assert full_spec.checkpoint_dir == shared  # chained VMs share the store


def _cluster_cfg(tmp_path):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "hv1.example"}],
                "vms": [
                    {"uuid": "11111111-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )


def test_submit_backup_releases_nbd_port_on_failure(tmp_path, monkeypatch):
    """A backup that fails after its nbd port is allocated (here, size
    estimation) must release the port and the uuid reservation — otherwise the
    port leaks for the process lifetime and the VM wedges as busy."""
    monkeypatch.setattr(discovery, "locate", fake_locate)
    cfg = _cluster_cfg(tmp_path)
    jm = JobManager(lambda: cfg)

    async def boom(*a, **k):
        raise RuntimeError("estimation failed")

    monkeypatch.setattr(jm, "_estimate_backup_size", boom)

    async def scenario():
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(scenario())
    assert (job.status, job.error) == ("failed", "failed to start: estimation failed")
    assert jm._used_ports == set()  # allocated port released
    assert jm._active == {}  # uuid reservation freed


def test_submit_returns_before_the_vm_is_found(tmp_path, monkeypatch):
    """A submit only queues. The job looks its VM up itself, a few at a time;
    one still waiting for its turn can be cancelled, and one that can't start
    fails without counting against the chain."""
    import threading

    from nc_backup.jobs import manager as manager_mod

    monkeypatch.setattr(manager_mod, "_MAX_PLANNING", 2)
    release, lock = threading.Event(), threading.Lock()
    looking = {"now": 0, "peak": 0}

    def slow_locate(hypervisors, uuid, *a, **k):
        with lock:
            looking["now"] += 1
            looking["peak"] = max(looking["peak"], looking["now"])
        release.wait(10)
        with lock:
            looking["now"] -= 1
        raise discovery.DomainNotFound(uuid)

    monkeypatch.setattr(discovery, "locate", slow_locate)
    uuids = [f"a1a1a1a1-1111-1111-1111-{i:012d}" for i in range(5)]
    cfg = AppConfig(
        repositories={"repositories": [{"name": "d", "dir": str(tmp_path / "b")}]},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": uuid} for uuid in uuids],
            }
        ],
    )
    cfg.config.notifications.warning_threshold = 1
    alerts = []

    class FakeNotifier:
        enabled = True

        async def alert(self, message, *a, **k):
            alerts.append(message)
            return True

    async def scenario():
        jm = JobManager(
            lambda: cfg, recover=lambda *a, **k: None, notifier=FakeNotifier()
        )
        cluster = cfg.clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, None) for vm in cluster.vms]
        assert [(j.status, j.level, j.planned) for j in jobs] == [
            ("queued", "auto", False)
        ] * 5
        for _ in range(200):
            if looking["now"] == 2:
                break
            await asyncio.sleep(0.01)
        assert await jm.cancel(jobs[-1].id)
        release.set()
        for job in jobs:
            await asyncio.wait_for(job.done.wait(), timeout=15)
        return jm, jobs

    jm, jobs = asyncio.run(scenario())
    assert looking["peak"] == 2
    assert [j.status for j in jobs] == ["failed"] * 4 + ["cancelled"]
    assert jobs[0].error.startswith("failed to start: ")
    assert "not defined on any hypervisor" in jobs[0].error
    assert len(alerts) == 4 and all(any(u in a for a in alerts) for u in uuids[:4])
    assert all(j.chain_intact for j in jobs)
    assert not jm._last_job_broken(uuids[0]) and jm._active == {}


def test_queued_backups_are_taken_up_after_a_restart(tmp_path, monkeypatch):
    """A backup a previous process left queued runs under its id, at the level
    it was asked for. A queued restore, and a backup whose VM is gone, end as
    interrupted."""
    from nc_backup.store import JobStore

    monkeypatch.setattr(discovery, "locate", fake_locate)
    cfg = _cluster_cfg(tmp_path)
    uuid = cfg.clusters[0].vms[0].uuid
    store = JobStore(state_dir() / "history.db")
    for job_id, vm, kind, level in (
        ("backup000001", uuid, "backup", "full"),
        ("backup000002", "99999999-9999-9999-9999-999999999999", "backup", None),
        ("restore00001", uuid, "restore", None),
    ):
        store.upsert(
            {
                "id": job_id,
                "uuid": vm,
                "cluster": "c1",
                "kind": kind,
                "level": level or "auto",
                "requested_level": level,
                "status": "queued",
                "created_at": "2026-12-01T00:00:00+00:00",
                "requested_by": "alice",
                "commands": "[]",
            }
        )
    seen = {}

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)

        async def plan(job, cluster, vm, level, skip_reason):
            seen.update(id=job.id, level=level, by=job.requested_by)
            raise JobError("stop here")

        monkeypatch.setattr(jm, "_plan_backup", plan)
        await jm.resume_queued(lambda: cfg)
        (job,) = jm._jobs.values()
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return jm, job

    jm, job = asyncio.run(scenario())
    assert seen == {"id": "backup000001", "level": "full", "by": "alice"}
    assert job.created_at == "2026-12-01T00:00:00+00:00"
    rows = {row["id"]: row for row in jm.history()}
    assert rows["backup000001"]["status"] == "failed"
    assert rows["backup000002"]["status"] == "interrupted"
    assert (
        rows["backup000002"]["error"] == "not resumed: the VM is no longer configured"
    )
    assert rows["restore00001"]["status"] == "interrupted"


# ---- NBD port selection -----------------------------------------------------


def _port_cfg(tmp_path, first, last):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"system": {"nbd_port_first": first, "nbd_port_last": last}},
    )


def _port_job(port):
    return Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="copy",
        nbd_port=port,
    )


def test_alloc_port_honours_configured_range_and_exhausts(tmp_path):
    """The pool is bounded by config, and exhaustion is a clear failure rather
    than an unbounded walk into whatever ports happen to be next."""
    jm = JobManager(lambda: _port_cfg(tmp_path, 30500, 30501))
    assert [jm._alloc_port(), jm._alloc_port()] == [30500, 30501]
    with pytest.raises(JobError, match="no free NBD port in 30500-30501"):
        jm._alloc_port()


def test_reserve_free_port_skips_a_port_with_a_listener(tmp_path):
    """A port already listening on the hypervisor must be skipped. Uses a real
    listener, so the connect probe itself is under test."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy = listener.getsockname()[1]
        jm = JobManager(lambda: _port_cfg(tmp_path, busy, busy + 8))
        port = asyncio.run(jm._reserve_free_port("127.0.0.1"))
        assert busy < port <= busy + 8
        # The occupied candidate is not left claimed, so it can be retried later.
        assert jm._used_ports == {port}


def test_reserve_free_port_raises_when_every_port_is_taken(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy = listener.getsockname()[1]
        jm = JobManager(lambda: _port_cfg(tmp_path, busy, busy))
        with pytest.raises(JobError, match="already listening on 127.0.0.1"):
            asyncio.run(jm._reserve_free_port("127.0.0.1"))
        assert jm._used_ports == set()


def test_rebind_nbd_port_moves_the_job_off_a_busy_port(tmp_path):
    """The reserved port is settled just before launch: a listener that appeared
    while the job was queued moves it to a free port and rewrites every argv."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy = listener.getsockname()[1]
        jm = JobManager(lambda: _port_cfg(tmp_path, busy, busy + 8))
        job = _port_job(busy)
        jm._used_ports.add(busy)
        argvs = [
            ["virtnbdbackup", "--nbd-port", str(busy), "-d", "vda"],
            ["virtnbdbackup", "--nbd-port", str(busy), "-d", "vdb"],
        ]
        out = asyncio.run(jm._rebind_nbd_port(job, argvs, "127.0.0.1", None))

    assert busy < job.nbd_port <= busy + 8
    assert jm._used_ports == {job.nbd_port}  # the stale reservation is released
    assert [a[a.index("--nbd-port") + 1] for a in out] == [str(job.nbd_port)] * 2
    assert [a[-1] for a in out] == ["vda", "vdb"]  # the rest is untouched
    assert any(f"NBD port {busy} in use" in line for line in job.lines)


def test_rebind_nbd_port_keeps_a_free_port(tmp_path):
    """Nothing listening → the job keeps its port and its argv verbatim."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]  # bound but never listening → refused
    jm = JobManager(lambda: _port_cfg(tmp_path, free, free + 1))
    job = _port_job(free)
    jm._used_ports.add(free)
    argv = ["virtnbdbackup", "--nbd-port", str(free)]
    assert asyncio.run(jm._rebind_nbd_port(job, [argv], "127.0.0.1", None)) == [argv]
    assert job.nbd_port == free
    assert jm._used_ports == {free}


def test_rebind_nbd_port_is_a_noop_without_a_host(tmp_path):
    """A local qemu:///system backup has no nbd_ip — it uses a unix socket, so
    there is no TCP port to contend for and nothing to probe."""
    jm = JobManager(lambda: _port_cfg(tmp_path, 30500, 30501))
    job = _port_job(30500)
    argv = ["virtnbdbackup", "--nbd-port", "30500"]
    for host in ("", None):
        assert asyncio.run(jm._rebind_nbd_port(job, [argv], host, None)) == [argv]
    assert job.nbd_port == 30500


def test_unreachable_host_counts_as_free(tmp_path):
    """A port that neither accepts nor refuses (filtered, or an unresolvable
    host) must count as free — assuming busy would walk the whole range and fail
    with a misleading reason instead of letting the run report the real problem."""
    jm = JobManager(lambda: _port_cfg(tmp_path, 30500, 30501))
    job = _port_job(30500)
    argv = ["virtnbdbackup", "--nbd-port", "30500"]
    out = asyncio.run(jm._rebind_nbd_port(job, [argv], "no-such-host.invalid", None))
    assert out == [argv] and job.nbd_port == 30500


def test_port_in_use_classified_ahead_of_the_apparmor_hint(tmp_path):
    """libvirt reports a busy TCP port through the same "Failed to bind socket"
    wording as the apparmor denial — the port case must win, and be remediable."""
    jm = _mgr(tmp_path)
    job = _port_job(20000)
    message = "Failed to bind socket to 10.0.0.1:20000: Address already in use"
    jm._note_output(job, message, parse_log_record(json_record(message, "ERROR")))
    failure = job.failure
    assert failure is not None
    assert failure.name == "nbd-port-in-use"
    assert failure.remediation == "reallocate-port-retry"


def test_lost_nbd_connection_is_classified(tmp_path):
    """libnbd's errors once the kernel drops the connection: plain and TLS."""
    jm = _mgr(tmp_path)
    for error in (
        "nbd_pread: recv: Connection timed out (ETIMEDOUT)",
        "nbd_pread: gnutls_record_recv: Error in the pull function.",
    ):
        job = _port_job(20000)
        message = f"Disk backup failed: [{error}]"
        jm._note_output(job, message, parse_log_record(json_record(message, "ERROR")))
        assert job.failure is not None and job.failure.name == "nbd-connection-lost"
        assert job.failure.remediation is None
    # the tools' own connection retries are not a failure
    job = _port_job(20000)
    message = (
        "Waiting for NBD Server connection, Retry: 0 [Unable to connect nbd "
        "server: nbd_connect_uri: connect: Connection timed out (ETIMEDOUT)]"
    )
    jm._note_output(job, message, parse_log_record(json_record(message, "INFO")))
    assert job.failure is None


def test_exec_phase_reads_json_log_records(tmp_path):
    """The tools log one JSON record per line (`--json`). Records become log
    lines in the tools' plain layout; progress bars and other plain text still
    stream as before; the skip record and failure signatures are noted."""
    stub = tmp_path / "vnb"
    stub.write_text(
        "#!/bin/bash\n"
        + json_log(
            "Backup size [1] does not meet required threshold [9], skipping backup."
        )
        + "printf 'saving disk vda:  50%%|OO  | 1/2\\r' >&2\n"
        + "echo "
        + shlex.quote(
            json_record(
                "Failed to start backup",
                "ERROR",
                exception="Traceback (most recent call last):\n"
                "libvirt.libvirtError: cannot acquire state change lock",
            )
        )
        + " >&2\n"
        "echo 'plain text from outside the logger' >&2\n"
        'echo \'{"not": "a log record"}\' >&2\n'
    )
    stub.chmod(0o755)
    jm = _mgr(tmp_path)
    job = _port_job(20000)
    job.status = "running"

    rc, timed_out = asyncio.run(jm._exec_phase(job, [str(stub)], "backup", None))
    assert (rc, timed_out) == (0, False)
    assert job.lines == [
        "[2026-01-01 00:00:00] INFO virtnbdbackup - main [main]: Backup size [1] "
        "does not meet required threshold [9], skipping backup.",
        "[2026-01-01 00:00:00] ERROR virtnbdbackup - main [main]: Failed to start "
        "backup",
        "Traceback (most recent call last):",
        "libvirt.libvirtError: cannot acquire state change lock",
        "plain text from outside the logger",
        '{"not": "a log record"}',
    ]
    assert job.progress == "saving disk vda:  50%|OO  | 1/2"
    assert job.threshold_skipped
    assert job.failure is not None and job.failure.name == "state-change-lock"


def test_skip_needs_a_log_record_but_failures_match_plain_text_too(tmp_path):
    jm = _mgr(tmp_path)
    job = _port_job(20000)
    jm._note_output(job, "skipping backup.", None)  # plain text: not the tool's log
    assert not job.threshold_skipped
    jm._note_output(job, "libvirtError: cannot acquire state change lock", None)
    assert job.failure is not None and job.failure.name == "state-change-lock"
    # The newest signature wins (a retry's failure replaces the first attempt's).
    jm._note_output(job, "Bitmap already exists: virtnbdbackup.0", None)
    assert job.failure.name == "dangling-bitmap"


def test_exec_phase_does_not_launch_when_already_cancelling(tmp_path):
    """A cancel landing after the worker slot is acquired but before the phase
    launches must prevent the process from starting at all."""
    from nc_backup.jobs.manager import Job

    jm = _mgr(tmp_path)
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="copy",
    )
    job.status = "cancelling"

    async def scenario():
        return await jm._exec_phase(job, ["/bin/true"], "backup", None)

    rc, timed_out = asyncio.run(scenario())
    assert (rc, timed_out) == (-1, False)
    assert not job.procs  # never launched
    assert job.commands == []  # and not even recorded as a run command


def test_cancel_unsticks_job_parked_on_worker_slot(tmp_path):
    """A job cancelled while still queued (parked on the worker semaphore, no
    process to signal) must resolve to `cancelled` promptly instead of hanging
    until a slot frees."""
    from nc_backup.jobs.manager import Job

    cfg = AppConfig(
        config={"system": {"max_workers": 1}},
        repositories={"repositories": [{"name": "p", "dir": str(tmp_path / "repo")}]},
    )
    jm = JobManager(lambda: cfg)
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c1",
        kind="backup",
        level="copy",
    )
    jm._jobs[job.id] = job

    async def scenario():
        await jm._sem.__aenter__()  # exhaust the single worker slot
        job.run_task = asyncio.create_task(jm._run(job, ["/bin/true"], [], "backup"))
        for _ in range(50):  # let it reach and park on the semaphore
            await asyncio.sleep(0)
        assert job.status == "queued" and not job.procs  # genuinely parked
        result = await jm.cancel(job.id)
        # The task must finish on its own — the single slot is never released,
        # so anything relying on a freed slot would still be parked here. No
        # wait_for (its timeout would cancel the task itself); assert INSIDE the
        # coroutine, before asyncio.run's shutdown cancels leftovers — either
        # would mask the bug.
        for _ in range(200):
            if job.run_task.done():
                break
            await asyncio.sleep(0.005)
        assert result is True
        assert job.run_task.done(), "cancel left the job parked on the worker slot"
        assert job.status == "cancelled"
        assert not job.procs  # never launched

    asyncio.run(scenario())


def test_a_job_is_cancelled_before_it_is_planned(tmp_path, monkeypatch):
    """A queued job still asking the hypervisor, or waiting its turn to, is
    cancelled at once: nothing runs, and its VM takes the next job."""
    import threading

    asked, release = threading.Event(), threading.Event()

    def slow_locate(*args, **kwargs):
        asked.set()
        release.wait(10)
        return fake_locate(*args, **kwargs)

    monkeypatch.setattr(discovery, "locate", slow_locate)
    stub = tmp_path / "vnb"
    stub.write_text(f"#!/bin/bash\ntouch {tmp_path}/ran\n")
    stub.chmod(0o755)
    vms = [{"uuid": f"a1a1a1a1-1111-1111-1111-11111111111{i}"} for i in (1, 2)]
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r", "dir": str(tmp_path / "b")}]},
        config={"runner": {"backup_command": str(stub)}},
        clusters=[
            {"name": "c1", "hypervisors": [{"name": "h", "fqdn": "h"}], "vms": vms}
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]
        first = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        second = await jm.submit_backup(cluster, cluster.vms[1], "copy")
        await asyncio.to_thread(asked.wait, 10)  # the first is asking the host
        assert (first.status, second.status) == ("queued", "queued")
        assert await jm.cancel(second.id) and await jm.cancel(first.id)
        await asyncio.wait_for(first.done.wait(), 5)
        await asyncio.wait_for(second.done.wait(), 5)
        release.set()
        return jm, first, second

    jm, first, second = asyncio.run(scenario())
    assert (first.status, second.status) == ("cancelled", "cancelled")
    assert jm._active == {} and not (tmp_path / "ran").exists()


def test_global_events_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "locate", fake_locate)
    stub = tmp_path / "vnb"
    stub.write_text("#!/bin/bash\necho hi\nexit 0\n")
    stub.chmod(0o755)
    verify_stub = tmp_path / "vnbrestore"
    verify_stub.write_text("#!/bin/bash\nexit 0\n")  # silent post-backup verify
    verify_stub.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": str(stub), "restore_command": str(verify_stub)}
        },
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
        jm = JobManager(lambda: cfg)
        seen: list[str] = []

        async def collect():
            async for event in jm.events():
                seen.append(event["type"])
                if event["type"] == "job.finished":
                    return

        task = asyncio.create_task(collect())
        while not jm._events:  # wait for the subscriber to register
            await asyncio.sleep(0)
        cluster = cfg.clusters[0]
        await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(task, timeout=15)
        return seen

    seen = asyncio.run(scenario())
    assert seen == ["job.queued", "job.planned", "job.started", "job.finished"]


def test_check_free_space_refuses_when_reservations_breach_floor(tmp_path, monkeypatch):
    import nc_backup.jobs.space as jobs_space
    from nc_backup.jobs.manager import Job, JobError

    jm = _mgr(tmp_path)  # min_free_percent defaults to 10
    monkeypatch.setattr(
        jobs_space.storage,
        "volume_usage",
        lambda d: {"total_bytes": 1000, "used_bytes": 800, "free_bytes": 200},
    )
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c",
        kind="backup",
        level="full",
        repository="r",
        repository_dir=tmp_path / "b",
    )
    # 250 B reserved (this job + one other, same repo) vs a 100 B floor.
    jm._reservations = {"j1": ("r", 100), "other": ("r", 150)}
    with pytest.raises(JobError, match="insufficient free space"):
        jm._check_free_space(job)


def test_check_free_space_ignores_other_repositories(tmp_path, monkeypatch):
    import nc_backup.jobs.space as jobs_space
    from nc_backup.jobs.manager import Job

    jm = _mgr(tmp_path)
    monkeypatch.setattr(
        jobs_space.storage,
        "volume_usage",
        lambda d: {"total_bytes": 1000, "used_bytes": 800, "free_bytes": 200},
    )
    job = Job(
        id="j1",
        uuid="11111111-1111-1111-1111-111111111111",
        cluster="c",
        kind="backup",
        level="full",
        repository="r",
        repository_dir=tmp_path / "b",
    )
    # A huge reservation on a DIFFERENT repo must not count against this one.
    jm._reservations = {"j1": ("r", 50), "other": ("archive", 10**12)}
    jm._check_free_space(job)  # 200 - 50 = 150 >= 100 → no raise


def test_check_free_space_disabled_when_zero_percent(tmp_path, monkeypatch):
    import nc_backup.jobs.space as jobs_space
    from nc_backup.jobs.manager import Job

    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"backup": {"min_free_percent": 0}},
    )
    jm = JobManager(lambda: cfg)

    def boom(d):  # must not even be consulted when disabled
        raise AssertionError("volume_usage should not be called")

    monkeypatch.setattr(jobs_space.storage, "volume_usage", boom)
    jm._reservations = {"x": ("r", 10**12)}
    jm._check_free_space(
        Job(
            id="j",
            uuid="00000000-0000-0000-0000-000000000000",
            cluster="c",
            kind="backup",
            level="full",
            repository="r",
            repository_dir=tmp_path / "b",
        )
    )


def test_unwritable_backup_dir_fails_job_with_reason(tmp_path, monkeypatch):
    """A workspace it cannot create → a `failed` job carrying the reason, not a
    task that dies silently leaving the job frozen at `queued` (and the VM
    locked forever)."""
    if os.geteuid() == 0:
        pytest.skip("filesystem permission bits don't apply to root")

    monkeypatch.setattr(discovery, "locate", fake_locate)

    backup_dir = tmp_path / "b"
    backup_dir.mkdir()
    # The VM's own subtree can't be created (r-x, no write), so writing the
    # backup output dir under it raises PermissionError.
    vm_dir = backup_dir / "a1a1a1a1-1111-1111-1111-111111111111"
    vm_dir.mkdir()
    vm_dir.chmod(0o500)

    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(backup_dir)}]},
        config={"runner": {"backup_command": "true"}},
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
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job, jm

    try:
        job, jm = asyncio.run(scenario())
        assert job.status == "failed"
        assert job.error and "Permission denied" in job.error  # says why
        assert "a1a1a1a1-1111-1111-1111-111111111111" in job.error  # and where
        assert not jm.is_active(
            "a1a1a1a1-1111-1111-1111-111111111111"
        )  # per-VM lock was released
    finally:
        vm_dir.chmod(0o700)  # let pytest clean up the tmp tree


def test_successful_full_writes_compression_marker(tmp_path, monkeypatch):
    """A successful base backup records its compression in the chain's marker."""
    monkeypatch.setattr(discovery, "locate", fake_locate)
    ok = tmp_path / "ok"  # stands in for both virtnbdbackup and the verify pass
    ok.write_text("#!/bin/bash\necho done\nexit 0\n")
    ok.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": str(ok), "restore_command": str(ok)}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "compress": True,
                        "compress_level": 5,
                        "compress_chunk_size": 4194304,
                    }
                ],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    from nc_backup.repository import catalog

    job = asyncio.run(scenario())
    assert job.status == "succeeded", job.error
    assert job.summary()["engine"] == "virtnbd"
    assert catalog.read_chain_meta(job.output_dir)["compress"] is True
    assert catalog.read_chain_meta(job.output_dir)["compress_level"] == 5
    assert catalog.read_chain_meta(job.output_dir)["compress_chunk_size"] == 4194304
    argv = job.commands[0]["argv"]
    assert argv[argv.index("--chunk-size") + 1] == "4194304"


def test_vm_verify_disabled_skips_post_backup_verify(tmp_path, monkeypatch):
    """`verify: false` on a VM skips the post-backup verify phase: the job
    succeeds on the backup alone even when a verify run would have failed."""
    monkeypatch.setattr(discovery, "locate", fake_locate)
    ok = tmp_path / "ok"
    ok.write_text("#!/bin/bash\necho done\nexit 0\n")
    ok.chmod(0o755)
    fail = tmp_path / "fail"  # would fail the job if verify ran
    fail.write_text("#!/bin/bash\nexit 1\n")
    fail.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": str(ok), "restore_command": str(fail)}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "verify": False,
                    }
                ],
            }
        ],
    )

    async def scenario():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return jm, job

    jm, job = asyncio.run(scenario())
    assert job.status == "succeeded", job.error
    assert job.verify_failed is False
    assert all(c["phase"] != "verify" for c in job.commands)
    # nc-backup's own lines are in the stored log, not only the live stream.
    stored = jm._log_path(job.uuid, job.id).read_text()
    assert "post-backup verify disabled for this VM; skipping" in stored


def test_successful_backup_records_vm_meta(tmp_path, monkeypatch):
    """A successful backup refreshes {uuid}/meta.json with the VM's last-known
    identity (deleted_at=None), so it survives config removal and DB loss, and a
    rename is reflected on the next run."""
    monkeypatch.setattr(discovery, "locate", fake_locate)
    ok = tmp_path / "ok"  # stands in for virtnbdbackup and the verify pass
    ok.write_text("#!/bin/bash\necho done\nexit 0\n")
    ok.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": str(ok), "restore_command": str(ok)}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "name": "web-01",
                        "type": "copy",
                        "raw": True,
                    }
                ],
            }
        ],
    )

    from nc_backup.repository import catalog

    async def run_one():
        jm = JobManager(lambda: cfg, recover=lambda *a, **k: None)
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], "copy")
        await asyncio.wait_for(job.done.wait(), timeout=15)
        return job

    job = asyncio.run(run_one())
    assert job.status == "succeeded", job.error
    meta = catalog.read_meta(job.repository_dir, "a1a1a1a1-1111-1111-1111-111111111111")
    assert meta["name"] == "web-01" and meta["cluster"] == "c1"
    assert meta["raw"] is True and meta["deleted_at"] is None

    cfg.clusters[0].vms[0].name = "web-01-renamed"
    job2 = asyncio.run(run_one())
    assert job2.status == "succeeded", job2.error
    assert (
        catalog.read_meta(job2.repository_dir, "a1a1a1a1-1111-1111-1111-111111111111")[
            "name"
        ]
        == "web-01-renamed"
    )


def test_ssh_credentials_auto_resolve_for_remote_uris(tmp_path):
    from nc_backup.config import qemu_ssh_dir

    ssh = qemu_ssh_dir()
    ssh.mkdir(parents=True)
    (ssh / "id_ed25519").write_text("k")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
    )
    jm = JobManager(lambda: cfg)
    key = str(ssh / "id_ed25519")
    # Remote transports (+ssh / +tls): user from URI userinfo, discovered key.
    assert jm._ssh_credentials("qemu+ssh://root@h/system") == ("root", key)
    assert jm._ssh_credentials("qemu+tls://admin@h/system") == ("admin", key)
    # +tls without userinfo → no ssh user, key still resolved.
    assert jm._ssh_credentials("qemu+tls://h/system") == (None, key)
    # Local URI → no ssh at all.
    assert jm._ssh_credentials("qemu:///system") == (None, None)


def test_ssh_credentials_no_key_when_none_in_qemu_ssh(tmp_path):
    from nc_backup.config import qemu_ssh_dir

    qemu_ssh_dir().mkdir(parents=True)  # empty — no id_* key
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
    )
    jm = JobManager(lambda: cfg)
    # User still comes from the URI; only the key is absent.
    assert jm._ssh_credentials("qemu+ssh://root@h/system") == ("root", None)


# ---- output segmentation (progress-bar carriage returns) --------------------


async def _collect_output(data: bytes):
    from nc_backup.jobs.engine import iter_output

    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return [seg async for seg in iter_output(reader)]


def test_iter_output_splits_cr_and_lf():
    # tqdm redraws with \r; real log lines end with \n. \r\n is one line.
    data = b"bar 1%\rbar 50%\rbar 100%\nINFO done\r\nnext\n"
    segs = asyncio.run(_collect_output(data))
    assert segs == [
        ("bar 1%", "\r"),  # redraw
        ("bar 50%", "\r"),  # redraw
        ("bar 100%", "\n"),  # tqdm's final frame ends with \n → committed
        ("INFO done", "\n"),  # \r\n collapses to one committed line
        ("next", "\n"),
    ]


def test_iter_output_holds_trailing_cr_across_chunks():
    from nc_backup.jobs.engine import iter_output

    async def scenario():
        reader = asyncio.StreamReader()
        segs = []
        gen = iter_output(reader)
        reader.feed_data(b"bar 100%\r")  # lone trailing \r — could be \r\n
        reader.feed_data(b"\nINFO next\n")  # ...the \n arrives next chunk
        reader.feed_eof()
        async for seg in gen:
            segs.append(seg)
        return segs

    # The \r\n split across reads must still collapse to a single committed line.
    assert asyncio.run(scenario()) == [("bar 100%", "\n"), ("INFO next", "\n")]


def test_iter_output_flushes_unterminated_tail():
    assert asyncio.run(_collect_output(b"no newline at eof")) == [
        ("no newline at eof", "\n")
    ]


def test_ansi_escapes_stripped_from_output():
    # tqdm multi-bar emits cursor moves (ESC[A); they must
    # be stripped so captured lines aren't littered with literal "[A".
    from nc_backup.jobs.engine import ANSI_RE

    assert ANSI_RE.sub("", "\x1b[Asaving disk vdb: 50%\x1b[A") == "saving disk vdb: 50%"
    assert ANSI_RE.sub("", "\x1b[2K\x1b[0m done") == " done"
    assert ANSI_RE.sub("", "plain line") == "plain line"  # untouched
    assert ANSI_RE.sub("", "\x1b[A") == ""  # escape-only frame


def test_shutdown_preserves_queued_backup(tmp_path, monkeypatch):
    cfg = _cluster_cfg(tmp_path)
    cluster = cfg.clusters[0]
    jm = JobManager(lambda: cfg)

    async def scenario():
        started = asyncio.Event()

        async def plan(*args):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(jm, "_plan_backup", plan)
        job = await jm.submit_backup(cluster, cluster.vms[0], "full")
        await started.wait()
        await jm.shutdown()
        assert [row["id"] for row in jm.store.queued_backups()] == [job.id]
        assert not jm.is_active(job.uuid)
        assert not jm._used_ports and not jm._reservations

    asyncio.run(scenario())


def test_verify_releases_vm_when_persistence_fails(tmp_path, monkeypatch):
    cfg = _cluster_cfg(tmp_path)
    cluster = cfg.clusters[0]
    vm = cluster.vms[0]
    chain = tmp_path / "b" / vm.uuid / "r" / "c"
    chain.mkdir(parents=True)
    (chain / "vda.full.data").touch()
    jm = JobManager(lambda: cfg)

    async def fail(job):
        raise OSError("history full")

    monkeypatch.setattr(jm, "_persist_job", fail)
    with pytest.raises(OSError, match="history full"):
        asyncio.run(jm.submit_verify(cluster, vm))
    assert not jm.is_active(vm.uuid) and not jm._jobs


def test_catalog_write_excludes_submits_and_releases_after_error(tmp_path):
    from nc_backup.jobs.errors import JobConflict

    cfg = _cluster_cfg(tmp_path)
    cluster = cfg.clusters[0]
    vm = cluster.vms[0]
    jm = JobManager(lambda: cfg)
    with pytest.raises(JobConflict), jm.catalog_write(vm.uuid):
        asyncio.run(jm.submit_backup(cluster, vm, None))
    assert not jm.is_active(vm.uuid)


def test_port_claim_released_on_cancelled_probe(tmp_path, monkeypatch):
    jm = _mgr(tmp_path)

    async def scenario():
        probing = asyncio.Event()

        async def probe(*args):
            probing.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(jm, "_nbd_port_free", probe)
        task = asyncio.create_task(jm._reserve_free_port("host"))
        await probing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not jm._used_ports

    asyncio.run(scenario())


def test_log_error_reaps_subprocess_and_masks_runner_password(tmp_path, caplog):
    import sys

    jm = _mgr(tmp_path)
    job = _port_job(None)

    class FullLog:
        def write(self, line):
            raise OSError("disk full")

    cmd = [
        sys.executable,
        "-c",
        'import time; print("ready", flush=True); time.sleep(10)',
        "--password",
        "private-value",
    ]
    with caplog.at_level("INFO"), pytest.raises(OSError, match="disk full"):
        asyncio.run(jm._exec_phase(job, cmd, "backup", FullLog()))
    assert job.procs[0].returncode is not None
    assert "--password ***" in caplog.text and "private-value" not in caplog.text


def test_cancel_signals_even_with_broken_history(tmp_path, monkeypatch):
    jm = _mgr(tmp_path)
    job = _port_job(None)
    job.status = "running"
    jm._jobs[job.id] = job

    async def fail(job):
        raise OSError("disk full")

    monkeypatch.setattr(jm, "_persist_job", fail)

    async def scenario():
        proc = await asyncio.create_subprocess_exec(
            "/bin/sleep", "10", start_new_session=True
        )
        job.procs.append(proc)
        try:
            assert await jm.cancel(job.id)
            assert await asyncio.wait_for(proc.wait(), 2) < 0
            await job.kill_task
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    asyncio.run(scenario())


def test_corrupt_history_prevents_api_startup(tmp_path):
    from nc_backup.api import create_api_app

    db = state_dir() / "history.db"
    db.write_bytes(b"corrupt")
    app = create_api_app(_cluster_cfg(tmp_path))

    async def scenario():
        async with app.router.lifespan_context(app):
            pytest.fail("API started without durable history")

    with pytest.raises(RuntimeError, match="history database unavailable"):
        asyncio.run(scenario())
    assert db.read_bytes() == b"corrupt"


def test_corrupt_metrics_does_not_block_jobs(tmp_path):
    from nc_backup.api import create_api_app

    (state_dir() / "metrics.db").write_bytes(b"corrupt")
    app = create_api_app(_cluster_cfg(tmp_path))

    async def scenario():
        async with app.router.lifespan_context(app):
            jm = app.state.jobs
            assert jm.store is not None and app.state.metrics() is None
            job = _port_job(None)
            job.kind = "verify"
            await jm._run(job, ["/bin/true"], [], "verify")
            assert job.status == "succeeded" and job.done.is_set()

    asyncio.run(scenario())
    assert (state_dir() / "metrics.db").read_bytes() == b"corrupt"


def test_failed_launch_stops_resource_sampling(tmp_path):
    from nc_backup.metrics.store import MetricsStore

    cfg = _cluster_cfg(tmp_path)
    store = MetricsStore(tmp_path / "samples.db")
    jm = JobManager(lambda: cfg, metrics=lambda: store)

    async def scenario():
        job = _port_job(None)
        job.kind = "verify"
        await jm._run(job, [str(tmp_path / "missing-command")], [], "verify")
        assert job.status == "failed" and job.done.is_set()
        assert not any(
            t.get_name().startswith("resource-") for t in asyncio.all_tasks()
        )

    asyncio.run(scenario())


def test_raising_worker_limit_wakes_jobs_after_sync_construction(tmp_path):
    cfg = _cluster_cfg(tmp_path)
    cfg.config.system.max_workers = 1
    jm = JobManager(lambda: cfg)

    async def scenario():
        job = _port_job(None)
        job.kind = "verify"
        async with jm._sem:
            task = asyncio.create_task(jm._run(job, ["/bin/true"], [], "verify"))
            await asyncio.sleep(0)
            assert jm._sem._waiting
            cfg.config.system.max_workers = 2
            await asyncio.to_thread(jm.limits_changed)
            await asyncio.wait_for(task, 3)
            assert job.status == "succeeded"

    asyncio.run(scenario())


def test_shutdown_bounds_wait_for_unresponsive_process(tmp_path, monkeypatch):
    from nc_backup.jobs import manager

    jm = _mgr(tmp_path)
    job = _port_job(30500)
    job.kind = "verify"
    jm._jobs[job.id] = job
    jm._claim_vm(job.uuid, job.id)
    jm._used_ports.add(job.nbd_port)

    async def blocked():
        await asyncio.Event().wait()

    async def launch(*args, **kwargs):
        return SimpleNamespace(
            returncode=None, wait=blocked, stdout=asyncio.StreamReader()
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(manager, "_KILL_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(manager, "_CANCEL_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(jm, "_signal", lambda *a: None)

    async def scenario():
        job.run_task = asyncio.create_task(jm._run(job, ["verify"], [], "verify"))
        async with asyncio.timeout(2):
            while not job.procs:
                await asyncio.sleep(0.01)
            await jm.shutdown()
        assert job.done.is_set() and job.status == "failed"
        assert "SIGKILL" in job.error
        assert jm.is_active(job.uuid) and job.nbd_port in jm._used_ports

    asyncio.run(scenario())
