"""A restore handed over to CloudStack: volumes, a VM's disks replaced, a new VM."""

from __future__ import annotations

import asyncio
import json

import pytest

from conftest import FakeCloudStack, fake_locate, json_record, restore_refusal
from nc_backup.config import AppConfig, Hypervisor
from nc_backup.hypervisor import discovery
from nc_backup.jobs import cloudstack as cs_jobs
from nc_backup.jobs.changes import Changes, NicChoice
from nc_backup.jobs.manager import Job, JobManager
from nc_backup.repository import catalog
from nc_backup.virtual_infrastructure import restore
from nc_backup.virtual_infrastructure.cloudstack import CloudStackError

UUID = "a1a1a1a1-1111-4111-8111-111111111111"
POOL = "b2b2b2b2-2222-4222-8222-222222222222"
VM = {
    "id": UUID,
    "name": "web",
    "displayname": "Web",
    "state": "Stopped",
    "zoneid": "z-1",
    "zonename": "dc1",
    "serviceofferingid": "o-1",
    "templateid": "t-1",
    "account": "acme",
    "domainid": "d-1",
    "nic": [
        {"networkid": "n-2", "isdefault": False},
        {"networkid": "n-1", "isdefault": True},
    ],
    "securitygroup": [{"id": "sg-1"}],
    "details": {"cpuNumber": "4", "memory": "8192", "rootdisksize": "20"},
    "boottype": "UEFI",
    "bootmode": "SECURE",
}
OWN = [
    {"id": "root", "name": "ROOT-1", "virtualmachineid": UUID, "deviceid": 0},
    {"id": "data", "name": "DATA-1", "virtualmachineid": UUID, "deviceid": 1},
]
XML = """<domain><devices>
<disk type='file' device='disk'><driver type='qcow2'/>
  <source file='/mnt/pool/disk-a'/><target dev='vda'/></disk>
<disk type='file' device='disk'><driver type='qcow2'/>
  <source file='/mnt/pool/disk-b'/><target dev='vdb'/></disk>
<disk type='file' device='cdrom'><target dev='hdc'/></disk>
</devices></domain>"""


def _said() -> tuple[list[str], restore.Say]:
    lines: list[str] = []
    return lines, lines.append


def test_device_id_is_the_place_of_the_disks_letter():
    assert [restore.device_id(d) for d in ("vda", "sdb", "hde")] == [0, 1, 4]
    for dev in ("vdaa", "nvme0n1", "vd", "../a"):
        with pytest.raises(ValueError, match="no CloudStack device id"):
            restore.device_id(dev)


def test_spec_holds_what_a_deploy_takes():
    spec = restore.vm_spec(VM)
    assert spec.networks == ["n-1", "n-2"]  # the default NIC's first
    assert spec.custom == {"cpuNumber": "4", "memory": "8192"}
    assert spec.owner == {"account": "acme", "domainid": "d-1"}
    assert (spec.zone, spec.zone_name, spec.boot_type) == ("z-1", "dc1", "UEFI")
    assert restore.vm_spec({**VM, "projectid": "p-1"}).owner == {"projectid": "p-1"}
    assert restore.vm_spec({k: v for k, v in VM.items() if k != "templateid"}) is None
    assert restore.VmSpec.model_validate_json(spec.model_dump_json()) == spec


def test_replace_swaps_each_device_and_keeps_the_vms_own_volume():
    api = FakeCloudStack(VM, OWN)
    lines, say = _said()
    asyncio.run(restore.replace_disks(api, UUID, {1: "new-b", 0: "new-a"}, say))
    place = {"virtualmachineid": UUID}
    assert api.jobs == [
        ("detachVolume", {"id": "root"}),
        ("attachVolume", {"id": "new-a", **place, "deviceid": "0"}),
        ("detachVolume", {"id": "data"}),
        ("attachVolume", {"id": "new-b", **place, "deviceid": "1"}),
    ]
    assert "device 0: detached ROOT-1 (root)" in lines
    # A device the VM has no volume on only gets one.
    api = FakeCloudStack(VM, OWN[:1])
    asyncio.run(restore.replace_disks(api, UUID, {1: "new-b"}, say))
    assert [command for command, _ in api.jobs] == ["attachVolume"]


