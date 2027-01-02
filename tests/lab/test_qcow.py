"""Runs against the lab's file-disk guests (`sudo make -C scripts guests`), as
root: set NC_BACKUP_LAB=qcow. Skipped otherwise. The browse test also needs the
nbd module (`make -C scripts nbd`): NC_BACKUP_LAB=qcow,nbd. With `ssh` in the
list the job tests run a second time with the host reached as root@localhost, as
a remote hypervisor is (`make -C scripts ssh`; NC_BACKUP_ROOT as given to make)."""

import asyncio
import os
import pathlib
import re
import shutil
import signal
import subprocess
import time

import pytest
from .labenv import LAB, needs_nbd, virsh

from nc_backup.config import AppConfig
from nc_backup.jobs import engine
from nc_backup.jobs.changes import Changes, NicChoice
from nc_backup.jobs.manager import JobManager
from nc_backup.repository import catalog
from nc_backup.repository.mount import MountManager

pytestmark = pytest.mark.skipif(
    "qcow" not in LAB, reason="needs the lab's file-disk guests (NC_BACKUP_LAB=qcow)"
)

QCOW_OFF = "cafe0000-0000-4000-8000-000000000011"
QCOW_ON = "cafe0000-0000-4000-8000-000000000012"
QCOW_TWO = "cafe0000-0000-4000-8000-000000000013"
RESTORE_POOL = "lab-restore"
NAMED = "qcow-twodisk-named"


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


def test_copy_compressed_in_small_chunks_restores_equal(tmp_path, hypervisor):
    """A copy compressed in 64 KiB frames, so an extent takes many: it
    verifies, and restores to a disk equal to the shut off guest's."""
    settings = {"compress": True, "compress_chunk_size": 65536}
    cfg = _config(tmp_path, hypervisor, {"uuid": QCOW_OFF, **settings})
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    target = pathlib.Path("/var/lib/libvirt/images", RESTORE_POOL, QCOW_OFF)
    assert not target.exists(), f"{target} is not this test's to remove"

    async def scenario():
        (copy,) = await _backups(jm, cfg, "copy")
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        restore = await jm.submit_restore(
            cluster, cluster.vms[0], pool=RESTORE_POOL, mode="files_only"
        )
        await restore.done.wait()
        return copy, verify, restore

    try:
        copy, verify, restore = asyncio.run(scenario())
        _succeeded(copy, verify, restore)
        argv = next(c["argv"] for c in copy.commands if "--chunk-size" in c["argv"])
        assert argv[argv.index("--chunk-size") + 1] == "65536"
        assert catalog.read_chain_meta(copy.output_dir)["compress_chunk_size"] == 65536
        header = (copy.output_dir / "vda.copy.data").read_bytes()[:4096]
        assert re.search(rb'"compressed": (\w+)', header).group(1) != b"false"
        source = virsh("domblklist", QCOW_OFF).stdout.splitlines()[2].split()[1]
        restored = target / pathlib.Path(source).name
        compare = subprocess.run(
            ["qemu-img", "compare", source, str(restored)],
            capture_output=True,
            text=True,
        )
        assert compare.returncode == 0, compare.stdout + compare.stderr
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _write_data_disk(pattern: str, at: str) -> None:
    """64 KiB of `pattern` at `at` on the two-disk guest's data disk. Through
    qemu, so the write lands in the dirty bitmap."""
    written = virsh(
        "qemu-monitor-command",
        QCOW_TWO,
        "--hmp",
        "qemu-io -d /machine/peripheral/virtio-disk1/virtio-backend "
        f'"write -P {pattern} {at} 64k"',
    )
    # The monitor reports a refused write on stdout, with exit status 0.
    assert (written.returncode, written.stdout.strip()) == (0, ""), written


def test_full_inc_and_restore(tmp_path, hypervisor):
    """Full, a write to the data disk, incremental. A restore job defines a
    copy of the VM in the restore pool and starts it as asked; its data disk
    equals the source (nothing in the guest writes to it). A copy not asked
    to start is shut off."""
    cfg = _config(tmp_path, hypervisor, {"uuid": QCOW_TWO, "name": "qcow-twodisk"})
    jm = JobManager(lambda: cfg)
    domains_before = set(virsh("list", "--all", "--name").stdout.split())
    target = pathlib.Path("/var/lib/libvirt/images", RESTORE_POOL, QCOW_TWO)

    async def scenario():
        (full,) = await _backups(jm, cfg, "full")
        _write_data_disk("0x5a", "1M")
        (inc,) = await _backups(jm, cfg, None)
        verify = await jm.submit_verify(cfg.clusters[0], cfg.clusters[0].vms[0])
        await verify.done.wait()
        restore = await jm.submit_restore(
            cfg.clusters[0],
            cfg.clusters[0].vms[0],
            pool=RESTORE_POOL,
            changes=Changes(start=True),
        )
        await restore.done.wait()
        return full, inc, verify, restore

    async def named_copy():
        # Under a name of its own, its NIC on the host's bridge with the
        # address the guest has.
        changes = Changes(
            name=NAMED, nics=(NicChoice(0, bridge="virbr0", keep_mac=True),)
        )
        job = await jm.submit_restore(
            cfg.clusters[0], cfg.clusters[0].vms[0], pool=RESTORE_POOL, changes=changes
        )
        await job.done.wait()
        return job

    try:
        full, inc, verify, restore = asyncio.run(scenario())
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
        assert virsh("domstate", copy).stdout.strip() == "running"
        virsh("destroy", copy)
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
        # virtnbdrestore writes over no file: the first copy goes first.
        virsh("undefine", copy)
        shutil.rmtree(target)
        named = asyncio.run(named_copy())
        assert (named.status, named.error) == ("succeeded", None), named.lines[-10:]
        nic = virsh("domiflist", NAMED).stdout.splitlines()[2].split()
        mac = virsh("domiflist", QCOW_TWO).stdout.splitlines()[2].split()[4]
        assert nic[1:3] == ["bridge", "virbr0"] and nic[4] == mac, nic
        assert virsh("domstate", NAMED).stdout.strip() == "shut off"
    finally:
        # Only this test's own copies, not a domain made meanwhile.
        for domain in (
            set(virsh("list", "--all", "--name").stdout.split()) - domains_before
        ):
            if domain == NAMED or domain.startswith("qcow-twodisk-restored-"):
                virsh("destroy", domain)
                virsh("undefine", domain)
        shutil.rmtree(target, ignore_errors=True)
        _drop_checkpoints(QCOW_TWO)
    assert virsh("domstate", QCOW_TWO).stdout.strip() == "running"


