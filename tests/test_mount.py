"""MountManager unit tests.

The mapping/mounting syscalls (virtnbdmap, lsblk, mount) are never exercised
here — those need real block devices and privileges. Instead we test the pure
logic around them: the path-containment guard, the NBD device pool, the
refuse-while-active / validation gates before any subprocess runs, and the
best-effort teardown. `_map_and_mount` and `_run` are stubbed where a test needs
to reach past them.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import json_record

from nc_backup.config import AppConfig
from nc_backup.repository import mount
from nc_backup.repository.mount import (
    MountConflict,
    MountError,
    MountManager,
    MountNotFound,
    MountSession,
    _Filesystem,
)


class FakeJobs:
    def __init__(self, active: bool = False) -> None:
        self._active = active
        self.rows: list[dict] = []  # persisted history rows
        self.logs: dict[str, str] = {}  # job_id -> on-disk log text

    def is_active(self, uuid: str) -> bool:
        return self._active

    async def persist_row(self, snapshot) -> None:
        self.rows.append(snapshot())

    async def persist_log(self, uuid: str, job_id: str, text: str) -> None:
        self.logs[job_id] = text


def make_manager(tmp_path, jobs=None, metrics=None, **system):
    cfg = AppConfig(config={"system": {"mount_dir": str(tmp_path / "mnt"), **system}})
    return MountManager(lambda: cfg, jobs or FakeJobs(), metrics=metrics)


def open_and_wait(mgr, *args, **kwargs):
    """open() returns immediately and maps in a background task; drive both
    and return the final summary. Validation errors raise from open()."""

    async def go():
        summary = await mgr.open(*args, **kwargs)
        task = mgr._sessions[summary["id"]].open_task
        if task is not None:
            await task
        return mgr._sessions[summary["id"]].summary()

    return asyncio.run(go())


def make_session(tmp_path, *, index=8, mount_id="abc"):
    root = tmp_path / "mnt" / mount_id
    root.mkdir(parents=True, exist_ok=True)
    return MountSession(
        id=mount_id,
        uuid="u1",
        rotation="r",
        chain="c",
        disk="vda",
        point=None,
        device_index=index,
        mount_root=root,
        created_at="t",
    )


# ---- path-containment guard --------------------------------------------------


def test_resolve_within_allows_contained_paths(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    (session.mount_root / "sub").mkdir()
    (session.mount_root / "sub" / "f").write_text("x")
    assert (
        mgr._resolve_within(session, "sub/f")
        == (session.mount_root / "sub" / "f").resolve()
    )
    # A guest-absolute path is re-rooted under the mount, not the host root.
    assert mgr._resolve_within(session, "/sub").is_relative_to(
        session.mount_root.resolve()
    )


def test_resolve_within_blocks_dotdot_traversal(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    (tmp_path / "secret").write_text("top secret")
    with pytest.raises(MountError):
        mgr._resolve_within(session, "../../secret")


def test_resolve_within_blocks_symlink_escape(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "shadow").write_text("root:x:0:0")
    (session.mount_root / "escape").symlink_to(outside)  # guest symlink out of mount
    with pytest.raises(MountError):
        mgr._resolve_within(session, "escape/shadow")


# ---- NBD device pool ---------------------------------------------------------


def test_alloc_device_walks_pool_then_conflicts(tmp_path):
    mgr = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=9)
    assert mgr._alloc_device() == 8
    mgr._sessions["a"] = make_session(tmp_path, index=8, mount_id="a")
    assert mgr._alloc_device() == 9
    mgr._sessions["b"] = make_session(tmp_path, index=9, mount_id="b")
    with pytest.raises(MountConflict):
        mgr._alloc_device()


# ---- open() gates (before any subprocess) ------------------------------------


def test_open_refused_while_job_active(tmp_path):
    mgr = make_manager(tmp_path, jobs=FakeJobs(active=True))
    with pytest.raises(MountConflict):
        asyncio.run(mgr.open(tmp_path, "u1", "r", "c"))


def test_open_unknown_chain_404(tmp_path):
    mgr = make_manager(tmp_path)
    with pytest.raises(MountNotFound):
        asyncio.run(mgr.open(tmp_path, "u1", "r", "nope"))


def _chain(tmp_path, *disks):
    cdir = tmp_path / "u1" / "r" / "c"
    cdir.mkdir(parents=True)
    for d in disks:
        (cdir / f"{d}.full.data").write_text("data")
    return cdir


def _ready_mount(tmp_path, monkeypatch, disks=("vda",), metrics=None):
    """Open a mount and drive it to `ready`, with subprocesses stubbed out."""
    _chain(tmp_path, *disks)
    mgr = make_manager(tmp_path, metrics=metrics)

    async def no_map(session, backup_dir, data_files):
        session.filesystems.append(
            _Filesystem(
                device="/dev/nbd8p1",
                fstype="ext4",
                mountpoint=session.mount_root,
                name="nbd8p1",
            )
        )

    async def ok_run(argv):
        return 0, ""

    monkeypatch.setattr(mgr, "_map_and_mount", no_map)
    monkeypatch.setattr(mount, "_run", ok_run)
    monkeypatch.setattr(mount.shutil, "which", lambda _: None)
    summary = open_and_wait(mgr, tmp_path, "u1", "r", "c")
    return mgr, summary["id"]


def test_rbd_chain_is_mapped_with_rbdmap(tmp_path, monkeypatch):
    """The chain's engine picks the mapper; everything after is the same."""
    import sys

    from nc_backup.ceph import rbdmap
    from nc_backup.repository import catalog

    cdir = _chain(tmp_path, "vda")
    catalog.write_chain_meta(cdir, False, None, engine="rbd", disks={"vda": "p/i"})
    mgr = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)
    session = make_session(tmp_path)

    class Launched(Exception):
        pass

    async def launch(*argv, **kwargs):
        raise Launched(argv)

    monkeypatch.setattr(mount.pathlib.Path, "exists", lambda self: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(Launched) as launched:
        asyncio.run(mgr._map_and_mount(session, tmp_path, cdir / "vda.full.data"))
    assert launched.value.args[0] == (
        sys.executable,
        "-m",
        rbdmap.__name__,
        "-f",
        str(cdir),
        "-a",
        "--disk",
        "vda",
        "-d",
        "/dev/nbd8",
        "-p",
        str(mount._MAP_PORT_BASE + 8),
    )


@pytest.mark.parametrize(
    "point, until",
    [(None, None), ("virtnbdbackup.2", "virtnbdbackup.2")],
)
@pytest.mark.parametrize("engine", ["virtnbd", "rbd"])
def test_chain_is_mapped_up_to_its_point(tmp_path, monkeypatch, point, until, engine):
    from nc_backup.repository import catalog

    cdir = _chain(tmp_path, "vda")
    if engine == "rbd":
        catalog.write_chain_meta(cdir, False, None, engine="rbd", disks={"vda": "p/i"})
    mgr = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)
    session = make_session(tmp_path)
    session.point = point

    class Launched(Exception):
        pass

    async def launch(*argv, **kwargs):
        raise Launched(argv)

    monkeypatch.setattr(mount.pathlib.Path, "exists", lambda self: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(Launched) as launched:
        asyncio.run(mgr._map_and_mount(session, tmp_path, cdir / "vda.full.data"))
    argv = list(launched.value.args[0])
    at = argv.index("-f")
    assert argv[at : at + 5] == ["-f", str(cdir), "-a", "--disk", "vda"]
    assert (argv[0] == "virtnbdmap") == (engine == "virtnbd")
    assert ("--until" in argv) == (until is not None)
    if until is not None:
        assert argv[argv.index("--until") + 1] == until


def test_open_defaults_to_first_disk_and_records_session(tmp_path, monkeypatch):
    mgr, mid = _ready_mount(tmp_path, monkeypatch, disks=("vda", "vdb"))
    summary = mgr.detail(mid)
    assert summary["disk"] == "vda"  # first disk, sorted
    assert summary["status"] == "ready"
    assert mid in mgr._sessions


def test_open_failed_map_is_retained_as_inspectable_session(tmp_path, monkeypatch):
    """A map/mount failure doesn't raise — it yields a `failed` session whose
    command + captured log stay viewable, with the device released for reuse."""
    _chain(tmp_path, "vda")
    mgr = make_manager(tmp_path)

    async def boom(session, backup_dir, data_files):
        mgr._add_command(session, ["virtnbdmap", "-f", "…", "-d", "/dev/nbd8"])
        session.log.append("nbdkit: error: cannot open plugin")
        raise MountError("/dev/nbd8 did not become ready in time")

    async def ok_run(argv):
        return 0, ""

    monkeypatch.setattr(mgr, "_map_and_mount", boom)
    monkeypatch.setattr(mount, "_run", ok_run)  # teardown must not shell out
    monkeypatch.setattr(mount.shutil, "which", lambda _: None)

    summary = open_and_wait(mgr, tmp_path, "u1", "r", "c")
    assert summary["status"] == "failed"
    assert "did not become ready" in summary["error"]
    assert summary["id"] in mgr._sessions  # retained for inspection
    detail = mgr.detail(summary["id"])
    assert any("nbdkit" in line for line in detail["log"])
    (cmd,) = detail["commands"]  # shaped like a job's
    assert cmd["phase"] == "mount" and cmd["argv"][0] == "virtnbdmap"
    assert cmd["started_at"]
    # The device was released, so the pool can hand it back out.
    assert mgr._alloc_device() == mgr._config().config.system.mount_nbd_first
    # A mount is a job row across its whole life: persisted from open (mapping)
    # through to the terminal state, kind "mount". The terminal row is the last.
    statuses = [r["status"] for r in mgr._jobs.rows if r["id"] == summary["id"]]
    assert statuses == ["mapping", "failed"]
    row = [r for r in mgr._jobs.rows if r["id"] == summary["id"]][-1]
    assert row["kind"] == "mount" and row["status"] == "failed"
    assert row["ended_at"] is not None  # terminal → ended_at set
    assert mgr._jobs.rows[0]["ended_at"] is None  # the "mapping" row is ongoing
    # The captured output is persisted to the on-disk job log.
    assert "nbdkit" in mgr._jobs.logs[summary["id"]]


def test_close_persists_a_mount_history_row(tmp_path, monkeypatch):
    mgr, mid = _ready_mount(tmp_path, monkeypatch)
    asyncio.run(mgr.close(mid))
    # The full lifecycle is persisted as job rows: mapping → ready → closed.
    statuses = [r["status"] for r in mgr._jobs.rows if r["id"] == mid]
    assert statuses == ["mapping", "ready", "closed"]
    row = [r for r in mgr._jobs.rows if r["id"] == mid][-1]
    assert row["kind"] == "mount" and row["status"] == "closed"
    assert mid not in mgr._sessions  # moved to history


def test_mount_records_metrics(tmp_path, monkeypatch):
    from nc_backup.metrics.store import MetricsStore

    store = MetricsStore(tmp_path / "m.db")
    mgr, mid = _ready_mount(tmp_path, monkeypatch, metrics=lambda: store)
    # ready → per-VM last-mount + a coarse open-duration summary (kind=mount).
    row = store.get_vm("u1")
    assert row["last_mount_status"] == "ready"
    assert row["last_mount_job_id"] == mid
    mounts = store.latest_summary_per_vm(kind="mount")
    assert len(mounts) == 1 and mounts[0]["duration_seconds"] is not None

    asyncio.run(mgr.close(mid))
    assert store.get_vm("u1")["last_mount_status"] == "closed"


def test_mount_stays_visible_during_teardown(tmp_path, monkeypatch):
    """A closing mount must not vanish from detail()/list() while its (slow)
    teardown runs — it is moved to history atomically with leaving _sessions."""
    mgr, mid = _ready_mount(tmp_path, monkeypatch)

    async def scenario():
        gate = asyncio.Event()

        async def slow_teardown(session):
            await gate.wait()

        monkeypatch.setattr(mgr, "_teardown", slow_teardown)
        close_task = asyncio.create_task(mgr.close(mid))
        await asyncio.sleep(0.02)  # let close() reach teardown
        # Mid-teardown: still discoverable, not a 404.
        assert mgr.detail(mid)["id"] == mid
        assert any(m["id"] == mid for m in mgr.list())
        gate.set()
        await close_task
        assert mid not in mgr._sessions  # retired to history
        assert mgr.detail(mid)["status"] == "closed"

    asyncio.run(scenario())


# ---- mapper output -----------------------------------------------------------


def test_drain_reads_json_records_and_marks_ready(tmp_path):
    """virtnbdmap logs JSON records (`--json`): they land in the session log as
    text, and its "Done mapping" record signals the device is ready. Plain text
    saying the same does not."""
    mgr = make_manager(tmp_path)

    def drain(*lines: str) -> mount.MountSession:
        session = make_session(tmp_path)

        async def scenario():
            reader = asyncio.StreamReader()
            reader.feed_data(("\n".join(lines) + "\n").encode())
            reader.feed_eof()
            session.proc = SimpleNamespace(stdout=reader)
            await mgr._drain(session)

        asyncio.run(scenario())
        return session

    session = drain(
        json_record("Target device: /dev/nbd4"),
        "nbdkit: debug: plain text",
        "writing blockmap:  50%|OO  | 1/2",
        json_record("Done mapping backup image to [/dev/nbd4]"),
    )
    assert session.ready_event.is_set()
    assert session.log == [
        "[2026-01-01 00:00:00] INFO virtnbdbackup - main [main]: Target device: "
        "/dev/nbd4",
        "nbdkit: debug: plain text",
        "[2026-01-01 00:00:00] INFO virtnbdbackup - main [main]: Done mapping "
        "backup image to [/dev/nbd4]",
    ]
    assert session.progress == "writing blockmap:  50%|OO  | 1/2"

    assert not drain("Done mapping backup image to [/dev/nbd4]").ready_event.is_set()


def test_partitions_are_awaited_behind_a_bare_disk(tmp_path, monkeypatch):
    """Right after mapping, lsblk can show the whole disk without its partitions
    or a filesystem type: that is waited out, not mounted."""
    mgr = make_manager(tmp_path)
    monkeypatch.setattr(mount, "_PARTITION_POLL", 0)
    disk = {"name": "nbd8", "fstype": None, "type": "disk"}
    parts = [{"name": "nbd8p1", "fstype": "ext4", "type": "part"}]

    def scan(*views: dict) -> list[tuple[str, str]]:
        session = make_session(tmp_path)
        outputs = iter(views)

        async def run(argv):
            if argv[0] != "lsblk":
                return 0, ""
            view = next(outputs, views[-1])
            return 0, json.dumps({"blockdevices": [view]})

        monkeypatch.setattr(mount, "_run", run)
        return asyncio.run(mgr._scan_partitions_settled(session))

    assert scan(disk, disk, {**disk, "children": parts}) == [("/dev/nbd8p1", "ext4")]
    # A disk that never shows partitions is tried as a whole in the end.
    assert scan(disk) == [("/dev/nbd8", "")]
    assert scan({**disk, "fstype": "ext4"}) == [("/dev/nbd8", "ext4")]


# ---- readiness timeout -------------------------------------------------------


def test_await_ready_times_out_using_configured_timeout(tmp_path, monkeypatch):
    mgr = make_manager(tmp_path, mount_ready_timeout_seconds=5)
    session = make_session(tmp_path)

    class Proc:  # a mapper that's alive but never reports "Done mapping"
        returncode = None

    session.proc = Proc()
    # Fake clock: first poll is inside the 5s window, the next is past it.
    ticks = iter([0.0, 1.0, 10.0])
    monkeypatch.setattr(mount.time, "monotonic", lambda: next(ticks, 100.0))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(mount.asyncio, "sleep", no_sleep)
    with pytest.raises(MountError) as exc:
        asyncio.run(mgr._await_ready(session))
    assert "mount_ready_timeout_seconds" in str(exc.value)


def test_await_ready_zero_timeout_waits_but_returns_when_ready(tmp_path):
    """0 = no deadline; it must still return promptly once the device is ready."""
    mgr = make_manager(tmp_path, mount_ready_timeout_seconds=0)
    session = make_session(tmp_path)

    async def scenario():
        waiting = asyncio.create_task(mgr._await_ready(session))
        await asyncio.sleep(0)
        assert not waiting.done()
        session.ready_event.set()
        await asyncio.wait_for(waiting, timeout=2)

    asyncio.run(scenario())


def test_open_rejects_unknown_disk(tmp_path, monkeypatch):
    _chain(tmp_path, "vda")
    mgr = make_manager(tmp_path)
    monkeypatch.setattr(mgr, "_map_and_mount", lambda *a, **k: _noop())
    with pytest.raises(MountNotFound):
        asyncio.run(mgr.open(tmp_path, "u1", "r", "c", disk="vdc"))


@pytest.mark.parametrize(
    "engine, differential, base",
    [
        ("virtnbd", "1798716534", "virtnbdbackup.0"),
        ("rbd", "ncbackup.0-1798716534", "ncbackup.0"),
    ],
)
def test_open_takes_the_base_of_a_chain(
    tmp_path, monkeypatch, engine, differential, base
):
    """With nothing after it and with a differential after it."""
    from nc_backup.repository import catalog

    cdir = _chain(tmp_path, "vda")
    if engine == "rbd":
        catalog.write_chain_meta(cdir, False, None, engine="rbd", disks={"vda": "p/i"})
    mgr = make_manager(tmp_path)
    seen = []

    async def no_map(session, backup_dir, base_file):
        seen.append((session.point, base_file.name))

    monkeypatch.setattr(mgr, "_map_and_mount", no_map)
    for _ in range(2):
        open_and_wait(mgr, tmp_path, "u1", "r", "c", point=base)
        (cdir / f"vda.diff.{differential}.data").touch()
    assert seen == [(base, "vda.full.data")] * 2


def test_open_rejects_unknown_restore_point(tmp_path, monkeypatch):
    _chain(tmp_path, "vda")  # single-backup chain → no restore points
    mgr = make_manager(tmp_path)
    monkeypatch.setattr(mgr, "_map_and_mount", lambda *a, **k: _noop())
    with pytest.raises(MountError):
        asyncio.run(mgr.open(tmp_path, "u1", "r", "c", point="virtnbdbackup.9"))


async def _noop():
    return None


# ---- browse / download -------------------------------------------------------


def _with_fs(session, name="p1"):
    """Give the session one mounted-filesystem dir under its mount root."""
    mp = session.mount_root / name
    mp.mkdir(parents=True, exist_ok=True)
    session.filesystems.append(
        _Filesystem(device=f"/dev/nbd8{name}", fstype="ext4", mountpoint=mp, name=name)
    )
    return mp


def test_ls_root_lists_filesystems_then_descends(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    mp = _with_fs(session)
    (mp / "dir").mkdir()
    (mp / "file.txt").write_text("hello")
    mgr._sessions[session.id] = session

    # The mount root lists the mounted filesystem(s), regardless of the mount-root
    # dir's own state.
    assert {e["name"] for e in mgr.ls(session.id, "")["entries"]} == {"p1"}
    # Descending into a filesystem lists its contents.
    names = {e["name"]: e["type"] for e in mgr.ls(session.id, "p1")["entries"]}
    assert names == {"dir": "dir", "file.txt": "file"}


def test_path_for_download_file_dir_and_guard(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    mp = _with_fs(session)
    (mp / "sub").mkdir()
    (mp / "sub" / "f.txt").write_text("hi")
    mgr._sessions[session.id] = session

    # A directory resolves (router streams it as .tar.gz) …
    d = mgr.path_for_download(session.id, "p1/sub")
    assert d.is_dir() and d.name == "sub"
    # … and a file resolves as-is.
    assert mgr.path_for_download(session.id, "p1/sub/f.txt").read_text() == "hi"
    with pytest.raises(MountError):
        mgr.path_for_download(session.id, "../escape")
    with pytest.raises(MountNotFound):
        mgr.path_for_download(session.id, "p1/nope")


def test_archive_targets_resolves_names_relative_to_root(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    mp = _with_fs(session)
    (mp / "sub").mkdir()
    (mp / "sub" / "f.txt").write_text("hi")
    (mp / "top.txt").write_text("x")
    mgr._sessions[session.id] = session

    root, names = mgr.archive_targets(session.id, ["p1/sub", "p1/top.txt"])
    assert root == session.mount_root.resolve()
    assert names == ["p1/sub", "p1/top.txt"]  # relative to root, tar-safe


def test_archive_targets_rejects_empty_and_escapes(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    _with_fs(session)
    mgr._sessions[session.id] = session

    with pytest.raises(MountError):
        mgr.archive_targets(session.id, [])  # nothing selected
    with pytest.raises(MountError):
        mgr.archive_targets(session.id, ["p1", "../escape"])
    with pytest.raises(MountNotFound):
        mgr.archive_targets(session.id, ["p1/nope"])


def test_ls_root_empty_when_no_filesystems(tmp_path):
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)  # no mounted filesystems (e.g. a failed mount)
    mgr._sessions[session.id] = session
    assert mgr.ls(session.id, "")["entries"] == []


def test_ls_unknown_mount_404(tmp_path):
    mgr = make_manager(tmp_path)
    with pytest.raises(MountNotFound):
        mgr.ls("ghost", "")


def test_ls_does_not_follow_escaping_symlink(tmp_path):
    """A guest symlink pointing outside the mount is listed by name only —
    never stat-followed (no host metadata leak) and not navigable/downloadable."""
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    mp = _with_fs(session)
    mgr._sessions[session.id] = session
    outside = tmp_path / "host-secret"
    outside.mkdir()
    (outside / "shadow").write_text("root:x:0:0")
    (mp / "escape").symlink_to(outside)

    entry = next(
        e for e in mgr.ls(session.id, "p1")["entries"] if e["name"] == "escape"
    )
    assert entry["type"] == "other" and entry["size"] is None
    with pytest.raises(MountError):  # and it cannot be traversed into
        mgr.ls(session.id, "p1/escape")
    with pytest.raises(MountError):
        mgr.path_for_download(session.id, "p1/escape/shadow")


# ---- teardown ----------------------------------------------------------------


def test_teardown_is_idempotent(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    async def fake_run(argv):
        calls.append(argv)
        return 0, ""

    monkeypatch.setattr(mount, "_run", fake_run)
    monkeypatch.setattr(mount.shutil, "which", lambda _: None)  # no qemu-nbd probe
    mgr = make_manager(tmp_path)
    session = make_session(tmp_path)
    mp = session.mount_root / "nbd8p1"
    mp.mkdir()
    session.filesystems.append(
        _Filesystem(device="/dev/nbd8p1", fstype="ext4", mountpoint=mp, name="nbd8p1")
    )

    asyncio.run(mgr._teardown(session))
    assert ["umount", "-l", str(mp)] in calls
    assert not session.mount_root.exists()
    # A new owner may already be using the same device.
    calls.clear()
    asyncio.run(mgr._teardown(session))
    assert not calls


def test_device_held_until_concurrent_closes_complete(tmp_path, monkeypatch):
    _chain(tmp_path, "vda")
    manager = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)

    async def scenario():
        entered, finish = asyncio.Event(), asyncio.Event()
        teardown = manager._teardown
        calls = []

        async def slow(session):
            calls.append(session.id)
            entered.set()
            await finish.wait()
            await teardown(session)

        async def ready(*a):
            pass

        monkeypatch.setattr(manager, "_teardown", slow)
        monkeypatch.setattr(manager, "_map_and_mount", ready)
        first = await manager.open(tmp_path, "u1", "r", "c")
        await manager._sessions[first["id"]].open_task
        close = asyncio.create_task(manager.close(first["id"]))
        await entered.wait()
        other = asyncio.create_task(manager.close(first["id"]))
        try:
            with pytest.raises(MountConflict):
                await manager.open(tmp_path, "u1", "r", "c")
        finally:
            finish.set()
            await asyncio.gather(close, other)
        assert calls == [first["id"]]
        assert manager._alloc_device() == 8

    asyncio.run(scenario())


def test_stop_joins_pending_mount(tmp_path, monkeypatch):
    _chain(tmp_path, "vda")
    manager = make_manager(tmp_path)

    async def scenario():
        entered = asyncio.Event()

        async def mapping(*a):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(manager, "_map_and_mount", mapping)
        first = await manager.open(tmp_path, "u1", "r", "c")
        session = manager._sessions[first["id"]]
        await entered.wait()
        await manager.stop()
        assert session.open_task.done() and session.released
        assert session.status == "closed"

    asyncio.run(scenario())


def test_stuck_mapper_keeps_device_until_successful_retry(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)
    session = make_session(tmp_path)
    manager._sessions[session.id] = session

    async def blocked():
        await asyncio.Event().wait()

    session.proc = SimpleNamespace(pid=12345678, returncode=None, wait=blocked)
    signals = []
    monkeypatch.setattr(mount.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(mount, "_KILL_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(mount.shutil, "which", lambda _: None)

    async def scenario():
        with pytest.raises(MountError, match="SIGKILL"):
            await asyncio.wait_for(manager.close(session.id), 1)
        assert signals == [
            (session.proc.pid, mount.signal.SIGTERM),
            (session.proc.pid, mount.signal.SIGKILL),
        ]
        with pytest.raises(MountConflict):
            manager._alloc_device()
        session.proc.returncode = -9
        await manager.close(session.id)
        assert manager._alloc_device() == 8

    asyncio.run(scenario())


def test_cancelling_mount_command_stops_its_process(tmp_path):
    import sys

    pidfile = tmp_path / "pid"

    async def scenario():
        task = asyncio.create_task(
            mount._run(
                [
                    sys.executable,
                    "-c",
                    "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(10)",
                    str(pidfile),
                ]
            )
        )
        async with asyncio.timeout(3):
            while not pidfile.exists() or not pidfile.read_text():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            mount.os.kill(int(pidfile.read_text()), 0)

    asyncio.run(scenario())


def test_failed_mount_helper_holds_device_until_exit(tmp_path, monkeypatch):
    _chain(tmp_path, "vda")
    manager = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)
    helper = SimpleNamespace(returncode=None)

    async def stuck(*args):
        raise mount._StuckCommand("mount", helper)

    monkeypatch.setattr(manager, "_map_and_mount", stuck)

    async def scenario():
        row = await manager.open(tmp_path, "u1", "r", "c")
        session = manager._sessions[row["id"]]
        await session.open_task
        assert session.status == "failed"
        with pytest.raises(MountConflict):
            manager._alloc_device()
        helper.returncode = -9
        await manager.close(session.id)
        assert manager._alloc_device() == 8

    asyncio.run(scenario())


def test_slow_read_only_mount_can_retry_without_journal_replay(tmp_path, monkeypatch):
    manager = make_manager(tmp_path)
    session = make_session(tmp_path)
    data = _chain(tmp_path, "vda") / "vda.full.data"
    options = []

    async def launch(command, *args, **kwargs):
        if command != "mount":
            return SimpleNamespace(stdout=None)
        options.append(args[1])

        async def communicate():
            if args[1] == "ro":
                # Advance the loop clock past a minute while the helper is active.
                loop = asyncio.get_running_loop()
                clock = loop.time
                monkeypatch.setattr(loop, "time", lambda: clock() + 61)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return b"", None

        return SimpleNamespace(returncode=int(args[1] == "ro"), communicate=communicate)

    async def partitions(session):
        return [("/dev/nbd8p1", "ext4")]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(mount.pathlib.Path, "exists", lambda self: True)
    monkeypatch.setattr(manager, "_await_ready", lambda session: asyncio.sleep(0))
    monkeypatch.setattr(manager, "_scan_partitions_settled", partitions)
    asyncio.run(manager._map_and_mount(session, tmp_path, data))
    assert options == ["ro", "ro,norecovery"]
    assert session.filesystems[0].device == "/dev/nbd8p1"


@pytest.mark.parametrize("engine", ["virtnbd", "rbd"])
def test_the_base_is_mapped_by_its_file_alone(tmp_path, monkeypatch, engine):
    """Not through the chain's folder: a later backup that can't be read must
    not keep the base from being mounted."""
    from nc_backup.repository import catalog

    cdir = _chain(tmp_path, "vda")
    if engine == "rbd":
        catalog.write_chain_meta(cdir, False, None, engine="rbd", disks={"vda": "p/i"})
    mgr = make_manager(tmp_path, mount_nbd_first=8, mount_nbd_last=8)
    session = make_session(tmp_path)
    session.point = f"{'ncbackup' if engine == 'rbd' else 'virtnbdbackup'}.0"

    class Launched(Exception):
        pass

    async def launch(*argv, **kwargs):
        raise Launched(argv)

    monkeypatch.setattr(mount.pathlib.Path, "exists", lambda self: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(Launched) as launched:
        asyncio.run(mgr._map_and_mount(session, tmp_path, cdir / "vda.full.data"))
    argv = list(launched.value.args[0])
    assert argv[argv.index("-f") + 1] == str(cdir / "vda.full.data")
    assert not {"-a", "--disk", "--until"} & set(argv)


def _rbd_chain(tmp_path):
    cdir = tmp_path / "c"
    cdir.mkdir()
    for name in (
        "vda.full.data",
        "vda.inc.ncbackup.1.data",
        "vda.inc.ncbackup.2.data",
        "vda.diff.ncbackup.1-1798000000.data",
        "vda.diff.ncbackup.2-1798000001.data",
        "vda.diff.ncbackup.2-1798716534.data",
        "vdb.full.data",
        "vdb.diff.ncbackup.0-1798000002.data",
    ):
        (cdir / name).touch()
    return cdir


@pytest.mark.parametrize(
    "until, last",
    [
        (None, "vda.diff.ncbackup.2-1798716534.data"),
        ("ncbackup.1", "vda.inc.ncbackup.1.data"),
        ("vda.inc.ncbackup.1.data", "vda.inc.ncbackup.1.data"),
        ("ncbackup.0", "vda.full.data"),
        ("vda.full.data", "vda.full.data"),
        # A differential by its file, also one a later backup replaced.
        ("vda.diff.ncbackup.2-1798716534.data", "vda.diff.ncbackup.2-1798716534.data"),
        ("vda.diff.ncbackup.2-1798000001.data", "vda.diff.ncbackup.2-1798000001.data"),
        ("vda.diff.ncbackup.1-1798000000.data", "vda.diff.ncbackup.1-1798000000.data"),
    ],
)
def test_rbdmap_finds_a_disks_files(tmp_path, until, last):
    from nc_backup.ceph import rbd, rbdmap

    names = [f.name for f in rbdmap._sequence(_rbd_chain(tmp_path), "vda", until)]
    incs = ["vda.inc.ncbackup.1.data", "vda.inc.ncbackup.2.data"]
    point = int((rbd.diff_ident(last) or "2").split("-")[0])
    if ".diff." not in last:
        point = incs.index(last) + 1 if last in incs else 0
    assert names == [
        "vda.full.data",
        *incs[:point],
        *([last] if ".diff." in last else []),
    ]


@pytest.mark.parametrize(
    "disk, until",
    [
        ("vdz", None),
        ("vda", "ncbackup.9"),
        ("vda", "x"),
        ("vda", "vdb.full.data"),
        ("vda", "vdb.diff.ncbackup.0-1798000002.data"),
        ("vda", "vda.diff.ncbackup.2-1.data"),
        ("vda", "vda.diff.ncbackup.3-1798716534.data"),
        ("vda", "../c/vda.diff.ncbackup.2-1798716534.data"),
    ],
)
def test_rbdmap_refuses_what_the_chain_does_not_hold(tmp_path, disk, until, capsys):
    from nc_backup.ceph import rbdmap

    argv = ["-f", str(_rbd_chain(tmp_path)), "-a", "--disk", disk, "-d", "/dev/nbd9"]
    argv += ["-p", "10909"] + (["--until", until] if until else [])
    assert rbdmap.main(argv) == 1
    assert '"level": "ERROR"' in capsys.readouterr().out
