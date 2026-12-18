"""Runs against the lab's Ceph cluster and its RBD guests (`sudo make -C
scripts ceph`), as root: set NC_BACKUP_LAB=ceph. Skipped otherwise. The browse
test also needs the nbd module (`make -C scripts nbd`): NC_BACKUP_LAB=ceph,nbd.
With `ssh` in the list the job tests run a second time with the host reached as
root@localhost, as a remote hypervisor is (`make -C scripts ssh`;
NC_BACKUP_ROOT as given to make)."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
import types
import xml.etree.ElementTree as ET

import pytest
from .labenv import LAB, needs_nbd
from .labenv import virsh as _virsh

from nc_backup.ceph import rbd, rbddiff, rbdmap
from nc_backup.config import AppConfig, Hypervisor
from nc_backup.hypervisor import discovery
from nc_backup.jobs.manager import JobManager
from nc_backup.repository import catalog
from nc_backup.repository.mount import MountManager
from nc_backup.routers import common

pytestmark = pytest.mark.skipif(
    "ceph" not in LAB, reason="needs the lab's Ceph cluster (NC_BACKUP_LAB=ceph)"
)

RBD_OFF = "cafe0000-0000-4000-8000-000000000021"
RBD_ON = "cafe0000-0000-4000-8000-000000000022"
RBD_TWO = "cafe0000-0000-4000-8000-000000000023"
OTHER_POOL = "libvirt-restore"  # the lab's second pool, also a libvirt rbd pool


def test_snapshot_and_export_of_a_guest_disk(tmp_path):
    hv = Hypervisor(name="local", uri="qemu:///system")
    disks = discovery.list_disks(hv, RBD_TWO)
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


# A test taking `compress` runs on plain and on compressed backups.
both_ways = pytest.mark.parametrize("compress", [False, True], ids=["plain", "zstd"])


@both_ways
def test_backup_job_and_restore_by_hand(tmp_path, hypervisor, compress):
    """Full then incremental of the running two-disk guest (no guest agent, so
    it is suspended for the snapshots), then the documented manual restore:
    `rbd import-diff` every file, through `zstd -dc` when compressed, into a
    new image, which must equal the source at the newest snapshot."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [hypervisor],
                "vms": [{"uuid": RBD_TWO, "compress": compress}],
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
            ["virsh", "-c", "qemu:///system", "domstate", RBD_TWO],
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
                tmp_path / "repo", RBD_TWO, chain.parent.name, chain.name, dev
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
                    assert rbddiff.is_compressed(data) is compress
                    unpack = subprocess.Popen(
                        ["zstd", "-dc"] if compress else ["cat"],
                        stdin=data,
                        stdout=subprocess.PIPE,
                    )
                    _rbd(
                        scratch[dev],
                        ["import-diff", "-", scratch[dev].spec],
                        stdin=unpack.stdout,
                        check=True,
                    )
                    assert unpack.wait() == 0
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


