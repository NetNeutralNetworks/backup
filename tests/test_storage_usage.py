import os

from nc_backup import storage


def _fake_sys(tmp_path, *, device, partition=False, slaves=(), major=8, minor=1):
    """Build a minimal /sys tree: dev/block/<maj:min> -> block/<disk>[/<part>]."""
    sys_root = tmp_path / "sys"
    disk_dir = sys_root / "block" / device
    disk_dir.mkdir(parents=True)
    target = disk_dir
    if partition:
        part = disk_dir / f"{device}1"
        part.mkdir()
        (part / "partition").write_text("1\n")
        target = part
        minor += 1
    for s in slaves:
        (disk_dir / "slaves").mkdir(exist_ok=True)
        (disk_dir / "slaves" / s).mkdir()
    block = sys_root / "dev" / "block"
    block.mkdir(parents=True)
    # relative symlink so realpath resolves inside sys_root
    link = block / f"{major}:{minor}"
    link.symlink_to(os.path.relpath(target, block))
    return str(sys_root), major, minor


def _patch_mount(monkeypatch, fstype, source):
    monkeypatch.setattr(storage, "_mount_for", lambda path: (fstype, source))


def _patch_dev_stat(monkeypatch, source, major, minor):
    """Fake os.stat for the /dev source node only; real stat for everything else
    (so os.path.exists on the fake /sys tree still works)."""
    real_stat = os.stat
    real = os.path.realpath(source)

    def fake(path, *a, **kw):
        if path == real:
            return _FakeStat(os.makedev(major, minor))
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(os, "stat", fake)


def test_backing_device_partition_maps_to_parent_disk(tmp_path, monkeypatch):
    sys_root, major, minor = _fake_sys(tmp_path, device="sda", partition=True)
    _patch_mount(monkeypatch, "ext4", "/dev/sda1")
    _patch_dev_stat(monkeypatch, "/dev/sda1", major, minor)
    info = storage.backing_device("/backups", sys_root=sys_root)
    assert info.device == "sda" and info.block_io is True


def test_backing_device_dm_lists_slaves(tmp_path, monkeypatch):
    sys_root, major, minor = _fake_sys(
        tmp_path, device="dm-0", slaves=("sda", "sdb"), major=253, minor=0
    )
    _patch_mount(monkeypatch, "ext4", "/dev/mapper/vg-data")
    _patch_dev_stat(monkeypatch, "/dev/mapper/vg-data", major, minor)
    info = storage.backing_device("/backups", sys_root=sys_root)
    assert info.device == "dm-0" and info.slaves == ("sda", "sdb")


def test_backing_device_network_fs_has_no_device(tmp_path, monkeypatch):
    _patch_mount(monkeypatch, "nfs4", "server:/export")
    info = storage.backing_device("/backups", sys_root=str(tmp_path))
    assert info.device is None and info.block_io is False


def test_backing_device_no_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "_mount_for", lambda path: None)
    info = storage.backing_device("/backups", sys_root=str(tmp_path))
    assert info.device is None and info.fstype == "unknown"


class _FakeStat:
    def __init__(self, rdev):
        self.st_rdev = rdev


def test_volume_usage_keys(tmp_path):
    usage = storage.volume_usage(tmp_path)
    assert set(usage) == {"total_bytes", "used_bytes", "free_bytes"}
    assert usage["total_bytes"] > 0


def test_vm_usage_sums_tree(tmp_path):
    chain = tmp_path / "u1" / "r" / "c"
    chain.mkdir(parents=True)
    (chain / "vda.full.data").write_bytes(b"x" * 100)
    assert storage.vm_usage(tmp_path, "u1") == 100
    assert storage.vm_usage(tmp_path, "nope") == 0
    # vm_storage wraps vm_usage as {uuid, used_bytes}.
    assert storage.vm_storage(tmp_path, "u1") == {"uuid": "u1", "used_bytes": 100}
    assert storage.vm_storage(tmp_path, "nope") == {"uuid": "nope", "used_bytes": 0}


def test_dir_size_skips_entry_that_vanishes_mid_walk(tmp_path, monkeypatch):
    """A file removed (e.g. by rotation) between listing and stat is skipped,
    not fatal — the snapshot must not crash under concurrent prune."""
    (tmp_path / "a.data").write_bytes(b"x" * 42)
    (real_entry,) = list(storage.iter_files(tmp_path))

    class _Vanished:
        def stat(self):
            raise FileNotFoundError("vanished mid-walk")

    monkeypatch.setattr(
        storage, "iter_files", lambda p: iter([real_entry, _Vanished()])
    )
    assert storage.dir_size(tmp_path) == 42  # counts the survivor, skips the gone one
