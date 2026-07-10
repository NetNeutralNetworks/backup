import subprocess

from nc_backup import recovery
from nc_backup.config import Hypervisor
from nc_backup.discovery import resolve_uri


def _cp(returncode, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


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
    for a in deletes:
        assert "--metadata" in a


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
