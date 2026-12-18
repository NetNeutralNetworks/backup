"""Runs against the lab's CloudStack VMs, one per primary storage of their KVM
host: Ceph (`sudo make -C scripts cloudstack-vm`), NFS and local
(`cloudstack-qcow`), with nc-backup's certificate from CloudStack's CA
(`cloudstack-tls`). As root, under `scripts/lab.sh
cloudstack_exec` (the host's name and libnbd's certificate, as in the image):
set NC_BACKUP_LAB=cloudstack. Skipped otherwise. The host is reached as
nc-backup reaches any CloudStack host: libvirt and NBD over TLS, its own
commands over ssh with the lab's key. CloudStack is called with the keys of
the lab's nc-backup role; what a test itself does to a VM, with the admin's."""

import asyncio
import contextlib
import functools
import hashlib
import os
import pathlib
import shlex
import shutil
import subprocess
import uuid as uuidlib
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from .labenv import LAB, LAB_SSH_DIR, LAB_TLS_DIR

from nc_backup.api import create_api_app
from nc_backup.ceph import rbd
from nc_backup.config import (
    AppConfig,
    CloudStackServer,
    Hypervisor,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from nc_backup.hypervisor import discovery
from nc_backup.jobs.changes import Changes, NicChoice
from nc_backup.jobs.manager import JobManager
from nc_backup.virtual_infrastructure import cloudstack, lookup, restore

pytestmark = pytest.mark.skipif(
    "cloudstack" not in LAB,
    reason="needs the lab's CloudStack VMs (NC_BACKUP_LAB=cloudstack)",
)

# Primary storage → (VM name, display name), as scripts/lab.sh deploys them.
VMS = {
    "ceph": ("cs-lab", "CloudStack lab VM"),
    "nfs": ("cs-nfs", "CloudStack nfs VM"),
    "local": ("cs-local", "CloudStack local VM"),
}
LAB_SH = pathlib.Path(__file__).parents[2] / "scripts" / "lab.sh"
RBD = shutil.which("microceph.rbd") or "rbd"  # as admin: the images are CloudStack's


async def _cs(server: CloudStackServer, command: str, **params: str) -> dict:
    """A CloudStack call, an async job's waited out."""
    async with cloudstack.Api(server, timeout=30) as api:
        return await api.job(command, **params)


@functools.cache
def _server(prefix: str) -> CloudStackServer:
    out = subprocess.run(
        ["bash", str(LAB_SH), "cloudstack_env"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return CloudStackServer(
        name="lab",
        url=env["CLOUDSTACK_URL"],
        api_key=env[f"{prefix}API_KEY"],
        secret_key=env[f"{prefix}SECRET_KEY"],
    )


@pytest.fixture(scope="module")
def admin():
    return _server("CLOUDSTACK_ADMIN_")


@pytest.fixture(scope="module")
def cloud():
    """The lab's CloudStack (nc-backup's keys), its VMs by name and their KVM host."""
    server = _server("CLOUDSTACK_")
    found = asyncio.run(cloudstack.read(server, timeout=30))
    vms = {v.name: v for v in found.vms}
    hosts = {v.host for v in vms.values()}
    assert len(hosts) == 1, hosts
    (host,) = asyncio.run(_cs(server, "listHosts", name=hosts.pop()))["host"]
    return server, vms, host["ipaddress"]


@pytest.fixture
def cs_host(cloud):
    """The KVM host as a cluster's hypervisor."""
    for mine, lab in ((qemu_ssh_dir(), LAB_SSH_DIR), (qemu_tls_dir(), LAB_TLS_DIR)):
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.symlink_to(lab)
    _, vms, ip = cloud
    return {
        "name": next(iter(vms.values())).host,
        "fqdn": ip,
        "uri": "qemu+tls://root@{fqdn}/system",
        "nbd_tls": True,
    }


def _on_host(ip: str, command: str) -> str:
    return subprocess.run(
        [
            "ssh",
            "-i",
            str(LAB_SSH_DIR / "id_ed25519"),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            f"UserKnownHostsFile={LAB_SSH_DIR / 'known_hosts'}",
            "-o",
            "StrictHostKeyChecking=yes",
            f"root@{ip}",
            command,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout


def _sha256(spec: str) -> str:
    """SHA-256 of an image (or image@snap), streamed."""
    proc = subprocess.Popen(
        [RBD, "export", "--no-progress", spec, "-"], stdout=subprocess.PIPE
    )
    digest = hashlib.sha256()
    while chunk := proc.stdout.read(1 << 20):
        digest.update(chunk)
    assert proc.wait() == 0, spec
    return digest.hexdigest()


def _own_snaps(spec: str) -> list[str]:
    out = subprocess.run(
        [RBD, "snap", "ls", "--format", "json", spec], capture_output=True, text=True
    ).stdout
    return [n for n in rbd.parse_snap_names(out) if n.startswith(rbd.SNAP_PREFIX)]


def _config(tmp_path, hypervisor: dict, vm) -> AppConfig:
    return AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "cloudstack",
                "hypervisors": [hypervisor],
                "vms": [{"uuid": vm.id, "name": vm.name}],
            }
        ],
    )


def _succeeded(*jobs) -> None:
    for job in jobs:
        assert (job.status, job.error) == ("succeeded", None), (
            f"{job.kind} for {job.uuid} ended {job.status}: {job.error}\n"
            + "\n".join(job.lines[-10:])
        )


def _zone(vm) -> dict:
    """The VM's zone as a cluster's link, its host reached as the lab sets it up."""
    return {
        "server": "lab",
        "zone": vm.zone,
        "uri": "qemu+tls://root@{fqdn}/system",
        "address": "ip",
        "nbd_tls": True,
    }


def test_vms_are_matched_by_uuid_and_named(tmp_path, cloud, cs_host):
    """The VM is listed under its CloudStack name and matched to the domain
    its KVM host runs, whose UUID is the VM's id."""
    server, vms, _ = cloud
    name, display = VMS["local"]
    vm = vms[name]
    cfg = AppConfig(
        clusters=[{"name": "cloudstack", "cloudstack": _zone(vm)}],
        virtual_infrastructure=[server],
    )
    client = TestClient(create_api_app(config=cfg, config_path=tmp_path / "c.yaml"))
    assert client.get("/api/v1/clusters/cloudstack/inventory").json()["errors"] == []

    data = client.get("/api/v1/virtual-infrastructure/lab/vms?refresh=true").json()
    assert data["errors"] == []
    (listed,) = [v for v in data["vms"] if v["id"] == vm.id]
    assert (listed["name"], listed["display_name"]) == (name, display)
    assert listed["instance_name"].startswith("i-")
    assert (listed["cluster"], listed["hypervisor"]) == ("cloudstack", vm.host)
    assert listed["configured"] is False

    domains = client.get("/api/v1/clusters/cloudstack/discover").json()["domains"]
    (domain,) = [d for d in domains if d["uuid"] == vm.id]
    assert (domain["name"], domain["state"]) == (listed["instance_name"], "running")
    assert domain["cloudstack"] == {
        "server": "lab",
        "name": name,
        "display_name": display,
    }


def test_a_zone_is_a_cluster_of_its_hosts_and_vms(tmp_path, cloud, cs_host):
    """The lab's zone as a cluster: its KVM host is read from CloudStack and
    reached at the address CloudStack reports, every VM is backed up by the
    cluster's default, and a VM's domain is found on that host. The same host
    in a KVM cluster brings none of CloudStack's VMs into it."""
    server, vms, ip = cloud
    vm = vms[VMS["local"][0]]
    zone = _zone(vm)
    default = {"mode": "all", "settings": {"schedule": "0 3 * * *"}}
    cfg = AppConfig(
        clusters=[
            {"name": "kvm", "hypervisors": [cs_host], "protection": {"mode": "all"}},
            {"name": "zone", "cloudstack": zone, "protection": default},
        ],
        virtual_infrastructure=[server],
    )
    client = TestClient(create_api_app(config=cfg, config_path=tmp_path / "c.yaml"))

    zones = client.get("/api/v1/virtual-infrastructure/lab/zones?refresh=true").json()
    assert zones["errors"] == []
    (listed,) = [z for z in zones["zones"] if z["name"] == vm.zone]
    assert (listed["cluster"], listed["hosts"]) == ("zone", 1)

    view = client.get("/api/v1/clusters/zone/inventory").json()
    assert view["errors"] == []
    (host,) = view["hosts"]
    assert (host["name"], host["error"]) == (vm.host, None)
    assert host["hypervisor"]["fqdn"] == ip
    seen = {v["name"]: v for v in view["vms"]}
    for name, _ in VMS.values():
        assert seen[name]["status"] == "protected"
        assert seen[name]["settings"]["schedule"] == "0 3 * * *"

    # The pools CloudStack lists for the host are the libvirt pools it holds.
    for kind in ("file", "rbd"):
        url = f"/api/v1/clusters/zone/hypervisors/{vm.host}/pools?kind={kind}"
        listed = client.get(url).json()["pools"]
        held = discovery.list_pools(
            Hypervisor(**cs_host),
            timeout=30,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
            kind=kind,
        )
        assert held and {(p["name"], p["type"], p["active"]) for p in listed} == {
            (p.name, p.type, p.active) for p in held
        }
        if kind == "rbd":
            assert {p["path"] for p in listed} == {p.path for p in held}

    cloud_vms = {v.id for v in vms.values()}
    plain = client.get("/api/v1/clusters/kvm/inventory").json()
    assert plain["errors"] == []
    assert not {v["uuid"] for v in plain["vms"]} & cloud_vms

    kvm, backed = client.get("/api/v1/inventory").json()["clusters"]
    assert not {v["uuid"] for v in kvm["vms"]} & cloud_vms
    assert [h["name"] for h in backed["hypervisors"]] == [vm.host]
    assert vm.id in {v["uuid"] for v in backed["vms"]}
    where = client.get(f"/api/v1/vms/{vm.id}/location").json()
    assert (where["cluster"], where["hypervisor"]) == ("zone", vm.host)
    assert where["state"] == "running"


@pytest.fixture
def restored_images(monkeypatch):
    """Track only images successfully created by this test's restores."""
    created = []
    create = JobManager._rbd_create

    def track(self, hv, image, options, record):
        create(self, hv, image, options, record)
        created.append(image)

    monkeypatch.setattr(JobManager, "_rbd_create", track)
    return created


def test_backup_and_restore_on_ceph(tmp_path, cloud, cs_host, restored_images):
    """Full and incremental of the running CloudStack VM, its root disk a
    clone of the template, rbd run on its KVM host. The chain is restored next
    to it as files only (an image CloudStack does not know, no domain), with
    the VM's own Ceph client, and must equal the disk at the newest snapshot:
    a full export of a clone carries its parent's data."""
    _, vms, ip = cloud
    vm = vms[VMS["ceph"][0]]
    cfg = _config(tmp_path, cs_host, vm)
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    images: dict[str, rbd.Image] = {}
    ceph_pool = "cloudstack"

    async def run(submit, *args, **kwargs):
        job = await submit(cluster, cluster.vms[0], *args, **kwargs)
        await job.done.wait()
        return job

    async def scenario():
        full = await run(jm.submit_backup, None)
        images.update(full.rbd.disks if full.rbd else {})
        inc = await run(jm.submit_backup, None)
        verify = await run(jm.submit_verify)
        # CloudStack names the host's libvirt pool after its storage pool.
        pools = await jm.list_pools(cluster.hypervisors[0], "rbd")
        (pool,) = [p.name for p in pools if p.path == ceph_pool]
        restore = await run(jm.submit_restore, pool=pool, mode="files_only")
        return full, inc, verify, restore

    try:
        full, inc, verify, restore = asyncio.run(scenario())
        _succeeded(full, inc, verify, restore)
        assert (full.level, inc.level, full.hypervisor) == ("full", "inc", vm.host)
        chain = full.output_dir
        (image,) = images.values()  # the root disk, as CloudStack attached it
        assert image.pool == ceph_pool
        assert list(chain.glob("vmconfig*.xml"))
        anchor = rbd.snap_name(chain.name, 1)
        assert _own_snaps(image.spec) == [anchor]
        (copy,) = restored_images
        assert copy.pool == ceph_pool and copy.name.startswith(
            image.name + rbd.RESTORE_TAG
        )
        assert _sha256(copy.spec) == _sha256(f"{image.spec}@{anchor}")
        assert "running" in _on_host(ip, f"virsh domstate {vm.id}")
    finally:
        for copy in restored_images:
            subprocess.run([RBD, "rm", "--no-progress", copy.spec])
        for image in images.values():
            for snap in _own_snaps(image.spec):
                subprocess.run(
                    [RBD, "snap", "rm", "--no-progress", f"{image.spec}@{snap}"]
                )
    assert not _on_host(ip, "ls /run | grep '^nc-backup-ceph\\.' || true").strip()
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


@pytest.mark.parametrize("storage", ["nfs", "local"])
def test_backup_restart_and_restore_of_qcow(tmp_path, cloud, admin, cs_host, storage):
    """Full and incremental with virtnbdbackup, NBD over TLS. CloudStack's
    domains are transient: stopping the VM drops the domain with its
    checkpoints, and a backup then finds no VM. After a start the next
    incremental continues the chain (virtnbdbackup redefines the checkpoints
    from the repository). One more with the VM paused is restored as files
    only into the VM's own pool and must equal its disk."""
    _, vms, ip = cloud
    vm = vms[VMS[storage][0]]
    cfg = _config(tmp_path, cs_host, vm)
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]
    domain = vm.instance_name
    (disk,) = [
        line.split()[3]
        for line in _on_host(ip, f"virsh domblklist {domain} --details").splitlines()
        if line.split()[1:2] == ["disk"]
    ]
    pool_dir, image = (
        pathlib.PurePosixPath(disk).parent,
        pathlib.PurePosixPath(disk).name,
    )
    target = pool_dir / vm.id

    async def run(submit, *args, **kwargs):
        job = await submit(cluster, cluster.vms[0], *args, **kwargs)
        await job.done.wait()
        return job

    async def scenario():
        full = await run(jm.submit_backup, None)
        inc = await run(jm.submit_backup, None)
        # A forced stop: CirrOS ignores ACPI, so a clean one ends the same way
        # after CloudStack's timeout.
        await _cs(admin, "stopVirtualMachine", id=vm.id, forced="true")
        try:
            gone = await run(jm.submit_backup, None)
        finally:
            await _cs(admin, "startVirtualMachine", id=vm.id)
        lost = f"failed to start: {discovery.DomainNotFound(vm.id)}"
        assert (gone.status, gone.error) == ("failed", lost)
        restarted = await run(jm.submit_backup, None)
        _on_host(ip, f"virsh suspend {domain}")
        try:
            paused = await run(jm.submit_backup, None)
            verify = await run(jm.submit_verify)
            pools = await jm.list_pools(cluster.hypervisors[0])
            (pool,) = [p.name for p in pools if p.path == str(pool_dir)]
            restore = await run(jm.submit_restore, pool=pool, mode="files_only")
            # The disk under its own name, beside the VM's definition.
            files = _on_host(ip, f"ls {shlex.quote(str(target))}").split()
            assert sorted(files) == sorted([image, "vmconfig.xml"]), files
            compare = _on_host(
                ip,
                f"qemu-img compare -U {shlex.quote(disk)} "
                f"{shlex.quote(str(target / image))}; echo rc=$?",
            )
        finally:
            _on_host(ip, f"virsh resume {domain}")
        return full, inc, restarted, paused, verify, restore, compare

    try:
        full, inc, restarted, paused, verify, restore, compare = asyncio.run(scenario())
        _succeeded(full, inc, restarted, paused, verify, restore)
        levels = [j.level for j in (full, inc, restarted, paused)]
        assert levels == ["full", "inc", "inc", "inc"]
        assert {j.output_dir for j in (inc, restarted, paused)} == {full.output_dir}
        assert compare.strip().endswith("rc=0"), compare
    finally:
        _on_host(ip, f"rm -rf {shlex.quote(str(target))}")
    assert "running" in _on_host(ip, f"virsh domstate {domain}")


def test_the_role_is_refused_what_nc_backup_does_not_call(cloud):
    """The lab's role names nc-backup's commands and denies the rest."""
    server, _, _ = cloud
    for command in (
        "createNetwork",
        "deleteStoragePool",
        "stopVirtualMachine",
        "destroyVirtualMachine",
        "updateConfiguration",
        "listUsers",
        "getUserKeys",
    ):
        with pytest.raises(cloudstack.CloudStackError, match="not available"):
            asyncio.run(_cs(server, command))


@pytest.mark.parametrize("storage", VMS)
def test_restore_into_cloudstack(tmp_path, cloud, admin, storage):
    """A zone VM's backup is restored through CloudStack, with the keys of
    nc-backup's role: as a volume of the VM's owner, as the disk of a new VM
    that starts, and in place of the stopped VM's own disk, which stays as a
    volume. A running VM keeps its disks."""
    server, vms, ip = cloud
    vm = vms[VMS[storage][0]]
    for mine, lab in ((qemu_ssh_dir(), LAB_SSH_DIR), (qemu_tls_dir(), LAB_TLS_DIR)):
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.symlink_to(lab)
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {"name": "zone", "cloudstack": _zone(vm), "protection": {"mode": "all"}}
        ],
        virtual_infrastructure=[server],
    )
    app = create_api_app(config=cfg, config_path=tmp_path / "c.yaml")
    tag = f"{vm.name}-restored-"

    async def listed(command: str, key: str) -> list[dict]:
        async with cloudstack.Api(admin, timeout=30) as api:
            return await api.list(command, key)

    def volumes() -> list[dict]:
        return asyncio.run(listed("listVolumes", "volume"))

    def made_vms() -> list[dict]:
        found = asyncio.run(listed("listVirtualMachines", "virtualmachine"))
        return [v for v in found if v["name"].startswith(tag)]

    (own,) = [v for v in volumes() if v.get("virtualmachineid") == vm.id]
    # Where a file restore leaves the saved definition: beside the VM's disk.
    leftover = None
    if storage != "ceph":
        blocks = _on_host(ip, f"virsh domblklist {vm.instance_name} --details")
        (disk,) = [b.split()[3] for b in blocks.splitlines() if "disk" in b.split()]
        leftover = pathlib.PurePosixPath(disk).parent / vm.id

    async def scenario():
        await app.state.inventory.refresh()
        effective = app.state.inventory.effective()
        (cluster,) = effective.clusters
        target = next(v for v in cluster.vms if v.uuid == vm.id)
        jm = JobManager(lambda: effective)

        async def run(submit, *args, **kwargs):
            job = await submit(cluster, target, *args, **kwargs)
            await job.done.wait()
            return job

        full = await run(jm.submit_backup, None)
        pool = None if full.engine == "rbd" else own["storageid"]
        running = await run(jm.submit_restore, pool=pool, mode="replace")
        assert running.status == "failed" and "stop it" in running.error
        as_volume = await run(jm.submit_restore, pool=pool, mode="volumes")
        new = await run(jm.submit_restore, pool=pool, mode="new_vm")
        await _cs(admin, "stopVirtualMachine", id=vm.id, forced="true")
        replaced = await run(jm.submit_restore, pool=pool, mode="replace")
        await _cs(admin, "startVirtualMachine", id=vm.id)
        return full, as_volume, new, replaced

    def undo() -> None:
        """The VM back on its own disk; what the restores made, removed."""
        for made in made_vms():
            asyncio.run(
                _cs(admin, "destroyVirtualMachine", id=made["id"], expunge="true")
            )
        found = volumes()
        if any(v["id"] == own["id"] and "vmname" not in v for v in found):
            asyncio.run(_cs(admin, "stopVirtualMachine", id=vm.id, forced="true"))
            for volume in found:
                if volume.get("virtualmachineid") == vm.id:
                    asyncio.run(_cs(admin, "detachVolume", id=volume["id"]))
            place = {"virtualmachineid": vm.id, "deviceid": "0"}
            asyncio.run(_cs(admin, "attachVolume", id=own["id"], **place))
            asyncio.run(_cs(admin, "startVirtualMachine", id=vm.id))
        for volume in volumes():
            if volume["name"].startswith(tag) and "vmname" not in volume:
                asyncio.run(_cs(admin, "deleteVolume", id=volume["id"]))
        if leftover is None:
            image = f"cloudstack/{own['path']}"
            for snap in _own_snaps(image):
                subprocess.run([RBD, "snap", "rm", "--no-progress", f"{image}@{snap}"])
        else:
            _on_host(ip, f"rm -rf {shlex.quote(str(leftover))}")

    try:
        full, as_volume, new, replaced = asyncio.run(scenario())
        _succeeded(full, as_volume, new, replaced)
        spec = restore.VmSpec.model_validate_json(
            (full.output_dir / restore.SPEC_FILE).read_text()
        )
        assert (spec.name, spec.zone_name) == (vm.name, vm.zone)
        found = volumes()
        mine = {v["id"]: v for v in found if v["name"].startswith(tag)}
        assert len(mine) == 3 and {v["state"] for v in mine.values()} == {"Ready"}
        assert {v["account"] for v in mine.values()} == {own["account"]}
        assert {v["storageid"] for v in mine.values()} == {own["storageid"]}
        (loose,) = [v for v in mine.values() if "vmname" not in v]
        assert loose["type"] == "DATADISK"
        if leftover is not None:  # each file by its own name in the pool
            files = _on_host(ip, f"ls {shlex.quote(str(leftover.parent))}").split()
            assert {v["path"] for v in mine.values()} <= set(files)
        # The new VM: stopped, like the VM, on the restored disk alone.
        (made,) = made_vms()
        assert (made["state"], made["serviceofferingid"]) == ("Stopped", spec.offering)
        (root,) = [v for v in found if v.get("virtualmachineid") == made["id"]]
        assert root["id"] in mine and (root["type"], root["deviceid"]) == ("ROOT", 0)
        assert not [v for v in found if v["state"] == "Allocated"]
        started = asyncio.run(_cs(admin, "startVirtualMachine", id=made["id"]))
        assert started["virtualmachine"]["state"] == "Running"
        # The VM itself: on the restored disk, its own kept beside it.
        (now,) = [v for v in found if v.get("virtualmachineid") == vm.id]
        assert now["id"] in mine and (now["type"], now["deviceid"]) == ("ROOT", 0)
        (kept,) = [v for v in found if v["id"] == own["id"]]
        assert "vmname" not in kept and kept["state"] == "Ready"
    finally:
        undo()
    (back,) = [v for v in volumes() if v.get("virtualmachineid") == vm.id]
    assert back["id"] == own["id"]
    assert "running" in _on_host(ip, f"virsh domstate {vm.instance_name}")


