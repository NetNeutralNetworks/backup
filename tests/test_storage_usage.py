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
