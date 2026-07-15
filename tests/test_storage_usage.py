from nc_backup import storage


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


def test_vm_storage_shape(tmp_path):
    assert storage.vm_storage(tmp_path, "u1") == {"uuid": "u1", "used_bytes": 0}


def test_dir_size_skips_entry_that_vanishes_mid_walk(tmp_path, monkeypatch):
    """A file removed (e.g. by rotation) between listing and stat is skipped,
    not fatal — the snapshot must not crash under concurrent prune."""
    (tmp_path / "a.data").write_bytes(b"x" * 42)
    (real_entry,) = list(storage.iter_files(tmp_path))

    class _Vanished:
        def stat(self):
            raise FileNotFoundError("vanished mid-walk")

    monkeypatch.setattr(storage, "iter_files", lambda p: iter([real_entry, _Vanished()]))
    assert storage.dir_size(tmp_path) == 42  # counts the survivor, skips the gone one
