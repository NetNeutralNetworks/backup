"""Safe incremental continuation after a cancel: `recovery.revert_leaf_checkpoint`
surgically reverts an interrupted inc/diff's leaf checkpoint (keeping the chain
continuable), and `_last_job_broken` treats such a cancel as not-broken."""

import json
import subprocess

from nc_backup.config import AppConfig, Hypervisor
from nc_backup.hypervisor import discovery, recovery
from nc_backup.jobs.manager import JobManager
from nc_backup.store import JobStore

_UUID = "a1a1a1a1-1111-1111-1111-111111111111"


class FakeRunner:
    """A virsh stub: answers checkpoint-list from `checkpoints`, records deletes,
    and fails the delete of any name in `fail_delete`."""

    def __init__(self, checkpoints, fail_delete=()):
        self.checkpoints = list(checkpoints)
        self.fail_delete = set(fail_delete)
        self.deleted = []
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        if "checkpoint-list" in argv:
            out = "\n".join(self.checkpoints) + "\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        if "checkpoint-delete" in argv:
            name = argv[argv.index("--checkpointname") + 1]
            if name in self.fail_delete:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")
            self.deleted.append(name)
            self.checkpoints.remove(name)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        # domjobabort and anything else: succeed quietly.
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def _hv():
    return Hypervisor(name="h", fqdn="h.example.com")


def _patch_locate(monkeypatch, name="domA", locatable=True):
    def locate(hypervisors, uuid, virsh_command="virsh", **kw):
        if not locatable:
            raise discovery.DomainNotFound(uuid)
        return discovery.DomainLocation(hypervisors[0], name=name, state="running")

    monkeypatch.setattr(discovery, "locate", locate)
    monkeypatch.setattr(discovery, "resolve_uri", lambda *a, **k: "qemu:///system")


def _chain(tmp_path, domain="domA", checkpoints=("virtnbdbackup.0", "virtnbdbackup.1")):
    """A chain folder + checkpoint store mirroring an interrupted inc: leaf
    `virtnbdbackup.1` is present in libvirt/store/.cpt with a partial data file."""
    out = tmp_path / "chain"
    cp = tmp_path / "checkpoints"
    out.mkdir()
    cp.mkdir()
    for name in checkpoints:
        (cp / f"{name}.xml").write_text(f"<domaincheckpoint><name>{name}</name>")
    (out / f"{domain}.cpt").write_text(json.dumps(list(checkpoints)))
    (out / "vda.full.data").write_text("full")
    # interrupted leaf artefacts
    (out / "vda.inc.virtnbdbackup.1.data.partial").write_text("partial")
    (out / "vda.inc.virtnbdbackup.1.data").write_text("half")
    return out, cp


def test_revert_leaf_keeps_chain_and_prunes_leaf(tmp_path, monkeypatch):
    _patch_locate(monkeypatch)
    out, cp = _chain(tmp_path)
    runner = FakeRunner(["virtnbdbackup.0", "virtnbdbackup.1"])

    res = recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=["virtnbdbackup.0"],  # pre-run: only the full
        checkpoint_dir=cp,
        output_dir=out,
        runner=runner,
    )

    assert res.chain_intact is True and res.ok is True
    # Only the leaf was deleted (the baseline full is untouched).
    assert runner.deleted == ["virtnbdbackup.1"]
    # Store entry pruned; baseline entry kept.
    assert not (cp / "virtnbdbackup.1.xml").exists()
    assert (cp / "virtnbdbackup.0.xml").exists()
    # .cpt restored to the pre-run baseline.
    assert json.loads((out / "domA.cpt").read_text()) == ["virtnbdbackup.0"]
    # Interrupted partial + leaf data removed; the full stays.
    assert not (out / "vda.inc.virtnbdbackup.1.data.partial").exists()
    assert not (out / "vda.inc.virtnbdbackup.1.data").exists()
    assert (out / "vda.full.data").exists()


def test_revert_deletes_multiple_leaves_newest_first(tmp_path, monkeypatch):
    _patch_locate(monkeypatch)
    out, cp = _chain(
        tmp_path,
        checkpoints=("virtnbdbackup.0", "virtnbdbackup.1", "virtnbdbackup.2"),
    )
    runner = FakeRunner(["virtnbdbackup.0", "virtnbdbackup.1", "virtnbdbackup.2"])

    res = recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=["virtnbdbackup.0"],
        checkpoint_dir=cp,
        output_dir=out,
        runner=runner,
    )

    assert res.chain_intact is True
    # Newest-first so each leaf merges into its still-present parent.
    assert runner.deleted == ["virtnbdbackup.2", "virtnbdbackup.1"]