def test_a_failed_swap_puts_the_vms_own_volumes_back():
    api = FakeCloudStack(VM, OWN, refuse={("attachVolume", "new-b")})
    lines, say = _said()
    with pytest.raises(CloudStackError, match="attachVolume: refused"):
        asyncio.run(restore.replace_disks(api, UUID, {0: "new-a", 1: "new-b"}, say))
    place = {"virtualmachineid": UUID}
    assert api.jobs[4:] == [
        ("attachVolume", {"id": "data", **place, "deviceid": "1"}),
        ("detachVolume", {"id": "new-a"}),
        ("attachVolume", {"id": "root", **place, "deviceid": "0"}),
    ]
    assert not [line for line in lines if line.startswith("not undone")]


@pytest.mark.parametrize("vm", [None, {**VM, "state": "Running"}])
def test_only_a_stopped_vms_disks_are_replaced(vm):
    api = FakeCloudStack(vm, OWN)
    with pytest.raises(CloudStackError, match="no such VM|Running"):
        asyncio.run(restore.replace_disks(api, UUID, {0: "new-a"}, print))
    assert api.jobs == []


def test_new_vm_is_deployed_like_the_spec_on_the_restored_disks():
    api = FakeCloudStack()
    spec = restore.vm_spec(VM)
    made = asyncio.run(restore.new_vm(api, spec, "web-2", {0: "new-a"}, print))
    assert made == "new"
    (deploy, params), *rest = api.jobs
    assert deploy == "deployVirtualMachine" and params == {
        "zoneid": "z-1",
        "serviceofferingid": "o-1",
        "templateid": "t-1",
        "name": "web-2",
        "displayname": "web-2",
        "startvm": "false",
        "account": "acme",
        "domainid": "d-1",
        "networkids": "n-1,n-2",
        "securitygroupids": "sg-1",
        "boottype": "UEFI",
        "bootmode": "SECURE",
        "details[0].cpuNumber": "4",
        "details[0].memory": "8192",
    }
    # The disk it was deployed with goes: never written.
    assert rest == [
        ("detachVolume", {"id": "empty"}),
        ("deleteVolume", {"id": "empty"}),
        ("attachVolume", {"id": "new-a", "virtualmachineid": "new", "deviceid": "0"}),
    ]


def test_spec_keeps_each_nic_in_full():
    nic = {
        "networkname": "web",
        "ipaddress": "10.0.1.5",
        "macaddress": "02:00:00:00:00:01",
    }
    vm = {**VM, "nic": [{"networkid": "n-1", "isdefault": True, **nic}]}
    assert restore.vm_spec(vm).saved_nics == [
        restore.Nic(
            network="n-1", network_name="web", ip="10.0.1.5", mac="02:00:00:00:00:01"
        )
    ]
    # A backup from before NICs were saved in full still has their networks.
    old = restore.vm_spec(VM).model_copy(update={"nics": []})
    assert [n.network for n in old.saved_nics] == ["n-1", "n-2"]


def test_new_vm_differs_where_asked():
    api = FakeCloudStack()
    spec = restore.vm_spec(VM)
    changes = restore.Changes(
        zone="z-2",
        owner={"projectid": "p-1"},
        offering="o-9",
        nics=[
            restore.Nic(network="n-7", ip="10.0.7.5", mac="02:00:00:00:00:07"),
            restore.Nic(network="n-8"),
        ],
    )
    asyncio.run(restore.new_vm(api, spec, "web-2", {0: "new-a"}, print, changes))
    params = api.jobs[0][1]
    assert params == {
        "zoneid": "z-2",
        "serviceofferingid": "o-9",
        "templateid": "t-1",
        "name": "web-2",
        "displayname": "web-2",
        "startvm": "false",
        "projectid": "p-1",
        "iptonetworklist[0].networkid": "n-7",
        "iptonetworklist[0].ip": "10.0.7.5",
        "iptonetworklist[0].mac": "02:00:00:00:00:07",
        "iptonetworklist[1].networkid": "n-8",
        # Security groups, key pairs and custom sizes are the original
        # owner's and offering's.
        "boottype": "UEFI",
        "bootmode": "SECURE",
    }