def test_a_new_vm_takes_a_name_and_a_network(tmp_path, cloud, admin):
    """What the role's keys list for a restore holds the VM's own owner,
    network and offering; a new VM gets the name asked for and its NIC on the
    network chosen, with a MAC of its own. A name its owner has is refused,
    and so is the MAC address the VM still holds, before a disk is written."""
    server, vms, _ = cloud
    vm = vms[VMS["ceph"][0]]
    for mine, lab in ((qemu_ssh_dir(), LAB_SSH_DIR), (qemu_tls_dir(), LAB_TLS_DIR)):
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.symlink_to(lab)
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {"name": "zone", "cloudstack": _zone(vm), "protection": {"mode": "all"}}
        ],
        virtual_infrastructure=[server],
    )
    app = create_api_app(config=cfg, config_path=tmp_path / "c.yaml")
    name = "ncb-named"

    async def listed(command: str, key: str) -> list[dict]:
        async with cloudstack.Api(admin, timeout=30) as api:
            return await api.list(command, key)

    async def scenario():
        async with cloudstack.Api(server, timeout=30) as api:
            spec = restore.vm_spec(await api.vm(vm.id))
            assert spec.domain in {d.id for d in await lookup.domains(api)}
            owners = await lookup.owners(api, spec.domain)
            assert spec.account in {a.name for a in owners.accounts}
            networks = await lookup.networks(api, vm.zone, spec.owner)
            assert spec.nics[0].network in {n.id for n in networks}
            assert spec.offering in {o.id for o in await lookup.offerings(api)}
        await app.state.inventory.refresh()
        effective = app.state.inventory.effective()
        (cluster,) = effective.clusters
        target = next(v for v in cluster.vms if v.uuid == vm.id)
        jm = JobManager(lambda: effective)
        full = await jm.submit_backup(cluster, target, None)
        await full.done.wait()
        changes = Changes(name=name, nics=(NicChoice(0, network=spec.nics[0].network),))
        new = await jm.submit_restore(cluster, target, mode="new_vm", changes=changes)
        await new.done.wait()
        again = await jm.submit_restore(cluster, target, mode="new_vm", changes=changes)
        await again.done.wait()
        nic = NicChoice(0, network=spec.nics[0].network, keep_mac=True)
        held = await jm.submit_restore(
            cluster, target, mode="new_vm", changes=Changes(nics=(nic,))
        )
        await held.done.wait()
        return spec, full, new, again, held

    try:
        spec, full, new, again, held = asyncio.run(scenario())
        _succeeded(full, new)
        assert again.status == "failed"
        assert f"already has a VM named '{name}'" in again.error
        assert held.status == "failed"
        assert f"the VM still has {spec.nics[0].mac}" in held.error
        volumes = asyncio.run(listed("listVolumes", "volume"))
        assert not [v for v in volumes if v["name"].startswith(f"{vm.name}-restored")]
        found = asyncio.run(listed("listVirtualMachines", "virtualmachine"))
        (made,) = [v for v in found if v["name"] == name]
        (nic,) = made["nic"]
        assert (nic["networkid"], nic["isdefault"]) == (spec.nics[0].network, True)
        assert nic["macaddress"] != spec.nics[0].mac
    finally:
        for made in asyncio.run(listed("listVirtualMachines", "virtualmachine")):
            if made["name"] == name:
                asyncio.run(
                    _cs(admin, "destroyVirtualMachine", id=made["id"], expunge="true")
                )
        for volume in asyncio.run(listed("listVolumes", "volume")):
            if volume["name"].startswith(name) and "vmname" not in volume:
                asyncio.run(_cs(admin, "deleteVolume", id=volume["id"]))
            if volume.get("virtualmachineid") == vm.id:
                image = f"cloudstack/{volume['path']}"
                for snap in _own_snaps(image):
                    subprocess.run(
                        [RBD, "snap", "rm", "--no-progress", f"{image}@{snap}"]
                    )


