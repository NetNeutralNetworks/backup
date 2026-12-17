"""Runs against the lab's CloudStack VMs, one per primary storage of their KVM
host: Ceph (`sudo make -C scripts cloudstack-vm`), NFS and local
(`cloudstack-qcow`), with nc-backup's certificate from CloudStack's CA
(`cloudstack-tls`). As root, under `scripts/lab.sh
cloudstack_exec` (the host's name and libnbd's certificate, as in the image):
set NC_BACKUP_LAB=cloudstack. Skipped otherwise. The host is reached as
nc-backup reaches any CloudStack host: libvirt and NBD over TLS, its own
commands over ssh with the lab's key."""

import asyncio
import hashlib
import os
import pathlib
import shlex
import shutil
import subprocess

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
from nc_backup.jobs.manager import JobManager
from nc_backup.virtual_infrastructure import cloudstack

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
    async with cloudstack._client(server, 30) as client:
        reply = await cloudstack._call(client, server, command, **params)
        while job := reply.get("jobid"):
            reply = await cloudstack._call(
                client, server, "queryAsyncJobResult", jobid=job
            )
            if reply["jobstatus"] == 0:
                await asyncio.sleep(2)
            else:
                assert reply["jobstatus"] == 1, reply
                break
    return reply


@pytest.fixture(scope="module")
def cloud():
    """The lab's CloudStack (admin keys), its VMs by name and their KVM host."""
    out = subprocess.run(
        ["bash", str(LAB_SH), "cloudstack_env"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    server = CloudStackServer(
        name="lab",
        url=env["CLOUDSTACK_URL"],
        api_key=env["CLOUDSTACK_API_KEY"],
        secret_key=env["CLOUDSTACK_SECRET_KEY"],
    )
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
        assert (job.status, job.error) == ("succeeded", None), job.lines[-10:]


def _zone(vm) -> dict:
    """The VM's zone as a cluster's link, its host reached as the lab sets it up."""
    return {
        "server": "lab",
        "zone": vm.zone,
        "uri": "qemu+tls://root@{fqdn}/system",
        "address": "ip",
        "nbd_tls": True,
    }


@pytest.mark.parametrize("storage", VMS)
def test_vms_are_matched_by_uuid_and_named(tmp_path, cloud, cs_host, storage):
    """The VM is listed under its CloudStack name and matched to the domain
    its KVM host runs, whose UUID is the VM's id."""
    server, vms, _ = cloud
    name, display = VMS[storage]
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


def test_backup_and_restore_on_ceph(tmp_path, cloud, cs_host):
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

    def restored_images() -> list[str]:
        out = subprocess.run([RBD, "ls", ceph_pool], capture_output=True, text=True)
        return [n for n in out.stdout.split() if rbd.RESTORE_TAG in n]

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
        (copy,) = [n for n in restored_images() if n.startswith(image.name)]
        assert _sha256(f"{ceph_pool}/{copy}") == _sha256(f"{image.spec}@{anchor}")
        assert "running" in _on_host(ip, f"virsh domstate {vm.id}")
    finally:
        for name in restored_images():
            subprocess.run([RBD, "rm", "--no-progress", f"{ceph_pool}/{name}"])
        for image in images.values():
            for snap in _own_snaps(image.spec):
                subprocess.run(
                    [RBD, "snap", "rm", "--no-progress", f"{image.spec}@{snap}"]
                )
    assert not _on_host(ip, "ls /run | grep '^nc-backup-ceph\\.' || true").strip()
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]


@pytest.mark.parametrize("storage", ["nfs", "local"])
def test_backup_restart_and_restore_of_qcow(tmp_path, cloud, cs_host, storage):
    """Full and incremental with virtnbdbackup, NBD over TLS. CloudStack's
    domains are transient: stopping the VM drops the domain with its
    checkpoints, and a backup then finds no VM. After a start the next
    incremental continues the chain (virtnbdbackup redefines the checkpoints
    from the repository). One more with the VM paused is restored as files
    only into the VM's own pool and must equal its disk."""
    server, vms, ip = cloud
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
        await _cs(server, "stopVirtualMachine", id=vm.id, forced="true")
        with pytest.raises(discovery.DomainNotFound):
            await jm.submit_backup(cluster, cluster.vms[0], None)
        await _cs(server, "startVirtualMachine", id=vm.id)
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