def test_new_vm_deletes_no_written_disk_and_goes_on_without_the_right_to():
    api = FakeCloudStack(refuse={"deleteVolume"})
    lines, say = _said()
    asyncio.run(restore.new_vm(api, restore.vm_spec(VM), "web-2", {0: "a"}, say))
    assert api.jobs[-1][0] == "attachVolume"
    assert "left detached: ROOT-9 (empty): deleteVolume: refused" in lines

    class Written(FakeCloudStack):
        async def list(self, command, key, **params):
            return [{**v, "state": "Ready"} for v in self.volumes]

    api = Written()
    asyncio.run(restore.new_vm(api, restore.vm_spec(VM), "web-2", {0: "a"}, say))
    assert "deleteVolume" not in [command for command, _ in api.jobs]


# ---- the job ---------------------------------------------------------------


def _zone(tmp_path, monkeypatch, api, restore_command="true"):
    """A zone cluster on a local host, as the inventory builds it, with a
    qcow2 chain of two disks; `api` is its CloudStack."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r", "dir": str(tmp_path / "b")}]},
        config={"runner": {"restore_command": restore_command}},
        clusters=[
            {"name": "kvm", "hypervisors": [{"name": "hv1", "uri": "qemu:///system"}]},
            {
                "name": "zone",
                "cloudstack": {"server": "lab", "zone": "dc1"},
                "vms": [{"uuid": UUID, "name": "web"}],
            },
        ],
        virtual_infrastructure=[
            {"name": "lab", "url": "https://cs/api", "api_key": "k", "secret_key": "s"}
        ],
    )
    hosts = [Hypervisor(name="hv1", uri="qemu:///system")]
    zone = cfg.clusters[1].model_copy(update={"hypervisors": hosts})
    cfg = cfg.model_copy(update={"clusters": [cfg.clusters[0], zone]})
    chain = tmp_path / "b" / UUID / "rot" / "chain"
    chain.mkdir(parents=True)
    for name in ("vda.full.data", "vdb.full.data"):
        (chain / name).write_bytes(b"x")
    (chain / "vmconfig.virtnbdbackup.0.xml").write_text(XML)
    pool = tmp_path / "pool"
    pool.mkdir()
    monkeypatch.setattr(discovery, "locate", fake_locate)
    monkeypatch.setattr(discovery, "resolve_pool_path", lambda *a, **k: pool)
    monkeypatch.setattr(cs_jobs, "Api", api)
    api.pools = [{"id": POOL, "zonename": "dc1", "state": "Up"}]
    return JobManager(lambda: cfg), cfg, chain, pool


def test_the_base_of_a_chain_without_increments_is_a_restore_point(
    tmp_path, monkeypatch
):
    """Alone it is the chain's latest state and not listed; under a
    differential it is listed."""
    api = FakeCloudStack({**VM, "state": "Running"}, OWN)
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api)
    for listed in ([], ["virtnbdbackup.0"]):
        assert catalog.restore_points(tmp_path / "b", UUID, "rot", "chain") == listed
        job = _restore(jm, cfg, pool=POOL, mode="volumes", until="virtnbdbackup.0")
        assert "-u virtnbdbackup.0" in " ".join(job.commands[0]["argv"])
        for dev in ("vda", "vdb"):
            (chain / f"{dev}.diff.1798716534.data").write_bytes(b"x")
    refusal = _refusal(jm, cfg, pool=POOL, mode="volumes", until="virtnbdbackup.1")
    assert "unknown restore point" in refusal


def test_the_base_of_a_copy_is_restored_by_its_point(tmp_path, monkeypatch):
    """virtnbdbackup saves a copy's definition as `vmconfig.copy.xml`."""
    api = FakeCloudStack({**VM, "state": "Running"}, OWN)
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api)
    for dev in ("vda", "vdb"):
        (chain / f"{dev}.full.data").rename(chain / f"{dev}.copy.data")
    (chain / "vmconfig.virtnbdbackup.0.xml").rename(chain / "vmconfig.copy.xml")
    job = _restore(jm, cfg, pool=POOL, mode="volumes", until="virtnbdbackup.0")
    assert "-u virtnbdbackup.0" in " ".join(job.commands[0]["argv"])
    refusal = _refusal(jm, cfg, pool=POOL, mode="volumes", until="virtnbdbackup.1")
    assert "unknown restore point" in refusal