@pytest.fixture
def source_guest(tmp_path, storage):
    """A shut-off guest on two new, empty disks of 1 GiB (the least CloudStack
    imports): images in the lab's Ceph pool, or qcow2 files in a transient dir
    pool, which a restore may also use. Removed after the test."""
    guest_id = uuidlib.uuid4()
    suffix = f"{storage}-{guest_id.hex[:12]}"
    guest, pool = f"ncb-source-{suffix}", f"ncb-dir-{suffix}"
    files = pathlib.Path("/var/lib/libvirt/images") / pool

    def virsh(*args: str) -> str:
        return subprocess.run(
            ["virsh", *args], capture_output=True, text=True, check=True
        ).stdout

    # Register teardown only once this run owns each resource.
    with contextlib.ExitStack() as cleanup:
        files.mkdir(parents=True)
        cleanup.callback(shutil.rmtree, files)
        virsh("pool-create-as", pool, "dir", "--target", str(files))
        cleanup.callback(virsh, "pool-destroy", pool)
        if storage == "ceph":
            ceph = ET.fromstring(virsh("pool-dumpxml", "libvirt")).find("source")
            auth = ceph.find("auth")
        disks = ""
        for dev in ("vda", "vdb"):
            if storage == "ceph":
                image = f"libvirt/{guest}-{dev}"
                subprocess.run([RBD, "create", "--size", "1024", image], check=True)
                cleanup.callback(
                    subprocess.run, [RBD, "rm", "--no-progress", image], check=True
                )
                cleanup.callback(
                    subprocess.run,
                    [RBD, "snap", "purge", "--no-progress", image],
                    check=True,
                )
                disks += (
                    "<disk type='network'><driver name='qemu' type='raw'/>"
                    f"<auth username='{auth.get('username')}'><secret type='ceph' "
                    f"uuid='{auth.find('secret').get('uuid')}'/></auth>"
                    f"<source protocol='rbd' name='{image}'>"
                    f"<host name='{ceph.find('host').get('name')}'/></source>"
                )
            else:
                path = files / f"{dev}.qcow2"
                create = ["qemu-img", "create", "-q", "-f", "qcow2", str(path), "1G"]
                subprocess.run(create, check=True)
                disks += (
                    "<disk type='file'><driver name='qemu' type='qcow2'/>"
                    f"<source file='{path}'/>"
                )
            disks += f"<target dev='{dev}' bus='virtio'/></disk>"
        (tmp_path / "guest.xml").write_text(
            f"<domain type='qemu'><name>{guest}</name><uuid>{guest_id}</uuid>"
            "<memory unit='MiB'>128</memory><os><type arch='x86_64'>hvm</type></os>"
            f"<devices>{disks}<interface type='network'>"
            "<source network='default'/></interface></devices></domain>"
        )
        virsh("define", str(tmp_path / "guest.xml"))
        cleanup.callback(virsh, "undefine", str(guest_id), "--checkpoints-metadata")
        yield guest, pool