def test_backup_of_a_shut_off_guest(tmp_path, hypervisor):
    """A shut off guest is snapshotted as it is: no freeze, no suspend, and it
    stays shut off. Its unchanged disk gives an incremental without data."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {"name": "lab", "hypervisors": [hypervisor], "vms": [{"uuid": RBD_OFF}]}
        ],
    )
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]

    async def backups():
        jobs = []
        for _ in range(2):
            job = await jm.submit_backup(cluster, cluster.vms[0], None)
            await job.done.wait()
            jobs.append(job)
        return jobs

    full, inc = asyncio.run(backups())
    chain = full.output_dir
    image = full.rbd.disks["vda"]
    try:
        for job in (full, inc):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        assert (full.level, inc.level, inc.output_dir) == ("full", "inc", chain)
        assert not any("guest agent" in line for line in full.lines + inc.lines)
        assert _virsh("domstate", RBD_OFF).stdout.strip() == "shut off"
        assert not rbddiff.read(chain / "vda.inc.ncbackup.1.data").extents
        snaps = rbd.parse_snap_names(_rbd(image, rbd.snap_ls(image), text=True).stdout)
        assert [s for s in snaps if s.startswith(rbd.SNAP_PREFIX)] == [
            rbd.snap_name(chain.name, 1)
        ]
    finally:
        for point in (0, 1):
            _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, point)))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


@both_ways
def test_restore_job(tmp_path, hypervisor, compress):
    """Full then incremental, then a restore job: both disks land in new images
    equal to the source at the newest snapshot, and a copy of the VM is defined
    on them, not started. A `redefine` restore is refused by libvirt while the
    VM exists, and leaves no image behind."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [hypervisor],
                "vms": [{"uuid": RBD_TWO, "name": "rbd-twodisk", "compress": compress}],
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
        for request in (
            {},
            {"redefine": True},
            {"pool": OTHER_POOL, "mode": "files_only", "disks": ["vdb"]},
        ):
            jobs.append(await jm.submit_restore(cluster, vm, **request))
            await jobs[-1].done.wait()
        pools = await jm.list_pools(cluster.hypervisors[0], "rbd")
        return *jobs, pools

    full, inc, restore, refused, elsewhere, pools = asyncio.run(scenario())
    chain, images = full.output_dir, full.rbd.disks
    anchor = rbd.snap_name(chain.name, 1)
    new_domains = set(_virsh("list", "--all", "--name").stdout.split()) - domains_before
    restored: dict[str, rbd.Image] = {}
    other = rbd.Image(OTHER_POOL, "x", auth=images["vdb"].auth)
    try:
        for job in (full, inc, restore, elsewhere):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        # The libvirt rbd pools are the choices; the other one took vdb alone.
        assert {(p.name, p.path) for p in pools if p.active} >= {
            (images["vdb"].pool, images["vdb"].pool),
            (OTHER_POOL, OTHER_POOL),
        }
        (moved,) = _rbd(other, ["ls", OTHER_POOL]).stdout.decode().split()
        assert moved.startswith(f"{images['vdb'].name}{rbd.RESTORE_TAG}")
        other = rbd.Image(OTHER_POOL, moved, auth=other.auth)
        assert (
            hashlib.sha256(
                _rbd(other, ["export", other.spec, "-"], check=True).stdout
            ).digest()
            == hashlib.sha256(
                _rbd(
                    images["vdb"],
                    [
                        "export",
                        f"{images['vdb'].spec}@{rbd.snap_name(chain.name, 1)}",
                        "-",
                    ],
                    check=True,
                ).stdout
            ).digest()
        )
        assert refused.status == "failed" and "virsh define" in refused.error
        (name,) = new_domains
        guest = "rbd-twodisk"
        assert name.startswith(f"{guest}{rbd.RESTORE_TAG}")
        xml = _virsh("dumpxml", name).stdout
        assert "<mac address=" in xml  # libvirt's own, not the guest's
        assert not set(re.findall("<mac address='(.*?)'", xml)) & set(
            re.findall("<mac address='(.*?)'", _virsh("dumpxml", guest).stdout)
        )
        assert _virsh("domstate", name).stdout.strip() == "shut off"
        assert _virsh("domstate", RBD_TWO).stdout.strip() == "running"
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
        for name in _rbd(other, ["ls", OTHER_POOL]).stdout.decode().split():
            if name.startswith(f"{images['vdb'].name}{rbd.RESTORE_TAG}"):
                leftover = rbd.Image(OTHER_POOL, name, auth=other.auth)
                _rbd(leftover, rbd.remove(leftover))
        for dev, image in images.items():
            if dev in restored:
                _rbd(restored[dev], rbd.remove(restored[dev]))
            for point in (0, 1):
                _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, point)))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