def test_revert_leaf_index_does_not_catch_longer_index(tmp_path, monkeypatch):
    """Deleting leaf .1 must not remove .10/.11 data files (dot-delimited match)."""
    _patch_locate(monkeypatch)
    out, cp = _chain(tmp_path)
    (out / "vda.inc.virtnbdbackup.10.data").write_text("keep")
    runner = FakeRunner(["virtnbdbackup.0", "virtnbdbackup.1"])

    recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=["virtnbdbackup.0"],
        checkpoint_dir=cp,
        output_dir=out,
        runner=runner,
    )
    assert (out / "vda.inc.virtnbdbackup.10.data").exists()  # not a leaf, untouched


def test_revert_fails_closed_when_no_baseline(tmp_path, monkeypatch):
    _patch_locate(monkeypatch)
    out, cp = _chain(tmp_path)
    runner = FakeRunner(["virtnbdbackup.0", "virtnbdbackup.1"])

    res = recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=[],  # nothing known-good to continue from
        checkpoint_dir=cp,
        output_dir=out,
        runner=runner,
    )
    assert res.chain_intact is False and res.ok is False
    assert runner.deleted == []  # never touched the chain


def test_revert_fails_closed_when_delete_fails(tmp_path, monkeypatch):
    _patch_locate(monkeypatch)
    out, cp = _chain(tmp_path)
    runner = FakeRunner(
        ["virtnbdbackup.0", "virtnbdbackup.1"], fail_delete={"virtnbdbackup.1"}
    )

    res = recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=["virtnbdbackup.0"],
        checkpoint_dir=cp,
        output_dir=out,
        runner=runner,
    )
    assert res.chain_intact is False
    # Store/.cpt left as-is (not restored) so the next run's full-abandon cleans up.
    assert (cp / "virtnbdbackup.1.xml").exists()


def test_revert_fails_closed_when_host_unreachable(tmp_path, monkeypatch):
    _patch_locate(monkeypatch, locatable=False)
    out, cp = _chain(tmp_path)
    res = recovery.revert_leaf_checkpoint(
        [_hv()],
        _UUID,
        baseline_checkpoints=["virtnbdbackup.0"],
        checkpoint_dir=cp,
        output_dir=out,
        runner=FakeRunner([]),
    )
    assert res.chain_intact is False and res.ok is False


# ---- _last_job_broken consults chain_intact ---------------------------------


def _mgr_with_store(tmp_path):
    cfg = AppConfig(
        repositories={"repositories": [{"name": "p", "dir": str(tmp_path / "repo")}]},
    )
    return JobManager(lambda: cfg)


def _put(
    store: JobStore, status, *, chain_intact=None, created_at="2024-01-01T00:00:00"
):
    store.upsert(
        {
            "id": f"j-{created_at}",
            "uuid": _UUID,
            "kind": "backup",
            "level": "inc",
            "status": status,
            "created_at": created_at,
            "chain_intact": chain_intact,
        }
    )


def test_last_job_broken_respects_chain_intact(tmp_path):
    jm = _mgr_with_store(tmp_path)
    store = jm._job_store()
    assert store is not None

    # A reverted cancel (chain_intact) is NOT broken → next backup continues inc.
    _put(store, "cancelled", chain_intact=1, created_at="2024-01-03T00:00:00")
    assert jm._last_job_broken(_UUID) is False

    # A plain cancel (revert failed / not attempted) IS broken → next is a full.
    _put(store, "cancelled", chain_intact=None, created_at="2024-01-04T00:00:00")
    assert jm._last_job_broken(_UUID) is True

    # A failure is broken, unless the run took its own work back (RBD).
    _put(store, "failed", created_at="2024-01-05T00:00:00")
    assert jm._last_job_broken(_UUID) is True
    _put(store, "failed", chain_intact=1, created_at="2024-01-05T12:00:00")
    assert jm._last_job_broken(_UUID) is False

    # A clean success is not broken.
    _put(store, "succeeded", created_at="2024-01-06T00:00:00")
    assert jm._last_job_broken(_UUID) is False