def _restore(jm, cfg, cluster=1, **request):
    async def scenario():
        target = cfg.clusters[cluster]
        job = await jm.submit_restore(target, cfg.clusters[1].vms[0], **request)
        await job.done.wait()
        return job

    return asyncio.run(scenario())


def _refusal(jm, cfg, cluster=1, **request) -> str:
    target = cfg.clusters[cluster]
    submit = jm.submit_restore(target, cfg.clusters[1].vms[0], **request)
    return asyncio.run(restore_refusal(submit))


def _writes_disks(tmp_path) -> str:
    """A virtnbdrestore that writes each disk it is asked for."""
    stub = tmp_path / "restore"
    stub.write_text(
        '#!/bin/bash\nwhile [ $# -gt 0 ]; do case "$1" in\n'
        '-o) out="$2"; shift ;; -d) disk="$2"; shift ;; esac; shift; done\n'
        'mkdir -p "$out"\n'
        'for d in a b; do [ -n "$disk" ] && [ "$disk" != "vd$d" ] || '
        'echo "$d" >"$out/disk-$d"; done\n'
        'if [ -f "$0.error" ]; then cat "$0.error"; fi\n'  # logged, exit 0
    )
    stub.chmod(0o755)
    return str(stub)


def test_restored_files_become_volumes_of_the_vms_owner(tmp_path, monkeypatch):
    api = FakeCloudStack({**VM, "state": "Running"})
    jm, cfg, _, pool = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    job = _restore(jm, cfg, pool=POOL, mode="volumes")
    assert (job.status, job.error, job.level) == ("succeeded", None, "volumes")
    # Each file under a name of its own in the pool's directory, as listed.
    files = {p.name: p.read_text() for p in pool.iterdir() if p.is_file()}
    assert sorted(files.values()) == ["a\n", "b\n"] and "disk-a" not in files
    assert not list((pool / UUID).iterdir())
    imports = [params for command, params in api.jobs if command == "importVolume"]
    assert [command for command, _ in api.jobs] == ["importVolume"] * 2
    assert {p["path"] for p in imports} == set(files)
    for dev, params in zip(("vda", "vdb"), imports, strict=True):
        assert params["storageid"] == POOL
        assert params["name"].startswith("web-restored-")
        assert params["name"].endswith(f"-{dev}")
        assert (params["account"], params["domainid"]) == ("acme", "d-1")
    assert any("CloudStack: vda:" in line for line in job.lines)
    assert jm._active == {}


def test_one_disk_replaces_the_stopped_vms(tmp_path, monkeypatch):
    api = FakeCloudStack(VM, OWN)
    jm, cfg, _, pool = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    job = _restore(jm, cfg, pool=POOL, mode="replace", disks=["vdb"])
    assert (job.status, job.error) == ("succeeded", None)
    assert [p.read_text() for p in pool.iterdir() if p.is_file()] == ["b\n"]
    assert [command for command, _ in api.jobs] == [
        "importVolume",
        "detachVolume",
        "attachVolume",
    ]
    assert api.jobs[1][1] == {"id": "data"} and api.jobs[2][1]["deviceid"] == "1"


def test_a_failed_hand_over_fails_the_job_and_names_what_is_kept(tmp_path, monkeypatch):
    api = FakeCloudStack(VM, OWN, refuse={"detachVolume"})
    jm, cfg, _, pool = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    job = _restore(jm, cfg, pool=POOL, mode="replace")
    assert job.status == "failed"
    assert job.error == (
        "CloudStack: detachVolume: refused; imported volumes are kept: vol-1, vol-2"
    )
    assert jm._active == {}


