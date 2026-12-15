"""Runs against the lab's Ceph cluster (`sudo make -C scripts ceph`), as root:
set NC_BACKUP_LAB=ceph. Skipped otherwise. The browse test also needs the nbd
module (`make -C scripts nbd`): NC_BACKUP_LAB=ceph,nbd."""

import asyncio
import hashlib
import json
import os
import re
import signal
import subprocess
import time

import pytest

from nc_backup import catalog, discovery, rbd, rbddiff, rbdmap
from nc_backup.config import AppConfig, Hypervisor
from nc_backup.jobs import JobManager
from nc_backup.mount import MountManager

pytestmark = pytest.mark.skipif(
    "ceph" not in os.environ.get("NC_BACKUP_LAB", "").split(","),
    reason="needs the lab's Ceph cluster (NC_BACKUP_LAB=ceph)",
)

GUEST_RBD = "cafe0000-0000-4000-8000-000000000005"


def test_snapshot_and_export_of_a_guest_disk(tmp_path):
    hv = Hypervisor(name="local", uri="qemu:///system")
    disks = discovery.list_disks(hv, GUEST_RBD)
    assert [(d.dev, d.type, d.problem) for d in disks] == [
        ("vda", "network", None),
        ("vdb", "network", None),
    ]
    image = disks[1].rbd  # the data disk: nothing writes to it

    def run(args: list[str]) -> bytes:
        argv = rbd.host_argv(image, args)
        return subprocess.run(argv, check=True, capture_output=True, timeout=120).stdout

    def snaps() -> list[str]:
        return rbd.parse_snap_names(run(rbd.snap_ls(image)).decode())

    first, second = rbd.snap_name("labtest", 0), rbd.snap_name("labtest", 1)
    assert rbd.parse_du_bytes(run(rbd.du(image)).decode()) > 0
    try:
        run(rbd.snap_create(image, first))
        assert first in snaps()
        full = tmp_path / "vdb.full.data"
        full.write_bytes(run(rbd.export_diff(image, first)))
        diff = rbddiff.read(full)
        assert (diff.from_snap, diff.to_snap) == (None, first)
        assert 0 < diff.data_bytes <= diff.size

        assert rbd.parse_diff_bytes(run(rbd.diff(image, first)).decode()) == 0
        run(rbd.snap_create(image, second))
        inc = tmp_path / "vdb.inc.data"
        inc.write_bytes(run(rbd.export_diff(image, second, first)))
        diff = rbddiff.read(inc)
        assert (diff.from_snap, diff.to_snap) == (first, second)
        assert not diff.extents
    finally:
        for snap in (first, second):
            subprocess.run(
                rbd.host_argv(image, rbd.snap_rm(image, snap)), capture_output=True
            )
    assert not [s for s in snaps() if s.startswith(rbd.SNAP_PREFIX)]
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


def _rbd(image: rbd.Image, args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        rbd.host_argv(image, args), capture_output=True, timeout=300, **kwargs
    )


