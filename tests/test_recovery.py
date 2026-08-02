import json
import shlex
import subprocess

from nc_backup import recovery
from nc_backup.config import Hypervisor
from nc_backup.discovery import resolve_uri


def _cp(returncode, stdout=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=""
    )


def _hvs():
    return [
        Hypervisor(name="a", fqdn="a.example.com"),
        Hypervisor(name="b", fqdn="b.example.com"),
    ]


def _runner(defined_uri, *, checkpoints=(), seen=None):
    """Fake virsh: domain defined on `defined_uri`, with `checkpoints` present."""

    def run(argv):
        if seen is not None:
            seen.append(argv)
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            return _cp(0, "domA\n") if uri == defined_uri else _cp(1)
        if sub == "domstate":
            return _cp(0, "shut off\n") if uri == defined_uri else _cp(1)
        if sub == "domjobabort":
            return _cp(0)
        if sub == "checkpoint-list":
            return _cp(0, "\n".join(checkpoints) + "\n")
        if sub == "checkpoint-delete":
            return _cp(0)
        return _cp(1)

    return run


def test_recover_aborts_job_and_deletes_backup_checkpoints():
    hvs = _hvs()
    seen = []
    result = recovery.recover(
        hvs,
        "u-1",
        runner=_runner(
            resolve_uri(hvs[1]),
            checkpoints=["virtnbdbackup.0", "virtnbdbackup.1", "user-snap"],
            seen=seen,
        ),
    )
    assert result.ok
    assert result.domain == "domA"
    assert result.hypervisor == "b"
    subs = [a[a.index("-c") + 2] for a in seen]
    assert "domjobabort" in subs
    # Only the two virtnbdbackup.* checkpoints are deleted; user-snap is left.
    deletes = [a for a in seen if a[a.index("-c") + 2] == "checkpoint-delete"]
    assert len(deletes) == 2
    deleted_names = {a[a.index("--checkpointname") + 1] for a in deletes}
    assert deleted_names == {"virtnbdbackup.0", "virtnbdbackup.1"}
    # A real delete (no --metadata) so libvirt also drops the qcow2 bitmap;
    # leaving the bitmap would strand it and break the next full.
    for a in deletes:
        assert "--metadata" not in a


def test_delete_checkpoint_falls_back_to_metadata_when_real_delete_fails():
    """An inconsistent checkpoint that can't be fully deleted still has its
    libvirt metadata dropped (so it stops tracking a stale entry)."""
    hvs = _hvs()
    seen = []
    defined = resolve_uri(hvs[1])

    def run(argv):
        seen.append(argv)
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            return _cp(0, "domA\n") if uri == defined else _cp(1)
        if sub == "domstate":
            return _cp(0, "shut off\n") if uri == defined else _cp(1)
        if sub == "domjobabort":
            return _cp(0)
        if sub == "checkpoint-list":
            return _cp(0, "virtnbdbackup.0\n")
        if sub == "checkpoint-delete":
            return _cp(0) if "--metadata" in argv else _cp(1)  # real delete fails
        return _cp(1)

    result = recovery.recover(hvs, "u-1", runner=run)
    assert result.ok
    deletes = [a for a in seen if a[a.index("-c") + 2] == "checkpoint-delete"]
    # First a real delete (no --metadata) is attempted, then the metadata-only
    # fallback.
    assert [("--metadata" in a) for a in deletes] == [False, True]
    assert any("deleted checkpoint metadata virtnbdbackup.0" in s for s in result.steps)


def test_clear_dangling_bitmap_live_via_qmp_on_running_domain():
    """On a running domain, a dangling virtnbdbackup.* bitmap is removed live via
    QMP block-dirty-bitmap-remove; a foreign bitmap is left alone."""
    hvs = _hvs()
    seen = []
    defined = resolve_uri(hvs[1])
    query_block = json.dumps(
        {
            "return": [
                {
                    "inserted": {
                        "node-name": "node0",
                        "dirty-bitmaps": [
                            {"name": "virtnbdbackup.0"},
                            {"name": "some-user-bitmap"},
                        ],
                    }
                }
            ]
        }
    )

    def run(argv):
        seen.append(argv)
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            return _cp(0, "domA\n") if uri == defined else _cp(1)
        if sub == "domstate":
            return _cp(0, "running\n") if uri == defined else _cp(1)
        if sub == "domjobabort":
            return _cp(0)
        if sub == "checkpoint-list":
            return _cp(0, "\n")  # no libvirt checkpoints — the bitmap is dangling
        if sub == "qemu-monitor-command":
            cmd = json.loads(argv[-1])
            if cmd["execute"] == "query-block":
                return _cp(0, query_block)
            return _cp(0, json.dumps({"return": {}}))  # block-dirty-bitmap-remove
        return _cp(1)

    result = recovery.recover(hvs, "u-1", runner=run)
    assert result.ok
    removes = [
        json.loads(a[-1])
        for a in seen
        if a[a.index("-c") + 2] == "qemu-monitor-command"
        and json.loads(a[-1])["execute"] == "block-dirty-bitmap-remove"
    ]
    assert len(removes) == 1
    assert removes[0]["arguments"] == {"node": "node0", "name": "virtnbdbackup.0"}
    assert any("virtnbdbackup.0" in s for s in result.steps)