def test_a_new_vm_comes_from_the_description_saved_with_the_chain(
    tmp_path, monkeypatch
):
    api = FakeCloudStack()  # CloudStack no longer has the VM
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm")
    assert "CloudStack does not describe this VM" in refusal
    (chain / restore.SPEC_FILE).write_text(restore.vm_spec(VM).model_dump_json())
    job = _restore(jm, cfg, pool=POOL, mode="new_vm")
    assert (job.status, job.error) == ("succeeded", None)
    commands = [command for command, _ in api.jobs]
    assert commands[:3] == ["importVolume", "importVolume", "deployVirtualMachine"]
    assert commands.count("attachVolume") == 2
    name = api.jobs[2][1]["name"]
    assert name.startswith("web-restored-") and "_" not in name and len(name) <= 63


def test_a_new_vm_is_started_when_asked(tmp_path, monkeypatch):
    api = FakeCloudStack({**VM, "state": "Running"}, OWN)
    jm, cfg, _, _ = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    job = _restore(jm, cfg, pool=POOL, mode="new_vm")
    assert job.status == "succeeded"
    assert "startVirtualMachine" not in [command for command, _ in api.jobs]
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=Changes(start=True))
    assert (job.status, job.error) == ("succeeded", None)
    # Once it has its disks.
    assert api.jobs[-2][0] == "attachVolume"
    assert api.jobs[-1] == ("startVirtualMachine", {"id": "new"})
    deploys = [p for command, p in api.jobs if command == "deployVirtualMachine"]
    assert job.lines[-1].endswith(f"started {deploys[-1]['name']}")
    # Cancelled while it got its disks: left as deployed.
    asked, ask = len(api.jobs), api.job

    async def cancelled(command, **params):
        if command == "attachVolume":
            for running in jm._active.values():
                assert await jm.cancel(running)
        return await ask(command, **params)

    api.job = cancelled
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=Changes(start=True))
    api.job = ask
    assert job.status == "cancelled"
    assert [command for command, _ in api.jobs[asked:]][-1] == "attachVolume"
    # Nor is one whose restore logged an error, though it exited 0.
    bar = "restoring disk [vda]:   0%|          | 0.00/1.00G [00:00<?, ?B/s]"
    for output, error in (
        (json_record("Data size mismatch", "ERROR"), "Data size mismatch"),
        (bar + json_record("failed write", "ERROR"), "failed write"),
        (json_record("", "ERROR", exception="Traceback\nTimeoutError"), "TimeoutError"),
    ):
        asked = len(api.jobs)
        (tmp_path / "restore.error").write_text(output + "\n")
        job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=Changes(start=True))
        assert job.status == "failed" and job.error.endswith(
            f" (new) is deployed, not started: the restore reported an error: {error}"
        )
        assert [command for command, _ in api.jobs[asked:]][-1] == "attachVolume"
    (tmp_path / "restore.error").unlink()
    # One that does not start stays, and the job says so.
    api.refuse.add("startVirtualMachine")
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=Changes(start=True))
    assert job.status == "failed"
    assert job.error.startswith("CloudStack: web-restored-")
    assert job.error.endswith(
        " (new) is deployed, but did not start: startVirtualMachine: refused"
    )
    for mode in ("volumes", "replace"):
        refusal = _refusal(jm, cfg, pool=POOL, mode=mode, changes=Changes(start=True))
        assert "'start' is for mode define or new_vm" in refusal