@pytest.mark.parametrize("storage", ["ceph", "nfs"])
def test_a_vm_moves_between_a_kvm_cluster_and_the_zone(
    tmp_path, cloud, admin, storage, source_guest, restored_images
):
    """A KVM cluster's VM comes back as a new CloudStack VM, of the owner and
    on the offering, template and network chosen; a zone's VM as a domain of
    the KVM cluster on its network. Both start. A pool of the other kind is
    refused: no disk is converted."""
    server, vms, _ = cloud
    vm = vms[VMS[storage][0]]
    guest, dir_pool = source_guest
    ceph_pool = "libvirt-restore"
    # The pool of the VM's kind, and one of the other.
    kvm_pool, other_pool = (
        (ceph_pool, dir_pool) if storage == "ceph" else (dir_pool, ceph_pool)
    )
    name = guest.replace("ncb-source-", "ncb-moved-")
    for mine, lab in ((qemu_ssh_dir(), LAB_SSH_DIR), (qemu_tls_dir(), LAB_TLS_DIR)):
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.symlink_to(lab)

    def virsh(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["virsh", *args], capture_output=True, text=True)

    uuid = virsh("domuuid", guest).stdout.strip()
    local = {"name": "local", "uri": "qemu:///system"}
    cfg = AppConfig(
        repositories={"repositories": [{"name": "lab", "dir": str(tmp_path / "repo")}]},
        clusters=[
            {
                "name": "kvm",
                "hypervisors": [local],
                "vms": [{"uuid": uuid, "name": guest}],
            },
            {"name": "zone", "cloudstack": _zone(vm), "protection": {"mode": "all"}},
        ],
        virtual_infrastructure=[server],
    )
    app = create_api_app(config=cfg, config_path=tmp_path / "c.yaml")

    async def listed(command: str, key: str) -> list[dict]:
        async with cloudstack.Api(admin, timeout=30) as api:
            return await api.list(command, key)

    (own,) = [
        v
        for v in asyncio.run(listed("listVolumes", "volume"))
        if v.get("virtualmachineid") == vm.id
    ]

    async def scenario():
        async with cloudstack.Api(server, timeout=30) as api:
            spec = restore.vm_spec(await api.vm(vm.id))
            templates = await lookup.templates(api, vm.zone, spec.owner)
            assert spec.template in {t.id for t in templates}
        await app.state.inventory.refresh()
        effective = app.state.inventory.effective()
        kvm, zone = (
            next(c for c in effective.clusters if c.name == n) for n in ("kvm", "zone")
        )
        ours = next(v for v in kvm.vms if v.uuid == uuid)
        theirs = next(v for v in zone.vms if v.uuid == vm.id)
        jm = JobManager(lambda: effective)

        async def run(submit, *args, **kwargs):
            job = await submit(*args, **kwargs)
            await job.done.wait()
            return job

        _succeeded(await run(jm.submit_backup, kvm, ours, None))
        _succeeded(await run(jm.submit_backup, zone, theirs, None))
        cs_pool = own["storageid"]
        bare = await run(
            jm.submit_restore,
            zone,
            ours,
            pool=cs_pool,
            mode="new_vm",
            changes=Changes(name=name),
        )
        chosen = Changes(
            name=name,
            owner=spec.owner,
            offering=spec.offering,
            template=spec.template,
            nics=(NicChoice(0, network=spec.nics[0].network),),
        )
        new = await run(
            jm.submit_restore, zone, ours, pool=cs_pool, mode="new_vm", changes=chosen
        )
        onto = (NicChoice(0, network="default"),)
        defined = await run(
            jm.submit_restore,
            kvm,
            theirs,
            pool=kvm_pool,
            mode="define",
            changes=Changes(name=name, nics=onto),
        )
        converted = await run(
            jm.submit_restore,
            kvm,
            theirs,
            pool=other_pool,
            mode="define",
            changes=Changes(name=f"{name}-x", nics=onto),
        )
        return spec, bare, new, defined, converted

    try:
        spec, bare, new, defined, converted = asyncio.run(scenario())
        _succeeded(new, defined)
        assert bare.status == "failed" and "'owner', 'offering' and" in bare.error
        assert converted.status == "failed" and "pool" in converted.error
        found = asyncio.run(listed("listVirtualMachines", "virtualmachine"))
        (made,) = [v for v in found if v["name"] == name]
        assert (made["state"], made["templateid"]) == ("Stopped", spec.template)
        assert [n["networkid"] for n in made["nic"]] == [spec.nics[0].network]
        attached = [
            v
            for v in asyncio.run(listed("listVolumes", "volume"))
            if v.get("virtualmachineid") == made["id"]
        ]
        assert sorted((v["deviceid"], v["type"]) for v in attached) == [
            (0, "ROOT"),
            (1, "DATADISK"),
        ]
        assert {v["storageid"] for v in attached} == {own["storageid"]}
        started = asyncio.run(_cs(admin, "startVirtualMachine", id=made["id"]))
        assert started["virtualmachine"]["state"] == "Running"
        # The zone's VM on the KVM cluster: its one NIC on the network chosen.
        assert "default" in virsh("domiflist", name).stdout
        start = virsh("start", name)
        assert start.returncode == 0, start.stderr
        assert virsh("domstate", name).stdout.strip() == "running"
    finally:
        for made in asyncio.run(listed("listVirtualMachines", "virtualmachine")):
            if made["name"] == name:
                asyncio.run(
                    _cs(admin, "destroyVirtualMachine", id=made["id"], expunge="true")
                )
        for volume in asyncio.run(listed("listVolumes", "volume")):
            if volume["name"].startswith(name) and "vmname" not in volume:
                asyncio.run(_cs(admin, "deleteVolume", id=volume["id"]))
        virsh("destroy", name)
        virsh("undefine", name, "--checkpoints-metadata")
        if storage == "ceph":
            # What the zone's VM left in the local pool, and the source guest
            # in CloudStack's where its import failed.
            for copy in restored_images:
                subprocess.run([RBD, "rm", "--no-progress", copy.spec])
            image = f"cloudstack/{own['path']}"
            for snap in _own_snaps(image):
                subprocess.run([RBD, "snap", "rm", "--no-progress", f"{image}@{snap}"])