def test_backup_job_and_restore_by_hand(tmp_path):
    """Full then incremental of the running two-disk guest (no guest agent, so
    it is suspended for the snapshots), then the documented manual restore:
    `rbd import-diff` every file into a new image, which must equal the source
    at the newest snapshot."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [{"name": "local", "uri": "qemu:///system"}],
                "vms": [{"uuid": GUEST_RBD}],
            }
        ],
    )
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]

    async def backup():
        job = await jm.submit_backup(cluster, cluster.vms[0], None)
        await job.done.wait()
        return job

    async def scenario():
        full = await backup()
        inc = await backup()
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        return full, inc, verify

    full, inc, verify = asyncio.run(scenario())
    chain = full.output_dir
    images = full.rbd.disks
    anchor = rbd.snap_name(chain.name, 1)
    scratch = {
        dev: rbd.Image(image.pool, f"labtest-restore-{dev}", auth=image.auth)
        for dev, image in images.items()
    }
    try:
        for job in (full, inc, verify):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        assert (full.level, inc.level, inc.output_dir) == ("full", "inc", chain)
        assert any("VM is suspended" in line for line in full.lines)
        state = subprocess.run(
            ["virsh", "-c", "qemu:///system", "domstate", GUEST_RBD],
            capture_output=True,
            text=True,
        )
        assert state.stdout.strip() == "running"
        for dev, image in images.items():
            names = rbd.parse_snap_names(
                _rbd(image, rbd.snap_ls(image)).stdout.decode()
            )
            assert [n for n in names if n.startswith(rbd.SNAP_PREFIX)] == [anchor]
            files = catalog.chain_data_files(
                tmp_path / "repo", GUEST_RBD, chain.parent.name, chain.name, dev
            )
            assert [f.name for f in files] == [
                f"{dev}.full.data",
                f"{dev}.inc.ncbackup.1.data",
            ]
            size = rbddiff.read(files[-1]).size
            _rbd(
                scratch[dev],
                ["create", "--size", f"{size}B", scratch[dev].spec],
                check=True,
            )
            for f in files:
                with f.open("rb") as data:
                    _rbd(
                        scratch[dev],
                        ["import-diff", "-", scratch[dev].spec],
                        stdin=data,
                        check=True,
                    )
            restored = _rbd(
                scratch[dev], ["export", scratch[dev].spec, "-"], check=True
            )
            source = _rbd(image, ["export", f"{image.spec}@{anchor}", "-"], check=True)
            assert len(source.stdout) == size
            assert (
                hashlib.sha256(restored.stdout).digest()
                == hashlib.sha256(source.stdout).digest()
            )
    finally:
        for dev, image in images.items():
            _rbd(scratch[dev], ["snap", "purge", scratch[dev].spec])
            _rbd(scratch[dev], ["rm", scratch[dev].spec])
            for point in (0, 1):
                _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, point)))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


def _virsh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["virsh", "-c", "qemu:///system", *args], capture_output=True, text=True
    )


def test_restore_job(tmp_path):
    """Full then incremental, then a restore job: both disks land in new images
    equal to the source at the newest snapshot, and a copy of the VM is defined
    on them, not started. A `redefine` restore is refused by libvirt while the
    VM exists, and leaves no image behind."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [{"name": "local", "uri": "qemu:///system"}],
                "vms": [{"uuid": GUEST_RBD, "name": "guest-rbd"}],
            }
        ],
    )
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    domains_before = set(_virsh("list", "--all", "--name").stdout.split())

    async def scenario():
        vm = cluster.vms[0]
        jobs = [await jm.submit_backup(cluster, vm, None)]
        await jobs[-1].done.wait()
        jobs.append(await jm.submit_backup(cluster, vm, None))
        await jobs[-1].done.wait()
        for redefine in (False, True):
            jobs.append(await jm.submit_restore(cluster, vm, redefine=redefine))
            await jobs[-1].done.wait()
        return jobs

    full, inc, restore, refused = asyncio.run(scenario())
    chain, images = full.output_dir, full.rbd.disks
    anchor = rbd.snap_name(chain.name, 1)
    new_domains = set(_virsh("list", "--all", "--name").stdout.split()) - domains_before
    restored: dict[str, rbd.Image] = {}
    try:
        for job in (full, inc, restore):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        assert refused.status == "failed" and "virsh define" in refused.error
        (name,) = new_domains
        guest = "guest-rbd"
        assert name.startswith(f"{guest}{rbd.RESTORE_TAG}")
        xml = _virsh("dumpxml", name).stdout
        assert "<mac address=" in xml  # libvirt's own, not the guest's
        assert not set(re.findall("<mac address='(.*?)'", xml)) & set(
            re.findall("<mac address='(.*?)'", _virsh("dumpxml", guest).stdout)
        )
        assert _virsh("domstate", name).stdout.strip() == "shut off"
        assert _virsh("domstate", GUEST_RBD).stdout.strip() == "running"
        restored = {
            d.dev: d.rbd for d in discovery.parse_disks(xml) if d.rbd is not None
        }
        assert restored.keys() == images.keys()
        pool = _rbd(images["vda"], ["ls", images["vda"].pool]).stdout.decode()
        assert sorted(n for n in pool.split() if rbd.RESTORE_TAG in n) == sorted(
            image.name for image in restored.values()
        )
        for dev, image in images.items():
            new = restored[dev]
            assert (new.pool, new.name) == (
                image.pool,
                image.name + name.removeprefix(guest),
            )
            assert _rbd(new, rbd.snap_ls(new)).stdout.strip() in (b"", b"[]")
            copy = _rbd(new, ["export", new.spec, "-"], check=True)
            source = _rbd(image, ["export", f"{image.spec}@{anchor}", "-"], check=True)
            assert source.stdout and (
                hashlib.sha256(copy.stdout).digest()
                == hashlib.sha256(source.stdout).digest()
            )
    finally:
        for name in new_domains:
            _virsh("undefine", name)
        for dev, image in images.items():
            if dev in restored:
                _rbd(restored[dev], rbd.remove(restored[dev]))
            for point in (0, 1):
                _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, point)))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