DOMAIN, PROJECT = (f"{c * 8}-0000-4000-8000-000000000000" for c in "dp")
LISTS = {
    "listZones": [{"id": "z-1", "name": "dc1"}, {"id": "z-2", "name": "dc2"}],
    "listAccounts": [{"name": "globex"}],
    "listProjects": [{"id": PROJECT, "name": "migration"}],
    "listNetworks": [
        {"id": "n-1", "name": "web", "cidr": "10.0.1.0/24", "zonename": "dc1"},
        {"id": "n-9", "name": "dr", "cidr": "10.0.9.0/24", "zonename": "dc1"},
    ],
    "listServiceOfferings": [
        {"id": "o-1", "name": "small"},
        {"id": "o-9", "name": "big"},
        {"id": "o-c", "name": "any size", "iscustomized": True},
    ],
    "listTemplates": [
        {"id": "t-9", "name": "ubuntu", "zonename": "dc1", "hypervisor": "KVM"}
        | {"isready": True, "ostypename": "Ubuntu 24.04"},
        {"id": "t-8", "name": "elsewhere", "zonename": "dc2", "hypervisor": "KVM"}
        | {"isready": True},
    ],
    "listVirtualMachines": [{"id": "x", "name": "taken"}],
}
NICS = [
    {"networkid": "n-2", "macaddress": "02:00:00:00:00:02"},
    {
        "networkid": "n-1",
        "isdefault": True,
        "macaddress": "02:00:00:00:00:01",
        "ipaddress": "10.0.1.15",
    },
]


def test_a_new_vm_for_another_owner_on_other_networks(tmp_path, monkeypatch):
    api = FakeCloudStack(lists=LISTS)  # the VM is gone: its MAC address is free
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    was = restore.vm_spec({**VM, "nic": NICS})
    (chain / restore.SPEC_FILE).write_text(was.model_dump_json())
    changes = Changes(
        name="web-dr",
        owner={"account": "globex", "domainid": DOMAIN},
        offering="o-9",
        nics=(NicChoice(1, network="n-9", ip="10.0.9.5"), NicChoice(0, keep_mac=True)),
    )
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
    assert (job.status, job.error) == ("succeeded", None)
    imports = [params for command, params in api.jobs if command == "importVolume"]
    assert {(p["account"], p["domainid"]) for p in imports} == {("globex", DOMAIN)}
    assert {p["name"] for p in imports} == {"web-dr-vda", "web-dr-vdb"}
    deploy = next(p for command, p in api.jobs if command == "deployVirtualMachine")
    assert deploy["name"] == "web-dr" and deploy["serviceofferingid"] == "o-9"
    assert (deploy["account"], deploy["domainid"]) == ("globex", DOMAIN)
    assert "securitygroupids" not in deploy and "details[0].memory" not in deploy
    # NIC 2 of the VM (n-2) goes first, on another network with its address;
    # the default NIC keeps its network and MAC address.
    assert {k: v for k, v in deploy.items() if k.startswith("iptonetworklist")} == {
        "iptonetworklist[0].networkid": "n-9",
        "iptonetworklist[0].ip": "10.0.9.5",
        "iptonetworklist[1].networkid": "n-1",
        "iptonetworklist[1].mac": "02:00:00:00:00:01",
    }
    owner = {"account": "globex", "domainid": DOMAIN}
    assert ("listNetworks", owner) in api.asked