@needs_nbd
def test_compression_switched_within_a_chain(tmp_path):
    """Plain full, compressed incremental, plain incremental, a write to the
    data disk before each increment: one chain, which verifies, and restores
    and maps to a data disk equal to the source."""
    hypervisor = {"name": "local", "uri": "qemu:///system"}
    cfg = _config(tmp_path, hypervisor, {"uuid": QCOW_TWO, "name": "qcow-twodisk"})
    cluster = cfg.clusters[0]
    vm = cluster.vms[0]
    jm = JobManager(lambda: cfg)
    domains_before = set(virsh("list", "--all", "--name").stdout.split())
    target = pathlib.Path("/var/lib/libvirt/images", RESTORE_POOL, QCOW_TWO)
    source = "/var/lib/libvirt/images/qcow-twodisk-vdb.qcow2"

    async def scenario():
        jobs = await _backups(jm, cfg, "full")
        for compress, pattern, at in ((True, "0x5a", "1M"), (False, "0xa5", "2M")):
            _write_data_disk(pattern, at)
            vm.compress = compress
            jobs += await _backups(jm, cfg, None)
        verify = await jm.submit_verify(cluster, vm)
        await verify.done.wait()
        restore = await jm.submit_restore(cluster, vm, pool=RESTORE_POOL)
        await restore.done.wait()
        return *jobs, verify, restore

    mapper = None
    try:
        full, packed, plain, verify, restore = asyncio.run(scenario())
        _succeeded(full, packed, plain, verify, restore)
        chain = full.output_dir
        assert [j.level for j in (full, packed, plain)] == ["full", "inc", "inc"]
        assert packed.output_dir == plain.output_dir == chain
        files = catalog.chain_data_files(
            tmp_path / "repo", QCOW_TWO, chain.parent.name, chain.name, "vdb"
        )
        assert [f.name for f in files] == [
            "vdb.full.data",
            "vdb.inc.virtnbdbackup.1.data",
            "vdb.inc.virtnbdbackup.2.data",
        ]
        # Each file's header says how it is stored.
        stored = [
            re.search(rb'"compressed": (\w+)', f.read_bytes()[:4096]).group(1)
            for f in files
        ]
        assert stored[0] == stored[2] == b"false" and stored[1] != b"false", stored

        (copy,) = set(virsh("list", "--all", "--name").stdout.split()) - domains_before
        restored = next(target.glob("*vdb*"))
        for image, fmt in ((str(restored), "qcow2"), ("/dev/nbd15", "raw")):
            if fmt == "raw":  # the chain's data disk, mapped as a mount maps it
                argv = engine.build_map_argv(
                    cfg.config.runner.map_command,
                    chain,
                    image,
                    disk="vdb",
                    listen_port=10915,
                    backup_dir=tmp_path / "repo",
                    uuid=QCOW_TWO,
                )
                mapper = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                log = []
                for line in mapper.stdout:
                    log.append(line)
                    if "Done mapping backup image" in line:
                        break
                else:
                    pytest.fail("virtnbdmap ended early: " + "".join(log[-10:]))
                for _ in range(100):  # the kernel publishes the size a moment later
                    size = subprocess.run(
                        ["lsblk", "-bndo", "SIZE", image],
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    if size not in ("", "0"):
                        break
                    time.sleep(0.1)
            compare = subprocess.run(
                ["qemu-img", "compare", "-U", "-f", "qcow2", "-F", fmt, source, image],
                capture_output=True,
                text=True,
            )
            assert compare.returncode == 0, (image, compare.stdout + compare.stderr)
    finally:
        if mapper is not None:
            os.killpg(mapper.pid, signal.SIGTERM)
            mapper.wait(timeout=30)
            subprocess.run(["qemu-nbd", "-d", "/dev/nbd15"], capture_output=True)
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