def test_clear_dangling_bitmap_offline_via_qemu_img_on_local_hypervisor():
    """On a shut-off domain on a local hypervisor, dangling virtnbdbackup.*
    bitmaps are removed with qemu-img; a foreign bitmap is left alone."""
    hv = Hypervisor(name="local", uri="qemu:///system")
    seen = []
    info = json.dumps(
        {
            "format-specific": {
                "data": {"bitmaps": [{"name": "virtnbdbackup.0"}, {"name": "snap1"}]}
            }
        }
    )

    def run(argv):
        seen.append(argv)
        if argv[0] == "qemu-img":
            if argv[1] == "info":
                return _cp(0, info)
            return _cp(0)  # bitmap --remove
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            return _cp(0, "domA\n")
        if sub == "domstate":
            return _cp(0, "shut off\n")
        if sub == "domjobabort":
            return _cp(0)
        if sub == "checkpoint-list":
            return _cp(0, "\n")
        if sub == "domblklist":
            return _cp(
                0,
                "Type Device Target Source\nfile disk vda /var/lib/libvirt/images/a.qcow2\n",
            )
        return _cp(1)

    result = recovery.recover([hv], "u-1", runner=run)
    assert result.ok
    removes = [a for a in seen if a[0] == "qemu-img" and a[1] == "bitmap"]
    assert len(removes) == 1
    assert removes[0] == [
        "qemu-img",
        "bitmap",
        "--remove",
        "/var/lib/libvirt/images/a.qcow2",
        "virtnbdbackup.0",
    ]


def test_qemu_img_argv_quotes_for_the_remote_shell():
    """ssh joins trailing args and hands them to a remote shell, so disk paths
    (which come from the domain XML) must be quoted; locally it's an execve."""
    hostile = "/img/a.qcow2;touch /tmp/pwned"
    assert recovery._qemu_img_argv([], ["info", hostile]) == [
        "qemu-img",
        "info",
        hostile,
    ]
    remote = recovery._qemu_img_argv(["ssh", "--", "root@h"], ["info", hostile])
    assert remote[:3] == ["ssh", "--", "root@h"]
    assert len(remote) == 4  # one command word, not split
    # A remote shell parses it back to exactly three words: the metacharacters
    # are data, not syntax.
    assert shlex.split(remote[3]) == ["qemu-img", "info", hostile]


def test_recover_clears_checkpoint_store_when_abandoning(tmp_path):
    """checkpoints=True empties virtnbdbackup's checkpoint store (keeping the
    dir) so its stale definitions can't fail the next full's redefine."""
    hvs = _hvs()
    cpdir = tmp_path / "checkpoints"
    cpdir.mkdir()
    (cpdir / "virtnbdbackup.0.xml").write_text("x")
    (cpdir / "vda.cpt").write_text("y")
    result = recovery.recover(
        hvs, "u-1", checkpoint_dir=cpdir, runner=_runner(resolve_uri(hvs[1]))
    )
    assert result.ok
    assert cpdir.is_dir() and not any(cpdir.iterdir())  # emptied, dir kept


def test_recover_keeps_checkpoint_store_for_in_place_retry(tmp_path):
    """checkpoints=False (lock retry) leaves the checkpoint store intact — the
    retry continues the same chain."""
    hvs = _hvs()
    cpdir = tmp_path / "checkpoints"
    cpdir.mkdir()
    (cpdir / "virtnbdbackup.0.xml").write_text("x")
    recovery.recover(
        hvs,
        "u-1",
        checkpoint_dir=cpdir,
        checkpoints=False,
        runner=_runner(resolve_uri(hvs[1])),
    )
    assert (cpdir / "virtnbdbackup.0.xml").exists()


def test_recover_checkpoints_false_aborts_only():
    """checkpoints=False releases the state-change lock but keeps checkpoints
    (used by the in-place lock-timeout retry, which must not break the chain)."""
    hvs = _hvs()
    seen = []
    result = recovery.recover(
        hvs,
        "u-1",
        checkpoints=False,
        runner=_runner(
            resolve_uri(hvs[1]),
            checkpoints=["virtnbdbackup.0", "virtnbdbackup.1"],
            seen=seen,
        ),
    )
    assert result.ok
    subs = [a[a.index("-c") + 2] for a in seen]
    assert "domjobabort" in subs
    assert "checkpoint-list" not in subs and "checkpoint-delete" not in subs


def test_recover_domain_not_found_is_not_an_error():
    result = recovery.recover(_hvs(), "u-1", runner=_runner(defined_uri="nowhere"))
    assert result.ok  # missing domain is a normal, expected case
    assert result.domain is None
    assert any("skipped host cleanup" in s for s in result.steps)


def test_recover_removes_partial_output_and_scratch(tmp_path):
    output = tmp_path / "backup" / "u-1" / "period" / "chain"
    output.mkdir(parents=True)
    (output / "data.partial").write_text("x")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "virtnbdbackup.sock").write_text("")
    (scratch / "virtnbdbackup.tmp").mkdir()
    (scratch / "unrelated.tmp").write_text("keep me")

    result = recovery.recover(
        _hvs(),
        "u-1",
        scratch_dir=scratch,
        output_dir=output,
        runner=_runner(defined_uri="nowhere"),
    )
    assert result.ok
    assert not output.exists()
    assert not (scratch / "virtnbdbackup.sock").exists()
    assert not (scratch / "virtnbdbackup.tmp").exists()
    assert (scratch / "unrelated.tmp").exists()  # non-matching files untouched


def test_recover_records_commands():
    hvs = _hvs()
    recorded = []
    recovery.recover(
        hvs,
        "u-1",
        runner=_runner(resolve_uri(hvs[0]), checkpoints=["virtnbdbackup.0"]),
        record=recorded.append,
    )
    subs = [a[a.index("-c") + 2] for a in recorded]
    assert "domname" in subs and "domjobabort" in subs and "checkpoint-delete" in subs