def test_a_new_vm_of_one_cloudstack_never_had(tmp_path, monkeypatch):
    api = FakeCloudStack(lists=LISTS)  # as for a KVM cluster's VM
    jm, cfg, chain, pool = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    nics = (
        "<interface type='bridge'><mac address='52:54:00:00:00:01'/>"
        "<source bridge='br0'/></interface>"
        "<interface type='bridge'><source bridge='br1'/></interface>"
    )
    uefi = "<os firmware='efi'><loader secure='yes'/></os>"
    xml = XML.replace("<devices>", f"{uefi}<devices>{nics}")
    (chain / "vmconfig.virtnbdbackup.0.xml").write_text(xml)
    globex = {"account": "globex", "domainid": DOMAIN}
    given = {"owner": globex, "offering": "o-9", "template": "t-9"}
    one = (NicChoice(0, network="n-9", keep_mac=True),)
    for changes, why in (
        (Changes(owner=globex, offering="o-9"), "takes 'owner', 'offering' and"),
        (Changes(**given), "NIC 1: choose a network"),
        (Changes(**given | {"template": "t-8"}, nics=one), "template t-8 is not one"),
        (Changes(**given | {"offering": "o-c"}, nics=one), "'any size' takes a CPU"),
    ):
        refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
        assert why in refusal, refusal
    # No host of the zone starts a UEFI VM, which this one is.
    uefi = {"ueficapability": True}
    hosts = [{"zonename": "dc1"}, {"zonename": "dc2"} | uefi]
    api.lists = LISTS | {"listHosts": hosts}
    changes = Changes(**given, nics=one)
    refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
    assert "boots with UEFI, and zone 'dc1' has no host" in refusal
    assert api.jobs == [] and not list(pool.iterdir())
    hosts.append({"zonename": "dc1"} | uefi)
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
    assert (job.status, job.error) == ("succeeded", None)
    deploy = next(p for command, p in api.jobs if command == "deployVirtualMachine")
    assert (deploy["zoneid"], deploy["templateid"]) == ("z-1", "t-9")
    assert (deploy["serviceofferingid"], deploy["account"]) == ("o-9", "globex")
    assert (deploy["boottype"], deploy["bootmode"]) == ("UEFI", "SECURE")
    # Its second NIC is left out; the first keeps the MAC address libvirt had.
    assert {k: v for k, v in deploy.items() if k.startswith("iptonetworklist")} == {
        "iptonetworklist[0].networkid": "n-9",
        "iptonetworklist[0].mac": "52:54:00:00:00:01",
    }
    assert ("listTemplates", {"templatefilter": "executable", **globex}) in api.asked


def test_changes_cloudstack_does_not_take(tmp_path, monkeypatch):
    api = FakeCloudStack({**VM, "nic": NICS}, lists=LISTS)
    jm, cfg, _, pool = _zone(tmp_path, monkeypatch, api)
    globex = {"account": "globex", "domainid": DOMAIN}
    for changes, why in (
        (
            Changes(owner={"account": "nobody", "domainid": DOMAIN}),
            "no account 'nobody'",
        ),
        (Changes(offering="o-7"), "no compute offering o-7"),
        (Changes(template="t-7"), "template t-7 is not one its owner can deploy"),
        # n-2, which the second NIC was on, is not the new owner's.
        (Changes(owner=globex), "NIC 2: network n-2 is not one its owner can use"),
        (Changes(nics=(NicChoice(0, network="n-5"),)), "NIC 1: network n-5 is not"),
        (Changes(nics=(NicChoice(2, network="n-1"),)), "the VM has no NIC 3"),
        (
            Changes(nics=(NicChoice(0, network="n-9", ip="10.0.1.5"),)),
            "NIC 1: 10.0.1.5 is not in 10.0.9.0/24 of network 'dr'",
        ),
        (Changes(name="taken", nics=(NicChoice(0),)), "already has a VM named 'taken'"),
        # The VM is still there, with its addresses.
        (
            Changes(nics=(NicChoice(0, keep_mac=True),)),
            "NIC 1: the VM still has 02:00:00:00:00:01 on network 'web'",
        ),
        (
            Changes(nics=(NicChoice(0, ip="10.0.1.15"),)),
            "NIC 1: the VM still has 10.0.1.15 on network 'web'",
        ),
    ):
        refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
        assert why in refusal, refusal
    api.lists["listProjects"] = []
    changes = Changes(owner={"projectid": PROJECT})
    refusal = _refusal(jm, cfg, pool=POOL, mode="volumes", changes=changes)
    assert f"CloudStack has no project {PROJECT}" in refusal
    assert api.jobs == [] and not list(pool.iterdir()) and jm._active == {}


