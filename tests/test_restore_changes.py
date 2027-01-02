"""Where a restored VM is to differ from the one backed up: its name, a pool
per disk and what its NICs connect to; and the requests that carry them."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from conftest import FakeCloudStack, fake_locate, json_record, restore_refusal
from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, Hypervisor
from nc_backup.hypervisor import console, discovery, nics
from nc_backup.jobs.changes import Changes, NicChoice, check
from nc_backup.jobs.manager import JobManager
from nc_backup.routers import cloudstack as cloudstack_router
from nc_backup.store import JobStore
from nc_backup.virtual_infrastructure import lookup

UUID = "a1a1a1a1-1111-4111-8111-111111111111"
MAC1, MAC2 = "52:54:00:00:00:01", "52:54:00:00:00:02"
XML = f"""<domain><name>web</name><uuid>{UUID}</uuid><devices>
<disk type='file' device='disk'><driver type='qcow2'/>
  <source file='/pools/a/disk-a'/><target dev='vda'/></disk>
<disk type='file' device='disk'><driver type='qcow2'/>
  <source file='/pools/a/disk-b'/><target dev='vdb'/></disk>
<interface type='bridge'><mac address='{MAC1}'/><source bridge='br0'/>
  <virtualport type='openvswitch'/><model type='virtio'/></interface>
<interface type='network'><mac address='{MAC2}'/><source network='default'/>
</interface>
</devices></domain>"""

_VIRSH = r"""
import os, pathlib, sys

state = pathlib.Path(os.environ["FAKE_STATE"])
sub, args = sys.argv[3], sys.argv[4:]
with (state / "calls").open("a") as f:
    f.write(" ".join(["virsh", sub, *args]) + "\n")
if sub == "net-list":
    print("default\nlab")
elif sub == "domuuid":
    taken = state / "taken"
    sys.exit(0 if taken.exists() and args[-1] in taken.read_text().split() else 1)
elif sub == "dumpxml":
    print((state / "domain.xml").read_text())
elif sub == "define":
    (state / "defined.xml").write_text(open(args[0]).read())
    print("Domain defined")
elif sub == "start" and (state / "no-start").exists():
    sys.exit("error: no bootable device")
"""
_IP = (
    "import json, sys\n"
    "assert sys.argv[1:] == ['-j', 'link', 'show', 'type', 'bridge'], sys.argv\n"
    "print(json.dumps([{'ifname': 'br0'}, {'ifname': 'virbr0'}]))\n"
)
_OVS = "print('ovs1')\n"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A local hypervisor whose `virsh` and `ip` are stand-ins; returns the
    dir they keep their state in."""
    bin_dir, state = tmp_path / "bin", tmp_path / "host"
    bin_dir.mkdir()
    state.mkdir()
    for name, body in (("virsh", _VIRSH), ("ip", _IP), ("ovs-vsctl", _OVS)):
        tool = bin_dir / name
        tool.write_text(f"#!{sys.executable}\n{body}")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state))
    monkeypatch.setattr(discovery, "locate", fake_locate)
    return state


# ---- a definition's NICs -------------------------------------------------------


def test_nics_are_read_in_the_definitions_order():
    assert nics.parse(XML) == [
        nics.Nic("bridge", "br0", MAC1, "virtio"),
        nics.Nic("network", "default", MAC2, None),
    ]
    assert nics.parse("<domain/>") == []


def _rewritten(*choices: nics.Choice, xml: str = XML) -> list[ET.Element]:
    saved = nics.parse(XML)
    return list(
        ET.fromstring(nics.rewrite(xml, saved, list(choices))).iter("interface")
    )


def test_a_chosen_nic_moves_and_one_not_chosen_goes():
    (nic,) = _rewritten(nics.Choice(0, network="lab"))
    assert nic.get("type") == "network"
    assert [s.attrib for s in nic.findall("source")] == [{"network": "lab"}]
    # Open vSwitch settings belong to the bridge it was on.
    assert nic.find("virtualport") is None and nic.find("model") is not None
    first, second = _rewritten(nics.Choice(1, bridge="ovs9", ovs=True), nics.Choice(0))
    assert first.find("source").attrib == {"bridge": "br0"}  # as it was
    assert first.find("virtualport") is not None
    assert (second.get("type"), second.find("source").attrib) == (
        "bridge",
        {"bridge": "ovs9"},
    )
    assert second.find("virtualport").attrib == {"type": "openvswitch"}
    assert _rewritten() == []


def test_a_kept_mac_is_the_one_saved_for_that_nic():
    without = XML.replace(f"<mac address='{MAC1}'/>", "").replace(
        f"<mac address='{MAC2}'/>", "<mac address='52:54:00:ff:ff:ff'/>"
    )
    first, second = _rewritten(
        nics.Choice(0, keep_mac=True), nics.Choice(1, keep_mac=True), xml=without
    )
    assert [m.get("address") for m in first.findall("mac")] == [MAC1]
    assert [m.get("address") for m in second.findall("mac")] == [MAC2]


