"""Runs against the lab's file-disk guests (`sudo make -C scripts guests`), as
root: set NC_BACKUP_LAB=qcow. Skipped otherwise. The browse test also needs the
nbd module (`make -C scripts nbd`): NC_BACKUP_LAB=qcow,nbd. With `ssh` in the
list the job tests run a second time with the host reached as root@localhost, as
a remote hypervisor is (`make -C scripts ssh`; NC_BACKUP_ROOT as given to make)."""

import asyncio
import pathlib
import shutil
import subprocess

import pytest
from .labenv import LAB, needs_nbd, virsh

from nc_backup.config import AppConfig
from nc_backup.jobs.manager import JobManager
from nc_backup.repository.mount import MountManager

pytestmark = pytest.mark.skipif(
    "qcow" not in LAB, reason="needs the lab's file-disk guests (NC_BACKUP_LAB=qcow)"
)

QCOW_OFF = "cafe0000-0000-4000-8000-000000000011"
QCOW_ON = "cafe0000-0000-4000-8000-000000000012"
QCOW_TWO = "cafe0000-0000-4000-8000-000000000013"
RESTORE_POOL = "lab-restore"


def _config(tmp_path, hypervisor: dict, vm: dict, **config) -> AppConfig:
    return AppConfig(
        config=config,
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[{"name": "lab", "hypervisors": [hypervisor], "vms": [vm]}],
    )


async def _backups(jm: JobManager, cfg: AppConfig, *levels: str | None) -> list:
    cluster = cfg.clusters[0]
    jobs = []
    for level in levels:
        job = await jm.submit_backup(cluster, cluster.vms[0], level)
        await job.done.wait()
        jobs.append(job)
    return jobs


def _succeeded(*jobs) -> None:
    for job in jobs:
        assert (job.status, job.error) == ("succeeded", None), job.lines[-10:]


def _drop_checkpoints(uuid: str) -> None:
    """Leave the guest without virtnbdbackup's checkpoints, newest first."""
    names = virsh("checkpoint-list", uuid, "--name", "--topological").stdout.split()
    for name in reversed(names):
        virsh("checkpoint-delete", uuid, name)


def test_copy_of_a_shut_off_guest(tmp_path, hypervisor):
    """A shut off guest gets an offline copy, which verifies, and stays shut off."""
    cfg = _config(tmp_path, hypervisor, {"uuid": QCOW_OFF})
    jm = JobManager(lambda: cfg)

    async def scenario():
        (copy,) = await _backups(jm, cfg, "copy")
        verify = await jm.submit_verify(cfg.clusters[0], cfg.clusters[0].vms[0])
        await verify.done.wait()
        return copy, verify

    copy, verify = asyncio.run(scenario())
    _succeeded(copy, verify)
    assert copy.level == "copy"
    assert (copy.output_dir / "vda.copy.data").stat().st_size > 0
    assert virsh("domstate", QCOW_OFF).stdout.strip() == "shut off"


def test_full_inc_and_restore(tmp_path, hypervisor):
    """Full, a write to the data disk, incremental. A restore job defines a
    copy of the VM in the restore pool, shut off, whose data disk equals the
    source (nothing in the guest writes to it)."""
    cfg = _config(tmp_path, hypervisor, {"uuid": QCOW_TWO, "name": "qcow-twodisk"})
    jm = JobManager(lambda: cfg)
    domains_before = set(virsh("list", "--all", "--name").stdout.split())
    target = pathlib.Path("/var/lib/libvirt/images", RESTORE_POOL, QCOW_TWO)

    async def scenario():
        (full,) = await _backups(jm, cfg, "full")
        # Through qemu, so the write lands in the dirty bitmap.
        written = virsh(
            "qemu-monitor-command",
            QCOW_TWO,
            "--hmp",
            'qemu-io -d /machine/peripheral/virtio-disk1/virtio-backend "write -P 0x5a 1M 64k"',
        )
        (inc,) = await _backups(jm, cfg, None)
        verify = await jm.submit_verify(cfg.clusters[0], cfg.clusters[0].vms[0])
        await verify.done.wait()
        restore = await jm.submit_restore(
            cfg.clusters[0], cfg.clusters[0].vms[0], pool=RESTORE_POOL
        )
        await restore.done.wait()
        return written, full, inc, verify, restore

    try:
        written, full, inc, verify, restore = asyncio.run(scenario())
        # The monitor reports a refused write on stdout, with exit status 0.
        assert (written.returncode, written.stdout.strip()) == (0, ""), written
        _succeeded(full, inc, verify, restore)
        chain = full.output_dir
        assert (full.level, inc.level, inc.output_dir) == ("full", "inc", chain)
        files = {f.name for f in chain.glob("*.data")}
        assert {
            "vda.full.data",
            "vdb.full.data",
            "vdb.inc.virtnbdbackup.1.data",
        } <= files
        assert (chain / "vdb.inc.virtnbdbackup.1.data").stat().st_size > 64 * 1024

        (copy,) = set(virsh("list", "--all", "--name").stdout.split()) - domains_before
        assert copy.startswith("qcow-twodisk-restored-")
        assert virsh("domstate", copy).stdout.strip() == "shut off"
        disks = dict(
            line.split()[:2]
            for line in virsh("domblklist", copy).stdout.splitlines()[2:]
            if line.strip()
        )
        assert set(disks) == {"vda", "vdb"}
        assert all(pathlib.Path(p).parent == target for p in disks.values()), disks
        source = "/var/lib/libvirt/images/qcow-twodisk-vdb.qcow2"
        compare = subprocess.run(
            ["qemu-img", "compare", "-U", source, disks["vdb"]],
            capture_output=True,
            text=True,
        )
        assert compare.returncode == 0, compare.stdout + compare.stderr
    finally:
        for domain in (
            set(virsh("list", "--all", "--name").stdout.split()) - domains_before
        ):
            virsh("undefine", domain)
        shutil.rmtree(target, ignore_errors=True)
        _drop_checkpoints(QCOW_TWO)
    assert virsh("domstate", QCOW_TWO).stdout.strip() == "running"


@needs_nbd
def test_browse_a_backup(tmp_path):
    """The running one-disk guest's full backup mounts through MountManager and
    its filesystems list."""
    cfg = _config(
        tmp_path,
        {"name": "local", "uri": "qemu:///system"},
        {"uuid": QCOW_ON},
        system={
            "mount_dir": str(tmp_path / "mnt"),
            "mount_nbd_first": 15,
            "mount_nbd_last": 15,
        },
    )

    async def backup_and_browse():
        jm = JobManager(lambda: cfg)
        (full,) = await _backups(jm, cfg, "full")
        chain = full.output_dir
        mounts = MountManager(lambda: cfg, jm)
        summary = await mounts.open(
            tmp_path / "repo", QCOW_ON, chain.parent.name, chain.name
        )
        session = mounts._sessions[summary["id"]]
        try:
            await session.open_task
            listing = [
                mounts.ls(session.id, root["name"])
                for root in session.summary()["roots"]
            ]
            return full, session.detail(), listing
        finally:
            await mounts.close(session.id)

    try:
        full, mount, listing = asyncio.run(backup_and_browse())
        _succeeded(full)
        assert mount["status"] == "ready", mount["log"][-10:]
        assert mount["roots"] and any(entry["entries"] for entry in listing)
    finally:
        _drop_checkpoints(QCOW_ON)
    assert subprocess.run(
        ["lsblk", "-bno", "SIZE", "/dev/nbd15"], capture_output=True, text=True
    ).stdout.split()[:1] == ["0"]