def test_a_new_vm_in_another_zone_of_the_server(tmp_path, monkeypatch):
    api = FakeCloudStack(lists=LISTS)  # the VM is gone; its description is saved
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api, _writes_disks(tmp_path))
    was = restore.vm_spec({**VM, "zoneid": "z-2", "zonename": "dc2", "nic": NICS})
    (chain / restore.SPEC_FILE).write_text(was.model_dump_json())
    # Its networks are the other zone's: they are chosen again.
    refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm")
    assert (
        "NIC 1: network n-1 is not" not in refusal and "NIC 2: network n-2" in refusal
    )
    changes = Changes(nics=(NicChoice(0, network="n-1"),))
    job = _restore(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
    assert (job.status, job.error) == ("succeeded", None)
    deploy = next(p for command, p in api.jobs if command == "deployVirtualMachine")
    assert deploy["zoneid"] == "z-1" and deploy["iptonetworklist[0].networkid"] == "n-1"
    # A description from another server names a zone this one does not have.
    elsewhere = was.model_copy(update={"zone_name": "other"})
    (chain / restore.SPEC_FILE).write_text(elsewhere.model_dump_json())
    refusal = _refusal(jm, cfg, pool=POOL, mode="new_vm", changes=changes)
    assert "this server has no zone 'other', which the VM was in" in refusal


def test_requests_a_zone_does_not_take(tmp_path, monkeypatch):
    api = FakeCloudStack({**VM, "state": "Running"}, OWN)
    jm, cfg, chain, pool = _zone(tmp_path, monkeypatch, api)
    for request, why in (
        ({"mode": "define"}, "is a CloudStack zone"),
        ({"mode": "new_vm", "disks": ["vda"]}, "restores every disk"),
        ({"mode": "replace"}, "the VM is Running: stop it in CloudStack first"),
        ({"mode": "volumes", "disks": ["vdc"]}, "disk 'vdc' is not in this backup"),
        ({"mode": "volumes", "until": "../x"}, "unknown restore point"),
        # a name virtnbdrestore would not find: it would restore the latest
        ({"mode": "volumes", "until": "foo.1"}, "unknown restore point"),
    ):
        assert why in _refusal(jm, cfg, pool=POOL, **request)
    refusal = _refusal(jm, cfg, cluster=0, pool=POOL, mode="volumes")
    assert "takes a CloudStack zone" in refusal
    # A pool CloudStack does not have Up in this zone is no target.
    api.pools[0]["state"] = "Maintenance"
    refusal = _refusal(jm, cfg, pool=POOL, mode="volumes")
    assert "not an Up pool of zone 'dc1'" in refusal
    api.pools[0]["state"] = "Up"
    api._vm = {**VM, "zonename": "dc2"}
    assert "zone 'dc1' has no VM" in _refusal(jm, cfg, pool=POOL, mode="replace")
    # Nothing was restored, asked of CloudStack or left reserved.
    assert api.jobs == [] and not list(pool.iterdir()) and jm._active == {}


def test_a_file_already_in_the_pool_is_not_written_over(tmp_path):
    jm = JobManager(lambda: AppConfig())
    src, dst = tmp_path / "restored", tmp_path / "taken"
    src.write_text("new")
    dst.write_text("old")
    hv = Hypervisor(name="hv1", uri="qemu:///system")
    with pytest.raises(Exception, match="ln restored failed"):
        jm._cloudstack_place(hv, src, dst, lambda argv: None)
    assert (src.read_text(), dst.read_text()) == ("new", "old")


def test_a_backup_saves_the_vms_description_and_does_not_fail_on_it(
    tmp_path, monkeypatch
):
    api = FakeCloudStack(VM)
    jm, cfg, chain, _ = _zone(tmp_path, monkeypatch, api)

    def save(cluster: str) -> list[str]:
        job = Job("j1", UUID, cluster, "backup", "full", output_dir=chain)
        asyncio.run(jm._cloudstack_save_spec(job, None))
        return job.lines

    assert save("kvm") == [] and not (chain / restore.SPEC_FILE).exists()
    assert save("zone") == []
    saved = json.loads((chain / restore.SPEC_FILE).read_text())
    assert (saved["name"], saved["template"], saved["zone_name"]) == (
        "web",
        "t-1",
        "dc1",
    )
    api._vm = None
    (line,) = save("zone")
    assert "VM description not saved: CloudStack does not describe this VM" in line
    assert json.loads((chain / restore.SPEC_FILE).read_text()) == saved