@pytest.mark.parametrize(
    "choices, why",
    [
        ([nics.Choice(2)], "the VM has no NIC 3"),
        ([nics.Choice(0), nics.Choice(0, bridge="br1")], "named twice"),
    ],
)
def test_a_choice_for_a_nic_the_vm_lacks_is_refused(choices, why):
    with pytest.raises(ValueError, match=why):
        nics.rewrite(XML, nics.parse(XML), choices)
    with pytest.raises(ValueError, match="no MAC address is saved for NIC 1"):
        nics.rewrite(XML, [], [nics.Choice(0, keep_mac=True)])


def test_a_host_lists_its_networks_and_bridges(host):
    hv = Hypervisor(name="hv1", uri="qemu:///system")
    found = nics.host_networks(hv)
    assert [(n.kind, n.name) for n in found] == [
        ("bridge", "br0"),
        ("bridge", "virbr0"),
        ("network", "default"),
        ("network", "lab"),
        ("ovs", "ovs1"),
    ]
    chosen = [
        nics.Choice(0, bridge="br0"),
        nics.Choice(1, bridge="ovs1"),
        nics.Choice(2),
    ]
    assert [c.ovs for c in nics.on_host(chosen, found, "hv1")] == [False, True, False]
    with pytest.raises(ValueError, match="hypervisor 'hv1' has no bridge 'default'"):
        nics.on_host([nics.Choice(0, bridge="default")], found, "hv1")

    def no_bridges(argv):
        if "net-list" in argv:
            return subprocess.CompletedProcess(argv, 0, "default\n", "")
        raise FileNotFoundError(argv[0])

    assert nics.host_networks(hv, runner=no_bridges) == [
        nics.HostNetwork("network", "default")
    ]

    def refused(argv):
        return subprocess.CompletedProcess(argv, 1, "", "no connection")

    with pytest.raises(RuntimeError, match="net-list failed: no connection"):
        nics.host_networks(hv, runner=refused)


# ---- what a mode takes ---------------------------------------------------------


@pytest.mark.parametrize(
    "changes, mode, zone, why",
    [
        (Changes(name="a"), "files_only", False, "'name' is for mode"),
        (Changes(owner={"projectid": "p"}), "define", False, "'owner' is for mode"),
        (Changes(offering="o"), "volumes", True, "'offering' is for mode new_vm"),
        (Changes(template="t"), "volumes", True, "'template' is for mode new_vm"),
        (Changes(nics=()), "replace", True, "'nics' is for mode"),
        (Changes(start=True), "files_only", False, "'start' is for mode"),
        (Changes(start=True), "volumes", True, "'start' is for mode"),
        (Changes(start=True), "replace", True, "'start' is for mode"),
        (Changes(name="web_1"), "new_vm", True, "a CloudStack name is letters"),
        (Changes(name="1web"), "volumes", True, "a CloudStack name is letters"),
        (Changes(nics=(NicChoice(0), NicChoice(0))), "define", False, "named twice"),
        (Changes(nics=(NicChoice(0, bridge="b"),)), "new_vm", True, "not a 'bridge'"),
        (Changes(nics=(NicChoice(0, ip="10.0.0.1"),)), "define", False, "leave 'ip'"),
        (
            Changes(nics=(NicChoice(0, "n", "b"),)),
            "define",
            False,
            "a 'bridge' or a 'network', not both",
        ),
    ],
)
def test_a_change_the_mode_cannot_make_is_refused(changes, mode, zone, why):
    with pytest.raises(ValueError, match=why):
        check(changes, mode, zone=zone, redefine=False)


def test_changes_a_mode_takes():
    check(Changes(), "files_only", zone=False, redefine=True)
    check(Changes(name="web_1.copy"), "define", zone=False, redefine=False)
    check(
        Changes(name="web-1", offering="o", nics=()),
        "new_vm",
        zone=True,
        redefine=False,
    )
    check(Changes(start=True), "define", zone=False, redefine=False)
    check(Changes(start=True), "new_vm", zone=True, redefine=False)
    with pytest.raises(ValueError, match="'redefine' keeps the original name"):
        check(Changes(name="web"), "define", zone=False, redefine=True)
    with pytest.raises(ValueError, match="'start' is for a new VM"):
        check(Changes(start=True), "define", zone=False, redefine=True)


# ---- a restore of a file chain -------------------------------------------------