@pytest.mark.skipif(
    "nbd" not in os.environ.get("NC_BACKUP_LAB", "").split(","),
    reason="needs /dev/nbd15 (NC_BACKUP_LAB=ceph,nbd)",
)
def test_browse_a_backup(tmp_path):
    """The root disk's chain, mapped with rbdmap, reads back as the image at
    its snapshot; through MountManager its filesystems mount and list."""
    cfg = AppConfig(
        config={
            "system": {
                "mount_dir": str(tmp_path / "mnt"),
                "mount_nbd_first": 15,
                "mount_nbd_last": 15,
            }
        },
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [{"name": "local", "uri": "qemu:///system"}],
                "vms": [{"uuid": GUEST_RBD, "disks": ["vda"]}],
            }
        ],
    )
    cluster = cfg.clusters[0]

    async def backup_and_browse():
        jm = JobManager(lambda: cfg)
        jobs = []
        for _ in range(2):
            job = await jm.submit_backup(cluster, cluster.vms[0], None)
            await job.done.wait()
            jobs.append(job)
        chain = jobs[0].output_dir
        mounts = MountManager(lambda: cfg, jm)
        summary = await mounts.open(
            tmp_path / "repo", GUEST_RBD, chain.parent.name, chain.name
        )
        session = mounts._sessions[summary["id"]]
        try:
            await session.open_task
            listing = [
                mounts.ls(session.id, root["name"])
                for root in session.summary()["roots"]
            ]
            return jobs, session.detail(), listing
        finally:
            await mounts.close(session.id)

    jobs, mount, listing = asyncio.run(backup_and_browse())
    chain = jobs[0].output_dir
    image = jobs[0].rbd.disks["vda"]
    anchor = rbd.snap_name(chain.name, 1)
    mapper = None
    try:
        assert [(j.status, j.error) for j in jobs] == [("succeeded", None)] * 2
        assert mount["status"] == "ready", mount["log"][-10:]
        assert mount["roots"] and any(entry["entries"] for entry in listing)

        files = catalog.chain_data_files(
            tmp_path / "repo", GUEST_RBD, chain.parent.name, chain.name, "vda"
        )
        mapper = subprocess.Popen(
            rbdmap.argv(files, "/dev/nbd15", 10915), stdout=subprocess.PIPE, text=True
        )
        assert rbdmap.DONE in json.loads(mapper.stdout.readline())["message"]
        size = rbddiff.read(files[-1]).size
        for _ in range(100):  # the kernel publishes the size a moment later
            with open("/dev/nbd15", "rb") as device:
                if device.seek(0, os.SEEK_END) == size:
                    device.seek(0)
                    mapped = hashlib.sha256(device.read()).digest()
                    break
            time.sleep(0.1)
        else:
            pytest.fail("/dev/nbd15 never got the image's size")
        source = _rbd(image, ["export", f"{image.spec}@{anchor}", "-"], check=True)
        assert len(source.stdout) == size
        assert mapped == hashlib.sha256(source.stdout).digest()
    finally:
        if mapper is not None:
            mapper.send_signal(signal.SIGTERM)
            mapper.wait(timeout=30)
        for point in (0, 1):
            _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, point)))
    assert subprocess.run(
        ["lsblk", "-bno", "SIZE", "/dev/nbd15"], capture_output=True, text=True
    ).stdout.split()[:1] == ["0"]