def test_a_host_without_the_vms_ceph_secret_restores_as_its_pool(tmp_path, hypervisor):
    """A backup whose definition names a libvirt secret this host does not
    have, as one taken in another cluster does: its disks come back in their
    own pool as that libvirt pool reaches Ceph, and the copy starts."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [hypervisor],
                "vms": [{"uuid": RBD_TWO, "name": "rbd-twodisk"}],
            }
        ],
    )
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    before = set(_virsh("list", "--all", "--name").stdout.split())
    elsewhere = "0e15e000-0000-4000-8000-000000000001"

    async def scenario():
        vm = cluster.vms[0]
        full = await jm.submit_backup(cluster, vm, None)
        await full.done.wait()
        (config,) = full.output_dir.glob("vmconfig.*.xml")
        (theirs,) = {i.auth.secret for i in full.rbd.disks.values()}
        config.write_text(config.read_text().replace(theirs, elsewhere))
        restore = await jm.submit_restore(cluster, vm)
        await restore.done.wait()
        return full, restore, theirs

    full, restore, theirs = asyncio.run(scenario())
    copies = set(_virsh("list", "--all", "--name").stdout.split()) - before
    restored: list[rbd.Image] = []
    try:
        for job in (full, restore):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        (name,) = copies
        disks = discovery.parse_disks(_virsh("dumpxml", name).stdout)
        restored = [d.rbd for d in disks if d.rbd is not None]
        # The pool of the guest's own Ceph pool names the secret the host has.
        assert {i.auth.secret for i in restored} == {theirs}
        assert _virsh("start", name).returncode == 0
        assert _virsh("domstate", name).stdout.strip() == "running"
    finally:
        for name in copies:
            _virsh("destroy", name)
            _virsh("undefine", name)
        for image in restored:
            _rbd(image, rbd.remove(image))
        for image in full.rbd.disks.values() if full.rbd else ():
            for snap in rbd.parse_snap_names(_rbd(image, rbd.snap_ls(image)).stdout):
                if snap.startswith(rbd.SNAP_PREFIX):
                    _rbd(image, rbd.snap_rm(image, snap))


def test_differential_restores_to_its_moment(tmp_path, hypervisor):
    """Full, then two differentials: each exports from the full's snapshot and
    leaves it the only one. The second is taken with the guest paused, next to
    a reference snapshot; a restore of the latest state (full + newest
    differential, into the other pool) must equal that reference. An
    incremental then moves the anchor on."""
    repo = tmp_path / "repo"
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(repo)}]},
        clusters=[
            {
                "name": "lab",
                "hypervisors": [hypervisor],
                "vms": [{"uuid": RBD_TWO}],
            }
        ],
    )
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    vm = cluster.vms[0]
    ref = "labtest-ref"
    images: dict[str, rbd.Image] = {}

    def own_snaps(image: rbd.Image) -> list[str]:
        names = rbd.parse_snap_names(_rbd(image, rbd.snap_ls(image)).stdout.decode())
        return [n for n in names if n.startswith(rbd.SNAP_PREFIX)]

    def latest(chain, dev: str) -> list[str]:
        files = catalog.chain_data_files(
            repo, RBD_TWO, chain.parent.name, chain.name, dev
        )
        return [f.name for f in files]

    async def run(submit, *args, **kwargs):
        job = await submit(cluster, vm, *args, **kwargs)
        await job.done.wait()
        return job

    async def scenario():
        full = await run(jm.submit_backup, None)
        images.update(full.rbd.disks)
        first = await run(jm.submit_backup, "diff")
        await asyncio.sleep(1.1)  # differentials are named to the second
        _virsh("suspend", RBD_TWO)
        try:
            second = await run(jm.submit_backup, "diff")
            for image in images.values():
                _rbd(image, ["snap", "create", f"{image.spec}@{ref}"], check=True)
        finally:
            _virsh("resume", RBD_TWO)
        anchors = {dev: own_snaps(image) for dev, image in images.items()}
        files = {dev: latest(full.output_dir, dev) for dev in images}
        restore = await run(jm.submit_restore, pool=OTHER_POOL, mode="files_only")
        inc = await run(jm.submit_backup, None)
        verify = await run(jm.submit_verify)
        return full, first, second, anchors, files, restore, inc, verify

    other = rbd.Image(OTHER_POOL, "x")
    try:
        full, first, second, anchors, files, restore, inc, verify = asyncio.run(
            scenario()
        )
        other = rbd.Image(OTHER_POOL, "x", auth=images["vda"].auth)
        chain = full.output_dir
        for job in (full, first, second, restore, inc, verify):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        assert [j.level for j in (full, first, second, inc)] == [
            "full",
            "diff",
            "diff",
            "inc",
        ]
        assert _virsh("domstate", RBD_TWO).stdout.strip() == "running"
        restored = _rbd(other, ["ls", OTHER_POOL]).stdout.decode().split()
        for dev, image in images.items():
            assert anchors[dev] == [rbd.snap_name(chain.name, 0)]
            assert files[dev] == [
                f"{dev}.full.data",
                rbd.data_file(dev, "diff", second.rbd.ident),
            ]
            (name,) = (n for n in restored if n.startswith(image.name))
            new = rbd.Image(OTHER_POOL, name, auth=image.auth)
            assert _rbd(new, rbd.snap_ls(new)).stdout.strip() in (b"", b"[]")
            copy = _rbd(new, ["export", new.spec, "-"], check=True)
            source = _rbd(image, ["export", f"{image.spec}@{ref}", "-"], check=True)
            assert source.stdout and (
                hashlib.sha256(copy.stdout).digest()
                == hashlib.sha256(source.stdout).digest()
            )
            # The incremental replaced the differentials and moved the anchor.
            assert own_snaps(image) == [rbd.snap_name(chain.name, 1)]
            assert latest(chain, dev) == [
                f"{dev}.full.data",
                f"{dev}.inc.ncbackup.1.data",
            ]
        assert sum(".diff." in line for line in verify.lines) == 2 * len(images)
    finally:
        _virsh("resume", RBD_TWO)
        for name in _rbd(other, ["ls", OTHER_POOL]).stdout.decode().split():
            if rbd.RESTORE_TAG in name:
                leftover = rbd.Image(OTHER_POOL, name, auth=other.auth)
                _rbd(leftover, rbd.remove(leftover))
        for image in images.values():
            _rbd(image, ["snap", "rm", f"{image.spec}@{ref}"])
            for name in own_snaps(image):
                _rbd(image, rbd.snap_rm(image, name))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


def test_image_in_a_ceph_namespace(tmp_path, hypervisor):
    """A running VM whose disk is `pool/namespace/image`: full and incremental,
    then a restore next to it (same pool and namespace; the copy starts) and
    one into the other pool, which has no such namespace."""
    name, ns = "labtest-ns", "labtest-ns"
    guest = ET.fromstring(_virsh("dumpxml", "--inactive", RBD_TWO).stdout)
    disk = next(d for d in guest.iter("disk") if d.find("target").get("dev") == "vda")
    template = next(d.rbd for d in discovery.parse_disks(ET.tostring(guest, "unicode")))
    image = rbd.Image(template.pool, f"{name}-vda", ns, template.auth)
    disk.find("source").set("name", image.spec)
    for extra in disk.findall("address") + disk.findall("alias"):
        disk.remove(extra)
    definition = tmp_path / "domain.xml"
    definition.write_text(
        f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>64</memory>"
        "<os><type arch='x86_64' machine='q35'>hvm</type></os>"
        f"<devices>{ET.tostring(disk, 'unicode')}</devices></domain>"
    )
    domains_before = set(_virsh("list", "--all", "--name").stdout.split())
    other = rbd.Image(OTHER_POOL, "x", auth=template.auth)
    chain = None
    try:
        _rbd(image, ["namespace", "create", f"{image.pool}/{ns}"], check=True)
        _rbd(image, ["import", "-", image.spec], input=os.urandom(4 << 20), check=True)
        assert _virsh("define", str(definition)).returncode == 0
        started = _virsh("start", name)
        assert started.returncode == 0, started.stderr
        uuid = _virsh("domuuid", name).stdout.strip()
        cfg = AppConfig(
            repositories={
                "repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]
            },
            clusters=[
                {
                    "name": "lab",
                    "hypervisors": [hypervisor],
                    "vms": [{"uuid": uuid, "name": name}],
                }
            ],
        )
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]

        async def scenario():
            jobs = []
            for submit, kwargs in (
                (jm.submit_backup, {"level": None}),
                (jm.submit_backup, {"level": None}),
                (jm.submit_restore, {}),
                (jm.submit_restore, {"pool": OTHER_POOL, "mode": "files_only"}),
            ):
                jobs.append(await submit(cluster, cluster.vms[0], **kwargs))
                await jobs[-1].done.wait()
            return jobs

        full, inc, restore, elsewhere = asyncio.run(scenario())
        chain = full.output_dir
        for job in (full, inc, restore, elsewhere):
            assert (job.status, job.error) == ("succeeded", None), job.lines[-5:]
        assert full.rbd.disks == {"vda": image} and inc.level == "inc"
        anchor = rbd.snap_name(chain.name, 1)
        source = _rbd(image, ["export", f"{image.spec}@{anchor}", "-"], check=True)
        assert len(source.stdout) == 4 << 20

        # Next to the original: same pool, same namespace, and libvirt runs it.
        (copy,) = (
            set(_virsh("list", "--all", "--name").stdout.split())
            - domains_before
            - {name}
        )
        (new,) = (
            d.rbd
            for d in discovery.parse_disks(_virsh("dumpxml", copy).stdout)
            if d.rbd is not None
        )
        assert (new.pool, new.namespace) == (image.pool, ns)
        assert new.name.startswith(f"{image.name}{rbd.RESTORE_TAG}")
        assert _rbd(new, ["export", new.spec, "-"], check=True).stdout == source.stdout
        started = _virsh("start", copy)
        assert started.returncode == 0, started.stderr

        # In the other pool: no namespace there.
        (moved,) = _rbd(other, ["ls", OTHER_POOL]).stdout.decode().split()
        assert moved.startswith(f"{image.name}{rbd.RESTORE_TAG}")
        there = rbd.Image(OTHER_POOL, moved, auth=template.auth)
        assert (
            _rbd(there, ["export", there.spec, "-"], check=True).stdout == source.stdout
        )
    finally:
        for domain in set(_virsh("list", "--all", "--name").stdout.split()) - (
            domains_before
        ):
            _virsh("destroy", domain)
            _virsh("undefine", domain)
        for pool_ns in (OTHER_POOL, f"{image.pool}/{ns}"):
            for found in _rbd(other, ["ls", pool_ns]).stdout.decode().split():
                if rbd.RESTORE_TAG in found:
                    left = rbd.Image.parse(f"{pool_ns}/{found}", template.auth)
                    _rbd(left, rbd.remove(left))
        _rbd(image, ["snap", "purge", "--no-progress", image.spec])
        removed = _rbd(image, ["rm", "--no-progress", image.spec])
        gone = _rbd(image, ["namespace", "remove", f"{image.pool}/{ns}"])
    assert (removed.returncode, gone.returncode) == (0, 0), removed.stderr + gone.stderr
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


def test_boot_files_tpm_state_and_autostart_roundtrip(tmp_path, hypervisor):
    """A never-started VM on its own image, with hand-made firmware, NVRAM and
    TPM state files: a backup saves them, and after the VM and its files are
    gone a restore puts them back — the TPM state under the new VM's uuid.
    libvirt only accepts an emulated TPM where swtpm is installed; without it
    the TPM part is left out."""
    name = "labtest-state"
    nvram = "/var/lib/libvirt/qemu/nvram"
    files = {f"{nvram}/{name}_CODE.fd": b"firmware", f"{nvram}/{name}_VARS.fd": b"vars"}
    guest = ET.fromstring(_virsh("dumpxml", "--inactive", RBD_TWO).stdout)
    disk = next(d for d in guest.iter("disk") if d.find("target").get("dev") == "vda")
    template = next(d.rbd for d in discovery.parse_disks(ET.tostring(guest, "unicode")))
    image = rbd.Image(template.pool, f"{name}-vda", auth=template.auth)
    disk.find("source").set("name", image.spec)
    for extra in disk.findall("address") + disk.findall("alias"):
        disk.remove(extra)
    loader, vars_file = files
    tpm = (
        "<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>"
        if shutil.which("swtpm")
        else ""
    )
    definition = tmp_path / "domain.xml"
    definition.write_text(
        f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>64</memory>"
        "<features><acpi/></features><os><type arch='x86_64' machine='q35'>hvm</type>"
        f"<loader readonly='yes' type='pflash'>{loader}</loader>"
        f"<nvram>{vars_file}</nvram></os><devices>{ET.tostring(disk, 'unicode')}"
        f"{tpm}</devices></domain>"
    )
    domains_before = set(_virsh("list", "--all", "--name").stdout.split())
    swtpm: list[str] = []
    restored: list[rbd.Image] = []
    chain = None
    try:
        # Not built as the pool's defaults would: a restore has to copy that.
        built = ["--object-size", "1M", "--image-feature", "layering,exclusive-lock"]
        _rbd(image, ["create", "--size", "4M", *built, image.spec], check=True)
        for path, content in files.items():
            with open(path, "wb") as f:
                f.write(content)
        defined = _virsh("define", str(definition))
        assert defined.returncode == 0, defined.stderr
        uuid = _virsh("domuuid", name).stdout.strip()
        swtpm.append(f"/var/lib/libvirt/swtpm/{uuid}")
        os.makedirs(f"{swtpm[0]}/tpm2", mode=0o700)
        for state, content in (("tpm2-00.permall", b"tpm state"), (".lock", b"")):
            with open(f"{swtpm[0]}/tpm2/{state}", "wb") as f:
                f.write(content)
        assert _virsh("autostart", name).returncode == 0

        cfg = AppConfig(
            repositories={
                "repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]
            },
            clusters=[
                {
                    "name": "lab",
                    "hypervisors": [hypervisor],
                    "vms": [{"uuid": uuid, "name": name}],
                }
            ],
        )
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]

        async def run(submit, *args):
            job = await submit(cluster, cluster.vms[0], *args)
            await job.done.wait()
            return job

        backup = asyncio.run(run(jm.submit_backup, None))
        assert (backup.status, backup.error) == ("succeeded", None), backup.lines[-5:]
        chain = backup.output_dir
        saved = {p.name: p.read_bytes() for p in chain.iterdir() if "_" in p.name}
        saved.update((p.name, p.read_bytes()) for p in chain.glob("swtpm-*"))
        assert saved == {
            f"{name}_CODE.fd.ncbackup.0": b"firmware",
            f"{name}_VARS.fd.ncbackup.0": b"vars",
        } | ({"swtpm-tpm2-00.permall.ncbackup.0": b"tpm state"} if tpm else {})
        assert (chain / "autostart.ncbackup.0").exists()
        assert (chain / "vda.full.data.sha256").read_text().split()[0] == (
            hashlib.sha256((chain / "vda.full.data").read_bytes()).hexdigest()
        )

        # The VM and everything of it on the host go away.
        assert _virsh("undefine", name, "--nvram").returncode == 0
        shutil.rmtree(swtpm[0], ignore_errors=True)
        for path in files:
            if os.path.exists(path):
                os.unlink(path)

        restore = asyncio.run(run(jm.submit_restore))
        assert (restore.status, restore.error) == ("succeeded", None), restore.lines
        (copy,) = set(_virsh("list", "--all", "--name").stdout.split()) - domains_before
        xml = _virsh("dumpxml", "--inactive", copy).stdout
        restored = [d.rbd for d in discovery.parse_disks(xml) if d.rbd is not None]
        how = [
            json.loads(_rbd(i, rbd.info(i), text=True, check=True).stdout)
            for i in (image, *restored)
        ]
        assert [(i["object_size"], i["features"]) for i in how] == [
            (1 << 20, ["layering", "exclusive-lock"])
        ] * 2
        assert restore.progress == "Importing vda.full.data: 100% complete...done."
        assert restore.engine == backup.engine == "rbd"
        for path, content in files.items():
            with open(path, "rb") as f:
                assert f.read() == content
        swtpm.append(f"/var/lib/libvirt/swtpm/{_virsh('domuuid', copy).stdout.strip()}")
        assert swtpm[1] != swtpm[0]
        if tpm:
            with open(f"{swtpm[1]}/tpm2/tpm2-00.permall", "rb") as f:
                assert f.read() == b"tpm state"
            assert os.listdir(f"{swtpm[1]}/tpm2") == ["tpm2-00.permall"]
        else:
            assert not os.path.exists(swtpm[1])
        assert "Autostart:      enable" in _virsh("dominfo", copy).stdout
    finally:
        for domain in set(_virsh("list", "--all", "--name").stdout.split()) - (
            domains_before
        ):
            _virsh("undefine", domain, "--nvram")
        for target in restored:
            _rbd(target, rbd.remove(target))
        if chain is not None:
            _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, 0)))
        removed = _rbd(image, ["rm", image.spec])
        for path in [*files, *swtpm]:
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.unlink(path)
    assert removed.returncode == 0, removed.stderr


@pytest.mark.skipif(not shutil.which("swtpm"), reason="needs swtpm")
def test_vm_with_a_tpm_starts_again_after_a_restore(tmp_path, hypervisor):
    """A running VM with an emulated TPM: its state is saved, and after the VM
    and that state are gone the restored copy starts on the restored state."""
    name = "labtest-tpm"
    guest = ET.fromstring(_virsh("dumpxml", "--inactive", RBD_TWO).stdout)
    disk = next(d for d in guest.iter("disk") if d.find("target").get("dev") == "vda")
    template = next(d.rbd for d in discovery.parse_disks(ET.tostring(guest, "unicode")))
    image = rbd.Image(template.pool, f"{name}-vda", auth=template.auth)
    disk.find("source").set("name", image.spec)
    for extra in disk.findall("address") + disk.findall("alias"):
        disk.remove(extra)
    definition = tmp_path / "domain.xml"
    definition.write_text(
        f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>64</memory>"
        "<features><acpi/></features>"
        "<os><type arch='x86_64' machine='q35'>hvm</type></os>"
        f"<devices>{ET.tostring(disk, 'unicode')}"
        "<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>"
        "</devices></domain>"
    )
    domains_before = set(_virsh("list", "--all", "--name").stdout.split())
    swtpm: list[str] = []
    restored: list[rbd.Image] = []
    chain = None
    try:
        _rbd(image, ["create", "--size", "4M", image.spec], check=True)
        assert _virsh("define", str(definition)).returncode == 0
        started = _virsh("start", name)
        assert started.returncode == 0, started.stderr
        uuid = _virsh("domuuid", name).stdout.strip()
        swtpm.append(f"/var/lib/libvirt/swtpm/{uuid}")
        cfg = AppConfig(
            repositories={
                "repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]
            },
            clusters=[
                {
                    "name": "lab",
                    "hypervisors": [hypervisor],
                    "vms": [{"uuid": uuid, "name": name}],
                }
            ],
        )
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]

        async def run(submit, *args):
            job = await submit(cluster, cluster.vms[0], *args)
            await job.done.wait()
            return job

        backup = asyncio.run(run(jm.submit_backup, None))
        assert (backup.status, backup.error) == ("succeeded", None), backup.lines[-5:]
        chain = backup.output_dir
        saved = {p.name: p.read_bytes() for p in chain.glob("swtpm-*")}
        assert list(saved) == ["swtpm-tpm2-00.permall.ncbackup.0"]
        assert saved["swtpm-tpm2-00.permall.ncbackup.0"]

        _virsh("destroy", name)
        assert _virsh("undefine", name).returncode == 0
        shutil.rmtree(swtpm[0], ignore_errors=True)

        restore = asyncio.run(run(jm.submit_restore))
        assert (restore.status, restore.error) == ("succeeded", None), restore.lines
        (copy,) = set(_virsh("list", "--all", "--name").stdout.split()) - domains_before
        xml = _virsh("dumpxml", "--inactive", copy).stdout
        restored = [d.rbd for d in discovery.parse_disks(xml) if d.rbd is not None]
        swtpm.append(f"/var/lib/libvirt/swtpm/{_virsh('domuuid', copy).stdout.strip()}")
        with open(f"{swtpm[1]}/tpm2/tpm2-00.permall", "rb") as f:
            assert f.read() == saved["swtpm-tpm2-00.permall.ncbackup.0"]
        started = _virsh("start", copy)
        assert started.returncode == 0, started.stderr
        assert _virsh("domstate", copy).stdout.strip() == "running"
    finally:
        for domain in set(_virsh("list", "--all", "--name").stdout.split()) - (
            domains_before
        ):
            _virsh("destroy", domain)
            _virsh("undefine", domain)
        for target in restored:
            _rbd(target, rbd.remove(target))
        if chain is not None:
            _rbd(image, rbd.snap_rm(image, rbd.snap_name(chain.name, 0)))
        _rbd(image, ["rm", image.spec])
        for path in swtpm:
            shutil.rmtree(path, ignore_errors=True)


def test_deleting_an_orphans_chain_removes_its_snapshot(tmp_path, hypervisor):
    """A VM that left the config while its host could not be asked keeps its
    chain's snapshot. Deleting the chain asks the cluster its metadata names."""
    repo = tmp_path / "repo"

    def config(vms: list[dict]) -> AppConfig:
        return AppConfig(
            repositories={"repositories": [{"name": "lab", "dir": str(repo)}]},
            clusters=[{"name": "lab", "hypervisors": [hypervisor], "vms": vms}],
        )

    cfg = config([{"uuid": RBD_TWO}])
    jm = JobManager(lambda: cfg)

    async def backup():
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], None)
        await job.done.wait()
        return job

    def snaps(image: rbd.Image) -> list[str]:
        return rbd.parse_snap_names(_rbd(image, rbd.snap_ls(image), text=True).stdout)

    full = asyncio.run(backup())
    chain, images = full.output_dir, full.rbd.disks
    anchor = rbd.snap_name(chain.name, 0)
    try:
        assert (full.status, full.error) == ("succeeded", None), full.lines[-5:]
        assert all(anchor in snaps(image) for image in images.values())
        catalog.write_meta(
            repo,
            RBD_TWO,
            name="rbd-twodisk",
            cluster="lab",
            raw=False,
            deleted_at="2026-01-01T00:00:00+00:00",
        )
        orphaned = config([])
        state = types.SimpleNamespace(
            config=orphaned,
            inventory=types.SimpleNamespace(effective=lambda: orphaned),
            jobs=JobManager(lambda: orphaned),
        )
        common.drop_chain_anchors(state, RBD_TWO, repo, chain)
        assert not any(anchor in snaps(image) for image in images.values())
    finally:
        for image in images.values():
            _rbd(image, rbd.snap_rm(image, anchor))
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


@needs_nbd
@both_ways
def test_browse_a_backup(tmp_path, compress):
    """The running one-disk guest's chain, mapped with rbdmap, reads back as the image at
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
                "vms": [{"uuid": RBD_ON, "compress": compress}],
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
            tmp_path / "repo", RBD_ON, chain.parent.name, chain.name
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
            tmp_path / "repo", RBD_ON, chain.parent.name, chain.name, "vda"
        )
        for path in files:  # the mapper serves from the index the backup wrote
            assert rbddiff.read_index(path) == rbddiff.read(path)
            assert bool(rbddiff.read_index(path).frames) is compress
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