def _writes_disks(tmp_path) -> str:
    """A virtnbdrestore that says how it was run and writes each disk asked."""
    stub = tmp_path / "restore"
    stub.write_text(
        '#!/bin/bash\necho "$@" >>"$FAKE_STATE/restores"\n'
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '-o) out="$2"; shift ;; -d) disk="$2"; shift ;; esac; shift; done\n'
        '[ "$out" = verify ] && exit 0\n'  # a verify writes nothing
        'mkdir -p "$out"\n'
        'for d in a b; do [ -n "$disk" ] && [ "$disk" != "vd$d" ] || '
        'echo "$d" >"$out/disk-$d"; done\n'
        'if [ -f "$0.error" ]; then cat "$0.error"; fi\n'  # logged, exit 0
    )
    stub.chmod(0o755)
    return str(stub)


def _kvm(tmp_path, monkeypatch):
    """A KVM cluster on the local host with a qcow2 chain of two disks and
    two file pools, `a` and `b`."""
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r", "dir": str(tmp_path / "b")}]},
        config={"runner": {"restore_command": _writes_disks(tmp_path)}},
        clusters=[
            {
                "name": "kvm",
                "hypervisors": [{"name": "hv1", "uri": "qemu:///system"}],
                "vms": [{"uuid": UUID, "name": "web"}],
            }
        ],
    )
    chain = tmp_path / "b" / UUID / "rot" / "chain"
    chain.mkdir(parents=True)
    for name in ("vda.full.data", "vdb.full.data"):
        (chain / name).write_bytes(b"x")
    (chain / "vmconfig.virtnbdbackup.0.xml").write_text(XML)

    def pool_path(hv, pool, *a, **k):
        if pool not in ("a", "b"):
            raise discovery.PoolNotFound(pool)
        return tmp_path / "pools" / pool

    monkeypatch.setattr(discovery, "resolve_pool_path", pool_path)
    return cfg


def _restore(cfg, **request):
    async def scenario():
        cluster = cfg.clusters[0]
        job = await JobManager(lambda: cfg).submit_restore(
            cluster, cluster.vms[0], **request
        )
        await job.done.wait()
        return job

    return asyncio.run(scenario())


def _refusal(cfg, **request) -> str:
    cluster = cfg.clusters[0]
    submit = JobManager(lambda: cfg).submit_restore(cluster, cluster.vms[0], **request)
    return asyncio.run(restore_refusal(submit))


def test_each_disk_goes_to_its_own_pool(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    job = _restore(
        cfg, pool="a", mode="files_only", changes=Changes(pools={"vdb": "b"})
    )
    assert (job.status, job.error) == ("succeeded", None)
    pools = tmp_path / "pools"
    assert [p.name for p in (pools / "a" / UUID).iterdir()] == ["disk-a"]
    assert [p.name for p in (pools / "b" / UUID).iterdir()] == ["disk-b"]
    assert len((host / "restores").read_text().splitlines()) == 2
    # One pool for all of them is one run, as without `pools`.
    job = _restore(
        cfg, mode="files_only", changes=Changes(pools={"vda": "b", "vdb": "b"})
    )
    assert job.status == "succeeded"
    assert len((host / "restores").read_text().splitlines()) == 3


def test_pools_a_restore_does_not_take(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    for request, why in (
        ({"changes": Changes(pools={"vda": "a"})}, "'pool' is required"),
        (
            {"pool": "a", "changes": Changes(pools={"vdb": "b"})},
            "the file disks of a defined VM go to one pool",
        ),
        (
            {"pool": "a", "changes": Changes(pools={"vdc": "b"})},
            "'pools' names disk 'vdc', which is not restored",
        ),
        (
            {
                "pool": "a",
                "mode": "files_only",
                "disks": ["vda"],
                "changes": Changes(pools={"vdb": "b"}),
            },
            "'pools' names disk 'vdb', which is not restored",
        ),
        (
            {"pool": "a", "mode": "files_only", "changes": Changes(pools={"vdb": "x"})},
            "no active filesystem storage pool 'x'",
        ),
    ):
        assert why in _refusal(cfg, **request)
    assert not (host / "restores").exists()


def test_a_defined_vm_gets_its_name_and_nics(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    # As virtnbdrestore leaves it: new uuid, libvirt's own MAC addresses.
    defined = XML.replace(UUID, "new-uuid").replace(MAC1, "52:54:00:aa:aa:aa")
    (host / "domain.xml").write_text(defined.replace("<name>web<", "<name>copy<"))
    changes = Changes(
        name="copy",
        nics=(NicChoice(0, bridge="ovs1", keep_mac=True), NicChoice(1, network="lab")),
    )
    job = _restore(cfg, pool="a", changes=changes)
    assert (job.status, job.error) == ("succeeded", None)
    (run,) = (host / "restores").read_text().splitlines()
    assert "-c -D -N copy" in run
    calls = (host / "calls").read_text().splitlines()
    assert calls[0] == "virsh domuuid copy"
    assert "virsh dumpxml --inactive --security-info copy" in calls
    domain = ET.fromstring((host / "defined.xml").read_text())
    assert (domain.findtext("name"), domain.findtext("uuid")) == ("copy", "new-uuid")
    first, second = domain.iter("interface")
    assert first.find("source").attrib == {"bridge": "ovs1"}
    assert first.find("virtualport").attrib == {"type": "openvswitch"}
    assert first.find("mac").get("address") == MAC1
    assert second.find("source").attrib == {"network": "lab"}
    assert second.find("mac").get("address") == MAC2  # libvirt's, left alone
    assert any("NICs connected as chosen" in line for line in job.lines)


def test_a_new_vm_is_started_when_asked(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    (host / "domain.xml").write_text(XML.replace("<name>web<", "<name>copy<"))

    def calls() -> list[str]:
        made = (host / "calls").read_text().splitlines()
        (host / "calls").unlink()
        return made

    assert _restore(cfg, pool="a", changes=Changes(name="copy")).status == "succeeded"
    assert "virsh start copy" not in calls()
    job = _restore(cfg, pool="a", changes=Changes(name="copy", start=True))
    assert (job.status, job.error) == ("succeeded", None)
    assert calls()[-1] == "virsh start copy"
    assert job.lines[-1].endswith("started copy")
    # Once its NICs are connected as chosen.
    changes = Changes(name="copy", start=True, nics=(NicChoice(0, bridge="br0"),))
    assert _restore(cfg, pool="a", changes=changes).status == "succeeded"
    assert [c.split()[1] for c in calls()][-3:] == ["dumpxml", "define", "start"]
    # One that does not start stays, and the job says so.
    (host / "no-start").touch()
    job = _restore(cfg, pool="a", changes=Changes(name="copy", start=True))
    assert job.status == "failed"
    assert job.error == "copy is defined, but did not start: error: no bootable device"
    refusal = _refusal(cfg, pool="a", redefine=True, changes=Changes(start=True))
    assert "'start' is for a new VM" in refusal


BAR = "restoring disk [vda]:   0%|          | 0.00/1.00G [00:00<?, ?B/s]"
# Each logged by a virtnbdrestore that then exits 0, and the error kept.
LOGGED = [
    (json_record("Data size mismatch", "ERROR"), "Data size mismatch"),
    (json_record("no space left", "CRITICAL"), "no space left"),
    # While its progress bar is drawn, on the bar's line.
    (BAR + json_record("failed write", "ERROR"), "failed write"),
    # An exception without a message.
    (json_record("", "ERROR", exception="Traceback …\nTimeoutError"), "TimeoutError"),
    (json_record(" ", "ERROR"), "no message"),
]


@pytest.mark.parametrize("output, error", LOGGED)
def test_a_restore_that_logged_an_error_starts_no_vm(
    tmp_path, monkeypatch, host, output, error
):
    """virtnbdrestore before 2.59 exits 0 on a disk it did not write whole."""
    cfg = _kvm(tmp_path, monkeypatch)
    (tmp_path / "restore.error").write_text(output + "\n")
    job = _restore(cfg, pool="a", changes=Changes(name="copy", start=True))
    assert job.status == "failed" and job.error == (
        f"copy is defined, not started: the restore reported an error: {error}"
    )
    assert "virsh start copy" not in (host / "calls").read_text().splitlines()
    # The record is in the job's log, out of the progress frame.
    assert error == "no message" or any(line.endswith(error) for line in job.lines)
    assert job.progress in (None, BAR)


def test_a_warning_keeps_no_vm_from_starting(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    (tmp_path / "restore.error").write_text(json_record("slow", "WARNING") + "\n")
    job = _restore(cfg, pool="a", changes=Changes(name="copy", start=True))
    assert (job.status, job.error) == ("succeeded", None)
    assert "virsh start copy" in (host / "calls").read_text().splitlines()


VNC = "<graphics type='vnc' port='-1' listen='{0}'><listen type='address' address='{0}'/></graphics>"


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "::"])
def test_a_console_any_host_can_bind_stays(address):
    xml = XML.replace("<devices>", f"<devices>{VNC.format(address)}")
    assert console.on_host_default(xml) is None
    assert console.on_host_default(XML) is None


def test_a_copys_console_leaves_the_address_of_one_host(tmp_path, monkeypatch, host):
    """As CloudStack defines a VM: its console on the host's own address."""
    cfg = _kvm(tmp_path, monkeypatch)
    xml = XML.replace("<devices>", f"<devices>{VNC.format('10.1.2.3')}")
    chain = tmp_path / "b" / UUID / "rot" / "chain"
    (chain / "vmconfig.virtnbdbackup.0.xml").write_text(xml)
    (host / "domain.xml").write_text(xml)
    job = _restore(cfg, pool="a")
    assert (job.status, job.error) == ("succeeded", None)
    (graphics,) = ET.fromstring((host / "defined.xml").read_text()).iter("graphics")
    assert graphics.attrib == {"type": "vnc", "port": "-1"} and not list(graphics)
    assert any("console on the host's default address" in line for line in job.lines)
    # The original, defined again, is as it was saved.
    (host / "defined.xml").unlink()
    job = _restore(cfg, pool="a", redefine=True)
    assert job.status == "succeeded" and not (host / "defined.xml").exists()


def test_nics_and_names_a_host_does_not_take(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    (host / "taken").write_text("web")
    for changes, why in (
        (Changes(name="web"), "hypervisor 'hv1' already has a VM named 'web'"),
        (Changes(nics=(NicChoice(0, bridge="br7"),)), "has no bridge 'br7'"),
        (Changes(nics=(NicChoice(0, network="br0"),)), "no libvirt network 'br0'"),
        (Changes(nics=(NicChoice(2),)), "the VM has no NIC 3"),
    ):
        assert why in _refusal(cfg, pool="a", changes=changes)
    assert not (host / "restores").exists()  # nothing was written


def test_a_dry_run_checks_and_queues_nothing(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    jm = JobManager(lambda: cfg)
    cluster = cfg.clusters[0]

    async def dry(**request):
        return await jm.submit_restore(cluster, cluster.vms[0], dry_run=True, **request)

    job = asyncio.run(dry(pool="a", changes=Changes(name="copy")))
    assert (job.hypervisor, job.status, job.nbd_port) == ("hv1", "queued", None)
    assert jm._jobs == {} and jm._active == {} and not (host / "restores").exists()
    with pytest.raises(Exception, match="no active filesystem storage pool 'x'"):
        asyncio.run(dry(pool="x"))
    assert jm._active == {}


# ---- the API -------------------------------------------------------------------


def _client(cfg, tmp_path) -> TestClient:
    return TestClient(create_api_app(config=cfg, config_path=tmp_path / "config.yaml"))


def _wait(client, job_id) -> dict:
    for _ in range(200):
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_a_restore_request_carries_the_changes(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    (host / "domain.xml").write_text(XML)
    body = {
        "pool": "a",
        "name": "copy",
        "nics": [{"nic": 1, "bridge": "br0", "keep_mac": True}],
    }
    with _client(cfg, tmp_path) as c:
        check = c.post(f"/api/v1/vms/{UUID}/restore/check", json=body)
        assert check.json() == {"ok": True, "error": None, "hypervisor": "hv1"}
        assert c.get("/api/v1/jobs").json()["jobs"] == []
        bad = {**body, "nics": [{"nic": 0, "network": "nowhere"}]}
        check = c.post(f"/api/v1/vms/{UUID}/restore/check", json=bad).json()
        assert check["ok"] is False
        assert check["error"] == "hypervisor 'hv1' has no libvirt network 'nowhere'"
        check = c.post(
            f"/api/v1/vms/{UUID}/restore/check", json={"pool": "a", "mode": "volumes"}
        )
        assert "takes a CloudStack zone" in check.json()["error"]
        resp = c.post(f"/api/v1/vms/{UUID}/restore", json=body)
        assert resp.status_code == 202
        assert _wait(c, resp.json()["id"])["status"] == "succeeded"
    (nic,) = ET.fromstring((host / "defined.xml").read_text()).iter("interface")
    assert nic.find("source").attrib == {"bridge": "br0"}
    assert nic.find("mac").get("address") == MAC2


@pytest.mark.parametrize(
    "field, value",
    [
        ("name", "-rf"),
        ("name", "a/b"),
        ("nics", [{"nic": 0, "bridge": "br0; reboot"}]),
        ("nics", [{"nic": 0, "bridge": "a-bridge-name-too-long"}]),
        ("nics", [{"nic": -1}]),
        ("nics", [{"nic": 0, "ip": "10.0.0.300"}]),
        ("owner", {"account": "acme"}),
        ("owner", {"domain": UUID, "account": "acme", "project": UUID}),
        ("owner", {"project": "not-an-id"}),
        ("offering", "o-1"),
        ("template", "t-1"),
        ("pools", {"../x": "a"}),
    ],
)
def test_a_malformed_change_is_no_request(tmp_path, monkeypatch, host, field, value):
    cfg = _kvm(tmp_path, monkeypatch)
    with _client(cfg, tmp_path) as c:
        resp = c.post(f"/api/v1/vms/{UUID}/restore", json={"pool": "a", field: value})
        assert resp.status_code == 422, resp.text


OTHER = "b2b2b2b2-2222-4222-8222-222222222222"
ONE = {"uuid": UUID, "pool": "a", "mode": "files_only"}
TWO = {"uuid": OTHER, "pool": "b", "mode": "files_only"}


def _two_vms(tmp_path, monkeypatch):
    """`_kvm` with a second VM, `OTHER`, that has a chain of its own."""
    cfg = _kvm(tmp_path, monkeypatch)
    kvm = cfg.clusters[0]
    vms = [*kvm.vms, kvm.vms[0].model_copy(update={"uuid": OTHER, "name": "db"})]
    chain = tmp_path / "b" / OTHER / "rot" / "chain"
    chain.mkdir(parents=True)
    (chain / "vda.full.data").write_bytes(b"x")
    (chain / "vmconfig.virtnbdbackup.0.xml").write_text(XML)
    return cfg.model_copy(update={"clusters": [kvm.model_copy(update={"vms": vms})]})


def test_a_batch_queues_one_restore_per_vm_or_none(tmp_path, monkeypatch, host):
    cfg = _two_vms(tmp_path, monkeypatch)
    one, two, other = ONE, TWO, OTHER
    with _client(cfg, tmp_path) as c:
        for restores, status, why in (
            ([one, one], 422, "a VM is listed twice"),
            ([one, {**two, "redefine": True}], 422, "never replaces"),
            ([one, {**two, "mode": "replace"}], 422, "never replaces"),
            ([one, {**two, "pool": None}], 400, f"VM {other}: 'pool' is required"),
            ([], 422, "at least 1"),
        ):
            resp = c.post("/api/v1/restores/batch", json={"restores": restores})
            assert (resp.status_code, why in resp.text) == (status, True), resp.text
        assert c.get("/api/v1/jobs").json()["jobs"] == []  # none was queued
        resp = c.post("/api/v1/restores/batch", json={"restores": [one, two]})
        assert resp.status_code == 202
        jobs = resp.json()["jobs"]
        assert [j["uuid"] for j in jobs] == [UUID, other]
        assert {_wait(c, j["id"])["status"] for j in jobs} == {"succeeded"}
        started = [
            (row["target"], row["detail"].split()[0])
            for row in c.get("/api/v1/audit?action=job.restore.start").json()["audit"]
        ]
        assert sorted(started) == sorted((j["uuid"], f"job={j['id']}") for j in jobs)
    assert (tmp_path / "pools" / "b" / other / "disk-a").exists()


def test_a_batch_with_a_busy_vm_queues_none(tmp_path, monkeypatch, host):
    cfg = _two_vms(tmp_path, monkeypatch)
    with _client(cfg, tmp_path) as c:
        jm = c.app.state.jobs
        jm._claim_vm(OTHER, "j1")
        resp = c.post("/api/v1/restores/batch", json={"restores": [ONE, TWO]})
        assert resp.status_code == 409
        assert resp.json()["detail"]["running_job"] == "j1"
        assert OTHER in resp.json()["detail"]["message"]
        assert c.get("/api/v1/jobs").json()["jobs"] == []
        assert not jm.is_active(UUID)  # the first VM is free again
        assert not (tmp_path / "pools").exists()
        jm._release_vm(OTHER)
        resp = c.post("/api/v1/restores/batch", json={"restores": [ONE, TWO]})
        assert resp.status_code == 202


def test_a_batch_that_cannot_be_stored_queues_none(tmp_path, monkeypatch, host):
    cfg = _two_vms(tmp_path, monkeypatch)

    def full(self, rows):
        raise sqlite3.OperationalError("database or disk is full")

    with _client(cfg, tmp_path) as c:
        jm = c.app.state.jobs
        with monkeypatch.context() as m:
            m.setattr(JobStore, "upsert_many", full)
            with pytest.raises(sqlite3.OperationalError):
                c.post("/api/v1/restores/batch", json={"restores": [ONE, TWO]})
        assert c.get("/api/v1/jobs").json()["jobs"] == []
        assert not jm.is_active(UUID) and not jm.is_active(OTHER)
        assert not (tmp_path / "pools").exists()


def test_a_cancelled_batch_starts_what_its_write_stored(tmp_path, monkeypatch, host):
    """A store write cannot be recalled: once it lands, its jobs run."""
    from nc_backup.routers.restores import BatchRestoreRequest

    cfg = _two_vms(tmp_path, monkeypatch)
    kvm = cfg.clusters[0]
    body = BatchRestoreRequest.model_validate({"restores": [ONE, TWO]})
    writing, go = threading.Event(), threading.Event()
    upsert_many = JobStore.upsert_many

    def slow(self, rows):
        writing.set()
        assert go.wait(5)
        upsert_many(self, rows)

    monkeypatch.setattr(JobStore, "upsert_many", slow)
    with _client(cfg, tmp_path) as c:
        jm = c.app.state.jobs

        async def cancelled_mid_write():
            requests = [(kvm, vm, r.submit()) for vm, r in zip(kvm.vms, body.restores)]
            task = asyncio.ensure_future(jm.submit_restores(requests))
            await asyncio.to_thread(writing.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert jm.is_active(UUID) and jm.is_active(OTHER)  # still held
            go.set()

        c.portal.call(cancelled_mid_write)
        for _ in range(200):
            jobs = c.get("/api/v1/jobs").json()["jobs"]
            if len(jobs) == 2:
                break
            time.sleep(0.02)
        assert {_wait(c, j["id"])["status"] for j in jobs} == {"succeeded"}
        assert not jm.is_active(UUID) and not jm.is_active(OTHER)
    assert (tmp_path / "pools" / "b" / OTHER / "disk-a").exists()


@pytest.mark.parametrize("kind", ["backup", "verify", "restores"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["", "interrupted"])
def test_shutdown_waits_for_a_cancelled_submission(
    tmp_path, monkeypatch, host, kind, interrupted
):
    """Its write goes on: shutdown waits for it, then drains the jobs it
    started, and whoever audits them is told though the caller is gone. A
    shutdown that is itself cancelled stops no submission."""
    from nc_backup.routers.restores import BatchRestoreRequest

    cfg = _two_vms(tmp_path, monkeypatch)
    kvm = cfg.clusters[0]
    writing, go = threading.Event(), threading.Event()
    seen = []
    with _client(cfg, tmp_path) as c:
        jm = c.app.state.jobs
        for name in ("upsert", "upsert_many"):

            def slow(self, *args, write=getattr(JobStore, name), **kwargs):
                writing.set()
                assert go.wait(5)
                return write(self, *args, **kwargs)

            monkeypatch.setattr(JobStore, name, slow)

        def submit():
            if kind == "backup":
                return jm.submit_backup(kvm, kvm.vms[0], None, accepted=seen.append)
            if kind == "verify":
                return jm.submit_verify(kvm, kvm.vms[0], accepted=seen.append)
            body = BatchRestoreRequest.model_validate({"restores": [ONE, TWO]})
            requests = [(kvm, vm, r.submit()) for vm, r in zip(kvm.vms, body.restores)]
            return jm.submit_restores(requests, accepted=seen.extend)

        async def scenario():
            task = asyncio.ensure_future(submit())
            await asyncio.to_thread(writing.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            closing = asyncio.ensure_future(jm.shutdown())
            await asyncio.sleep(0.05)
            assert not closing.done() and seen == []
            if interrupted:
                closing.cancel()
            go.set()
            await asyncio.wait([closing])
            for _ in range(500):
                if not jm._submissions:
                    break
                await asyncio.sleep(0.01)
            assert not jm._submissions
            assert closing.cancelled() == interrupted
            # Started; and drained, by a shutdown that ran to its end.
            return [interrupted or job.run_task.done() for job in seen if job.run_task]

        assert c.portal.call(scenario) == [True] * (2 if kind == "restores" else 1)


def test_batch_rows_are_written_together(tmp_path):
    store = JobStore(tmp_path / "history.db")
    row = {"uuid": UUID, "kind": "restore", "status": "queued", "created_at": "t"}
    with pytest.raises(sqlite3.Error):  # the second row cannot be bound
        store.upsert_many([row | {"id": "a"}, row | {"id": object()}])
    assert store.get("a") is None
    store.upsert_many([row | {"id": "a"}, row | {"id": "b"}])
    assert store.get("a") and store.get("b")


def test_what_a_restore_point_holds(tmp_path, monkeypatch, host):
    cfg = _kvm(tmp_path, monkeypatch)
    with _client(cfg, tmp_path) as c:
        url = f"/api/v1/vms/{UUID}/backups/rot/chain/source"
        source = c.get(url).json()
        assert (source["name"], source["engine"], source["cloudstack"]) == (
            "web",
            "virtnbd",
            None,
        )
        assert source["disks"] == [
            {
                "dev": dev,
                "format": "qcow2",
                "path": path,
                "ceph_pool": None,
                "image": None,
            }
            for dev, path in (("vda", "/pools/a/disk-a"), ("vdb", "/pools/a/disk-b"))
        ]
        assert source["nics"] == [
            {"kind": "bridge", "source": "br0", "mac": MAC1, "model": "virtio"},
            {"kind": "network", "source": "default", "mac": MAC2, "model": None},
        ]
        assert c.get(url, params={"until": "virtnbdbackup.9"}).status_code == 404
        assert c.get(url.replace("chain", "none")).status_code == 404
        networks = c.get("/api/v1/clusters/kvm/hypervisors/hv1/networks").json()
        assert {"kind": "ovs", "name": "ovs1"} in networks["networks"]
        assert c.get("/api/v1/clusters/kvm/cloudstack/domains").status_code == 400


# ---- CloudStack's lists --------------------------------------------------------

LISTS = {
    "listDomains": [
        {"id": "d-2", "name": "acme", "path": "ROOT/acme"},
        {"id": "d-1", "name": "ROOT", "path": "ROOT"},
        {"name": "no id"},
    ],
    "listAccounts": [{"name": "zeta"}, {"name": "Acme"}],
    "listProjects": [{"id": "p-1", "name": "migration"}],
    "listNetworks": [
        {
            "id": "n-2",
            "name": "web",
            "cidr": "10.0.1.0/24",
            "type": "Isolated",
            "zonename": "dc1",
        },
        {"id": "n-3", "name": "elsewhere", "zonename": "dc2"},
        {"id": "n-1", "name": "Db", "zonename": "dc1"},
    ],
    "listServiceOfferings": [
        {"id": "o-2", "name": "small", "cpunumber": 2, "memory": 4096},
        {"id": "o-1", "name": "custom", "iscustomized": True},
    ],
    "listTemplates": [
        {"id": "t-1", "name": "ubuntu", "ostypename": "Ubuntu 24.04"}
        | {"zonename": "dc1", "hypervisor": "KVM", "isready": True},
        # Not ready, another zone's, another hypervisor's: no choice.
        {"id": "t-2", "name": "a", "zonename": "dc1", "hypervisor": "KVM"},
        {"id": "t-3", "zonename": "dc2", "hypervisor": "KVM", "isready": True},
        {"id": "t-4", "zonename": "dc1", "hypervisor": "VMware", "isready": True},
    ],
}


def test_what_cloudstack_lists_for_a_restore():
    api = FakeCloudStack(lists=LISTS)

    async def read():
        owner = {"account": "Acme", "domainid": "d-2"}
        return (
            await lookup.domains(api),
            await lookup.owners(api, "d-2"),
            await lookup.networks(api, "dc1", owner),
            await lookup.offerings(api),
            await lookup.templates(api, "dc1", owner),
        )

    domains, owners, networks, offerings, templates = asyncio.run(read())
    assert [(t.id, t.name, t.os) for t in templates] == [
        ("t-1", "ubuntu", "Ubuntu 24.04")
    ]
    listed = {"templatefilter": "executable", "account": "Acme", "domainid": "d-2"}
    assert ("listTemplates", listed) in api.asked
    assert [(d.id, d.path) for d in domains] == [("d-1", "ROOT"), ("d-2", "ROOT/acme")]
    assert [a.name for a in owners.accounts] == ["Acme", "zeta"]
    assert [(p.id, p.name) for p in owners.projects] == [("p-1", "migration")]
    assert [(n.id, n.cidr) for n in networks] == [("n-1", None), ("n-2", "10.0.1.0/24")]
    assert [(o.id, o.cpu, o.memory, o.custom) for o in offerings] == [
        ("o-1", None, None, True),
        ("o-2", 2, 4096, False),
    ]
    assert ("listAccounts", {"domainid": "d-2"}) in api.asked
    assert ("listNetworks", {"account": "Acme", "domainid": "d-2"}) in api.asked


def test_a_zones_lists_are_served(tmp_path, monkeypatch):
    cfg = AppConfig(
        repositories={"repositories": [{"name": "r", "dir": str(tmp_path / "b")}]},
        clusters=[{"name": "zone", "cloudstack": {"server": "lab", "zone": "dc1"}}],
        virtual_infrastructure=[
            {"name": "lab", "url": "https://cs/api", "api_key": "k", "secret_key": "s"}
        ],
    )
    api = FakeCloudStack(lists=LISTS)
    monkeypatch.setattr(cloudstack_router, "Api", api)
    base = "/api/v1/clusters/zone/cloudstack"
    # These lookups don't need the background inventory poller.
    c = _client(cfg, tmp_path)
    assert c.get(f"{base}/domains").json()["domains"][0]["id"] == "d-1"
    owners = c.get(f"{base}/owners", params={"domain": UUID}).json()
    assert owners["projects"][0]["id"] == "p-1"
    assert ("listAccounts", {"domainid": UUID}) in api.asked
    assert c.get(f"{base}/offerings").json()["offerings"][0]["id"] == "o-1"
    templates = c.get(f"{base}/templates", params={"project": UUID}).json()
    assert templates["templates"][0]["id"] == "t-1"
    networks = c.get(f"{base}/networks", params={"project": UUID}).json()
    assert networks["networks"][0]["id"] == "n-1"
    assert api.asked[-1] == ("listNetworks", {"projectid": UUID})
    assert c.get(f"{base}/owners", params={"domain": "x"}).status_code == 422
    assert c.get(f"{base}/networks", params={"account": "a"}).status_code == 400
    assert c.get(f"{base}/templates", params={"domain": UUID}).status_code == 400
