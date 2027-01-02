"""RBD backup jobs end to end, against stand-in `rbd` and `virsh` commands.

The stand-ins are on PATH, so the real wrapper script and argv run; their state
(snapshots per image, domain state, the calls made) lives in a tmp dir.
"""

import asyncio
import datetime
import hashlib
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from compression import zstd

import pytest

from conftest import FakeCloudStack, fake_locate, restore_refusal
from nc_backup.repository import catalog
from nc_backup.hypervisor import discovery, vmstate
from nc_backup.jobs import cloudstack as cs_jobs
from nc_backup.jobs import rbd as jobs_rbd
from nc_backup.jobs.changes import Changes, NicChoice
from nc_backup.ceph import rbd, rbddiff
from nc_backup.config import AppConfig, CloudStackZone, state_dir
from nc_backup.hypervisor.discovery import Disk
from nc_backup.jobs.manager import JobManager

UUID = "11111111-1111-1111-1111-111111111111"

_RBD = r"""
import json, os, pathlib, struct, sys, time
import shutil

state = pathlib.Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]
with (state / "calls").open("a") as f:
    f.write("rbd " + " ".join(args) + "\n")
cmd = "-".join(args[:2]) if args[0] == "snap" else args[0]
# state/fail: the subcommands that fail, for the images named (else for all).
fail = state / "fail"
keys = fail.read_text().split() if fail.exists() else []
target = args[-2] if cmd == "export-diff" else args[-1]
images = [k for k in keys if "/" in k]
if cmd in keys and (not images or any(target.startswith(k) for k in images)):
    print(f"rbd: {cmd} failed", file=sys.stderr)
    sys.exit(1)
# state/together "<subcommand> <n>": it fails unless n of it run at once.
together = state / "together"
if together.exists() and together.read_text().split()[0] == cmd:
    started = state / f"started-{cmd}-{target.split('@')[0].replace('/', '_')}"
    started.touch()
    deadline = time.monotonic() + 10
    while len(list(state.glob(f"started-{cmd}-*"))) < int(together.read_text().split()[1]):
        if time.monotonic() > deadline:
            print(f"rbd: {cmd} ran alone", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.01)
# Commands that change the snapshots take turns: they may run at once.
if cmd in ("snap-create", "snap-rm", "import-diff"):
    import fcntl
    lock = open(state / "lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
snaps_file = state / "snaps.json"
snaps = json.loads(snaps_file.read_text()) if snaps_file.exists() else {}
if cmd == "snap-ls":
    print(json.dumps([{"id": i, "name": n} for i, n in enumerate(snaps.get(args[-1], []))]))
elif cmd == "snap-create":
    image, snap = args[-1].split("@")
    snaps.setdefault(image, []).append(snap)
elif cmd == "snap-rm":
    image, snap = args[-1].split("@")
    if snap not in snaps.get(image, []):
        print("rbd: no such snapshot", file=sys.stderr)
        sys.exit(2)
    snaps[image].remove(snap)
elif cmd == "export-diff":
    image, snap = args[-2].split("@")
    # state/hang: every export hangs, or the one of the image it names.
    hang = state / "hang"
    if hang.exists() and hang.read_text() in ("", image):
        time.sleep(60)
    parent = args[args.index("--from-snap") + 1] if "--from-snap" in args else None
    out = sys.stdout.buffer
    out.write(b"rbd diff v1\n")
    if parent:
        out.write(b"f" + struct.pack("<I", len(parent)) + parent.encode())
    out.write(b"t" + struct.pack("<I", len(snap)) + snap.encode())
    out.write(b"s" + struct.pack("<Q", 1 << 20))
    data = f"{image}@{snap}".encode()
    out.write(b"w" + struct.pack("<QQ", 0, len(data)) + data + b"e")
    print("Exporting image: 100% complete...done.", file=sys.stderr)
elif cmd in ("create", "rm"):
    images_file = state / "images.json"
    images = json.loads(images_file.read_text()) if images_file.exists() else []
    if (target in images) is (cmd == "create"):
        print(f"rbd: {cmd} error: image {'exists' if cmd == 'create' else 'missing'}", file=sys.stderr)
        sys.exit(17)
    images.append(target) if cmd == "create" else images.remove(target)
    images_file.write_text(json.dumps(images))
elif cmd == "import-diff":
    if (state / "hang").exists():
        time.sleep(60)
    data = sys.stdin.buffer.read()
    body = data[len(b"rbd diff v1\n"):]
    if body[:1] == b"f":
        body = body[5 + struct.unpack("<I", body[1:5])[0]:]
    snap = body[5:5 + struct.unpack("<I", body[1:5])[0]].decode()
    snaps.setdefault(target, []).append(snap)
    with (state / "imports").open("a") as f:
        f.write(f"{target} {snap} {len(data)}\n")
elif cmd == "diff":
    changed = state / "changed"
    length = int(changed.read_text()) if changed.exists() else 4096
    print(json.dumps([{"offset": 0, "length": length, "exists": "true"}]))
elif cmd == "du":
    print(json.dumps({"images": [{"name": "image", "used_size": 1000}]}))
elif cmd == "info":
    info = state / "info"
    print(info.read_text() if info.exists() else json.dumps({
        "name": "image", "size": 8192, "object_size": 1048576,
        "features": ["layering", "striping", "exclusive-lock", "operations"],
        "stripe_unit": 65536, "stripe_count": 4, "data_pool": "ec",
    }))
# Whole or not at all: exports run side by side and read it too.
tmp = state / f"snaps.{os.getpid()}"
tmp.write_text(json.dumps(snaps))
tmp.replace(snaps_file)
"""

_VIRSH = r"""
import os, pathlib, sys

state = pathlib.Path(os.environ["FAKE_STATE"])
sub = sys.argv[3]  # -c URI <subcommand> <uuid>
with (state / "calls").open("a") as f:
    f.write(f"virsh {sub}\n")
fail = state / "fail"
if fail.exists() and sub in fail.read_text().split():
    print(f"error: {sub} failed", file=sys.stderr)
    sys.exit(1)
domstate = state / "domstate"
if sub == "domstate":
    print(domstate.read_text() + "\n")
elif sub == "dumpxml":
    extra = {n: (state / n).read_text() if (state / n).exists() else "" for n in ("os", "devices")}
    print('''<domain type='kvm'>
  <name>guest</name>
  <uuid>11111111-1111-1111-1111-111111111111</uuid>
  <os>%(os)s</os>
  <devices>
    %(devices)s
    <disk type='file' device='cdrom'><source file='/iso'/><target dev='sda'/></disk>
    <disk type='network' device='disk'>
      <source protocol='rbd' name='libvirt/guest-vda'/><target dev='vda'/>
    </disk>
    <disk type='network' device='disk'>
      <source protocol='rbd' name='libvirt/guest-vdb'/><target dev='vdb'/>
    </disk>
    <disk type='file' device='disk'><source file='/x.qcow2'/><target dev='vdc'/></disk>
    <interface type='network'><mac address='52:54:00:00:00:01'/><source network='n'/></interface>
  </devices>
</domain>''' % extra)
elif sub == "guestinfo":
    if not (state / "guestinfo").exists():
        print("error: Guest agent is not responding", file=sys.stderr)
        sys.exit(1)
    print((state / "guestinfo").read_text())
elif sub == "qemu-agent-command":
    import base64, json
    command = json.loads(sys.argv[5])
    last = state / "guest-exec"
    if command["execute"] == "guest-exec":
        last.write_text(" ".join(command["arguments"]["arg"]))
        print(json.dumps({"return": {"pid": 7}}))
    else:
        args = last.read_text()
        out = base64.b64encode(f"manage-bde {args}".encode()).decode()
        off = "-ProtectionAsErrorLevel D:" in args
        print(json.dumps({"return": {"exited": True, "exitcode": int(off), "out-data": out}}))
elif sub == "pool-list":
    # state/pools: the host's libvirt rbd pools, if not these two.
    pools = state / "pools"
    print(pools.read_text() if pools.exists() else "vms\nscratchpool")
elif sub == "pool-dumpxml":
    ceph = {"vms": "libvirt", "scratchpool": "scratch"}[sys.argv[4]]
    # state/pool-access: how the pools reach Ceph, if they say.
    access = state / "pool-access"
    access = access.read_text() if access.exists() else ""
    print(f"<pool type='rbd'><name>{sys.argv[4]}</name><source><name>{ceph}</name>{access}</source></pool>")
elif sub == "secret-dumpxml":
    # state/secrets: the libvirt secrets the host has.
    secrets = state / "secrets"
    sys.exit(0 if secrets.exists() and sys.argv[4] in secrets.read_text() else 1)
elif sub == "dominfo":
    print("Autostart:      " + ("enable" if (state / "autostart").exists() else "disable"))
elif sub == "domuuid":
    if not (state / "defined.xml").exists():
        print("error: failed to get domain", file=sys.stderr)
        sys.exit(1)
    print("22222222-2222-2222-2222-222222222222\n")
elif sub == "net-list":
    print("n\nlab")
elif sub == "define":
    (state / "defined.xml").write_text(open(sys.argv[4]).read())
    print("Domain defined from /dev/stdin")
elif sub == "suspend":
    domstate.write_text("paused")
elif sub == "resume":
    if domstate.read_text() != "paused":
        print("error: domain is already running", file=sys.stderr)
        sys.exit(1)
    domstate.write_text("running")
"""


class Lab:
    """The stand-in hypervisor: its state dir and what was run against it."""

    def __init__(self, path):
        self.path = path
        (path / "domstate").write_text("running")

    def calls(self) -> list[str]:
        calls = self.path / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def snaps(self) -> dict[str, list[str]]:
        return json.loads((self.path / "snaps.json").read_text())

    def fail(self, *keys: str) -> None:
        (self.path / "fail").write_text(" ".join(keys))

    def domstate(self) -> str:
        return (self.path / "domstate").read_text()

    def images(self) -> list[str]:
        images = self.path / "images.json"
        return json.loads(images.read_text()) if images.exists() else []

    def imports(self) -> list[list[str]]:
        imports = self.path / "imports"
        return [line.split() for line in imports.read_text().splitlines()]

    def defined(self) -> ET.Element:
        return ET.fromstring((self.path / "defined.xml").read_text())


@pytest.fixture
def lab(tmp_path, monkeypatch):
    bin_dir, state = tmp_path / "bin", tmp_path / "lab"
    bin_dir.mkdir()
    state.mkdir()
    for name, body in (("rbd", _RBD), ("virsh", _VIRSH)):
        tool = bin_dir / name
        tool.write_text(f"#!{sys.executable}\n{body}")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state))
    monkeypatch.setattr(discovery, "locate", fake_locate)
    monkeypatch.setattr(jobs_rbd, "_RETRY_SECONDS", 0)
    return Lab(state)


def _disks(monkeypatch, *devs: str, extra: list[Disk] | None = None) -> None:
    disks = [Disk(dev, "network", rbd.Image("libvirt", f"guest-{dev}")) for dev in devs]
    disks += extra or []
    monkeypatch.setattr(discovery, "list_disks", lambda *a, **k: disks)


def _manager(tmp_path, **vm) -> tuple[JobManager, AppConfig]:
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "uri": "qemu:///system"}],
                "vms": [{"uuid": UUID, **vm}],
            }
        ],
    )
    return JobManager(lambda: cfg), cfg


async def _backup(jm, cfg, level=None):
    cluster = cfg.clusters[0]
    job = await jm.submit_backup(cluster, cluster.vms[0], level)
    await job.done.wait()
    return job


def _files(chain) -> set[str]:
    return {p.name for p in chain.iterdir()}


def test_full_then_incremental_then_skipped(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, threshold=1000)

    async def scenario():
        full = await _backup(jm, cfg)
        inc = await _backup(jm, cfg)
        (lab.path / "changed").write_text("10")  # 2 disks × 10 B < threshold
        return full, inc, await _backup(jm, cfg)

    full, inc, skipped = asyncio.run(scenario())
    assert (full.status, full.level, full.error) == ("succeeded", "full", None)
    assert (inc.status, inc.level, inc.error) == ("succeeded", "inc", None)
    assert skipped.status == "skipped"
    chain = full.output_dir
    assert inc.output_dir == chain and chain.parent.parent.name == UUID
    assert _files(chain) == {
        "chain.meta.json",
        "vda.full.data",
        "vda.full.data.sha256",
        "vda.full.data.idx",
        "vdb.full.data",
        "vdb.full.data.sha256",
        "vdb.full.data.idx",
        "vmconfig.ncbackup.0.xml",
        "vda.ncbackup.0.rbd.json",
        "vdb.ncbackup.0.rbd.json",
        "vda.inc.ncbackup.1.data",
        "vda.inc.ncbackup.1.data.sha256",
        "vda.inc.ncbackup.1.data.idx",
        "vdb.inc.ncbackup.1.data",
        "vdb.inc.ncbackup.1.data.sha256",
        "vdb.inc.ncbackup.1.data.idx",
        "vmconfig.ncbackup.1.xml",
        "vda.ncbackup.1.rbd.json",
        "vdb.ncbackup.1.rbd.json",
    }
    assert catalog.read_chain_meta(chain) == {
        "engine": "rbd",
        "compress": False,
        "compress_level": None,
        "disks": {"vda": "libvirt/guest-vda", "vdb": "libvirt/guest-vdb"},
    }
    # Only the newest point's snapshot stays on each image.
    anchor = f"ncbackup-{chain.name}-1"
    assert lab.snaps() == {"libvirt/guest-vda": [anchor], "libvirt/guest-vdb": [anchor]}
    diff = rbddiff.read(chain / "vdb.inc.ncbackup.1.data")
    assert (diff.from_snap, diff.to_snap) == (f"ncbackup-{chain.name}-0", anchor)
    # Each run: freeze, snapshot every disk, thaw — and only then export.
    calls = lab.calls()
    freeze = calls.index("virsh domfsfreeze")
    thaw = calls.index("virsh domfsthaw")
    creates = [i for i, c in enumerate(calls) if c.startswith("rbd snap create")]
    export = next(i for i, c in enumerate(calls) if c.startswith("rbd export-diff"))
    assert freeze < creates[0] < creates[1] < thaw < export
    assert calls.count("virsh domfsfreeze") == calls.count("virsh domfsthaw") == 2
    assert not (state_dir() / "rbd-frozen" / f"{UUID}.json").exists()
    assert jm._active == {}
    # The catalog reads the chain like any other.
    (row,) = catalog.list_chains(tmp_path / "b", UUID)
    assert row["engine"] == "rbd" and row["points"] == 2
    assert row["ceph_pools"] == ["libvirt"]
    # The job knows its engine and what it streamed (its I/O totals at least).
    assert full.summary()["engine"] == "rbd"
    assert full.streamed_bytes == sum(
        (chain / f"{dev}.full.data").stat().st_size for dev in ("vda", "vdb")
    )
    assert row["restore_points"] == ["ncbackup.0", "ncbackup.1"]
    assert row["disks"] == ["vda", "vdb"]
    # The wrapper script is not spelled out in the recorded commands.
    recorded = [" ".join(c["argv"]) for c in full.commands]
    assert any("<rbd-wrapper>" in c and "snap create" in c for c in recorded)
    assert not any("secret-get-value" in c for c in recorded)


def test_one_off_copy_leaves_the_chain_continuable(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path, raw=True)

    async def scenario():
        full = await _backup(jm, cfg)
        await asyncio.sleep(1.1)  # chain folders are named to the second
        copy = await _backup(jm, cfg, "copy")
        return full, copy, await _backup(jm, cfg)  # auto: continues the full

    full, copy, inc = asyncio.run(scenario())
    assert (copy.status, copy.level) == ("succeeded", "copy")
    assert copy.output_dir != full.output_dir
    assert "vda.copy.data" in _files(copy.output_dir)
    assert (inc.level, inc.output_dir) == ("inc", full.output_dir)
    assert lab.snaps() == {"libvirt/guest-vda": [f"ncbackup-{full.output_dir.name}-1"]}
    assert any("`raw` setting does not apply" in line for line in full.lines)
    assert any("exporting vda: libvirt/guest-vda" in line for line in full.lines)


def test_size_estimate_falls_back_to_the_provisioned_size(tmp_path, lab):
    jm, cfg = _manager(tmp_path)
    hv = cfg.clusters[0].hypervisors[0]
    disks = {d: rbd.Image("libvirt", f"guest-{d}") for d in ("vda", "vdb")}
    assert jm._rbd_provisioned(hv, disks, lambda argv: None) == 2 * 8192
    lab.fail("info")
    assert jm._rbd_provisioned(hv, disks, lambda argv: None) == 0


def test_shut_off_vm_is_not_frozen(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    (lab.path / "domstate").write_text("shut off")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "succeeded"
    assert not any("freeze" in c or "suspend" in c for c in lab.calls())


@pytest.mark.parametrize("devs,suspended", [(("vda",), False), (("vda", "vdb"), True)])
def test_no_guest_agent(tmp_path, monkeypatch, lab, devs, suspended):
    """Without an agent a single disk is snapshotted as it is; several disks
    need one moment in time, so the VM is suspended for the snapshots."""
    _disks(monkeypatch, *devs)
    lab.fail("domfsfreeze", "domfsthaw")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "succeeded"
    calls = lab.calls()
    assert ("virsh suspend" in calls) is suspended
    assert ("virsh resume" in calls) is suspended
    assert lab.domstate() == "running"
    assert any("guest agent did not freeze" in line for line in job.lines)
    assert not (state_dir() / "rbd-frozen" / f"{UUID}.json").exists()


def test_freeze_timeout_without_thaw_fails_and_keeps_the_marker(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda", "vdb")
    lab.fail("domfsthaw")
    jm, cfg = _manager(tmp_path)
    real = jm._rbd_exec

    def exec_with_hung_agent(argv, record):
        result = real(argv, record)
        if "domfsfreeze" in argv:
            result.returncode = jobs_rbd._TIMED_OUT
        return result

    monkeypatch.setattr(jm, "_rbd_exec", exec_with_hung_agent)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed" and "did not answer the freeze" in job.error
    assert (state_dir() / "rbd-frozen" / f"{UUID}.json").exists()
    assert "virsh suspend" not in lab.calls()  # no further step on the guest
    assert not any(c.startswith("rbd snap create") for c in lab.calls())


def test_snapshots_are_taken_at_once(tmp_path, monkeypatch, lab):
    """In one hypervisor session, so the guest is frozen for one round trip."""
    _disks(monkeypatch, "vda", "vdb")
    (lab.path / "together").write_text("snap-create 2")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "succeeded", job.error
    snap = f"ncbackup-{job.output_dir.name}-0"
    assert lab.snaps() == {"libvirt/guest-vda": [snap], "libvirt/guest-vdb": [snap]}
    calls = lab.calls()
    freeze, thaw = calls.index("virsh domfsfreeze"), calls.index("virsh domfsthaw")
    assert sorted(c for c in calls[freeze:thaw] if c.startswith("rbd ")) == [
        f"rbd snap create --no-progress libvirt/guest-{dev}@{snap}"
        for dev in ("vda", "vdb")
    ]
    # One command for both, its wrapper scripts shortened in the job detail.
    (batch,) = [c for c in job.commands if "snap create" in " ".join(c["argv"])]
    assert " ".join(batch["argv"]).count("<rbd-wrapper>") == 2


def test_failed_snapshot_is_undone_and_guest_thawed(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    lab.fail("snap-create", "libvirt/guest-vdb")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed"
    assert job.error.startswith("rbd snap create libvirt/guest-vdb")
    assert job.error.endswith("failed (exit code 1): rbd: snap-create failed")
    assert lab.snaps() == {"libvirt/guest-vda": []}  # vda's snapshot taken back
    assert "virsh domfsthaw" in lab.calls()
    assert not job.output_dir.exists()  # the new chain folder is gone
    assert jm._active == {}


def test_failed_incremental_keeps_the_chain(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        full = await _backup(jm, cfg)
        before = _files(full.output_dir)
        lab.fail("export-diff", "libvirt/guest-vdb")
        failed = await _backup(jm, cfg)
        files, snaps = _files(full.output_dir), lab.snaps()
        lab.fail()
        return full, before, failed, files, snaps, await _backup(jm, cfg)

    full, before, inc, files, snaps, retry = asyncio.run(scenario())
    assert (inc.status, inc.level) == ("failed", "inc")
    assert "export-diff of libvirt/guest-vdb failed" in inc.error
    assert files == before  # no partial or half point
    anchor = f"ncbackup-{full.output_dir.name}-0"
    assert snaps == {"libvirt/guest-vda": [anchor], "libvirt/guest-vdb": [anchor]}
    # The anchor is still there: the next backup continues the chain.
    assert inc.chain_intact is True
    assert (retry.status, retry.level) == ("succeeded", "inc")
    assert retry.output_dir == full.output_dir
    assert "vdb.inc.ncbackup.1.data" in _files(full.output_dir)
    moved = f"ncbackup-{full.output_dir.name}-1"
    assert lab.snaps() == {"libvirt/guest-vda": [moved], "libvirt/guest-vdb": [moved]}


def test_failed_incremental_that_leaves_a_snapshot_is_followed_by_a_full(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        full = await _backup(jm, cfg)
        lab.fail("export-diff", "snap-rm")
        failed = await _backup(jm, cfg)
        lab.fail()
        await asyncio.sleep(1.1)  # chain folders are named to the second
        return full, failed, await _backup(jm, cfg)

    full, failed, retry = asyncio.run(scenario())
    assert failed.status == "failed" and not failed.chain_intact
    assert (retry.status, retry.level) == ("succeeded", "full")
    assert retry.output_dir != full.output_dir
    # The full cleared the leftover and the old anchor before taking its own.
    assert lab.snaps() == {"libvirt/guest-vda": [f"ncbackup-{retry.output_dir.name}-0"]}


def test_disks_are_exported_side_by_side(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    (lab.path / "together").write_text("export-diff 2")
    published = []
    publish = jm._publish
    monkeypatch.setattr(
        jm,
        "_publish",
        lambda job, *event: published.append(event) or publish(job, *event),
    )

    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "succeeded", job.error
    assert {"vda.full.data", "vdb.full.data"} <= _files(job.output_dir)
    # Each export's output carries its disk: the UI shows one line per disk.
    for dev in ("vda", "vdb"):
        assert (
            "line",
            f"{dev}: Exporting image: 100% complete...done.",
        ) in published


def test_failed_export_stops_the_others(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    (lab.path / "hang").write_text("libvirt/guest-vda")
    lab.fail("export-diff", "libvirt/guest-vdb")

    t0 = time.monotonic()
    job = asyncio.run(_backup(jm, cfg))
    assert time.monotonic() - t0 < 30  # vda's export did not run its course
    assert job.status == "failed"
    assert "export-diff of libvirt/guest-vdb failed" in job.error
    assert lab.snaps() == {"libvirt/guest-vda": [], "libvirt/guest-vdb": []}
    assert not job.output_dir.exists() or not any(
        n.endswith(".partial") for n in _files(job.output_dir)
    )


async def _cancel_during_transfer(jm, job, lab, prefix):
    try:
        async with asyncio.timeout(10):
            while len({c for c in lab.calls() if c.startswith(prefix)}) < 2:
                assert not job.done.is_set(), job.error
                await asyncio.sleep(0.01)
            if job.kind == "restore":
                assert len(lab.images()) == 2
    finally:
        if not job.done.is_set():
            assert await jm.cancel(job.id) is True
            await asyncio.wait_for(job.done.wait(), timeout=10)


def test_cancel_during_export(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        full = await _backup(jm, cfg)
        (lab.path / "hang").touch()
        cluster = cfg.clusters[0]
        job = await jm.submit_backup(cluster, cluster.vms[0], None)
        await _cancel_during_transfer(jm, job, lab, "rbd export-diff --from")
        return full, job

    full, job = asyncio.run(scenario())
    assert job.status == "cancelled"
    assert job.chain_intact is True  # the next backup continues the chain
    anchor = [f"ncbackup-{full.output_dir.name}-0"]
    assert lab.snaps() == {"libvirt/guest-vda": anchor, "libvirt/guest-vdb": anchor}
    assert not any(n.endswith(".partial") for n in _files(full.output_dir))
    assert lab.calls().count("virsh domfsfreeze") == lab.calls().count(
        "virsh domfsthaw"
    )


def test_guest_that_stays_frozen_fails_the_job_and_keeps_the_marker(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda")
    lab.fail("domfsthaw")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed" and "still frozen" in job.error
    marker = state_dir() / "rbd-frozen" / f"{UUID}.json"
    assert json.loads(marker.read_text())["release"] == "domfsthaw"
    assert lab.snaps() == {"libvirt/guest-vda": []}
    # The next start (or backup) thaws it.
    lab.fail()
    jm.release_frozen_guests()
    assert not marker.exists()


def test_release_frozen_guests_resumes_only_a_paused_vm(tmp_path, lab):
    jm, _ = _manager(tmp_path)
    marker = state_dir() / "rbd-frozen" / f"{UUID}.json"
    marker.parent.mkdir(parents=True)
    payload = {"cluster": "c1", "hypervisor": "hv1", "release": "resume"}
    marker.write_text(json.dumps(payload))
    (lab.path / "domstate").write_text("paused")
    jm.release_frozen_guests()
    assert lab.domstate() == "running" and not marker.exists()
    # Nothing to resume: the marker goes, the VM is left alone.
    marker.write_text(json.dumps(payload))
    jm.release_frozen_guests()
    assert lab.domstate() == "running" and not marker.exists()
    # A marker that names no known hypervisor is kept and never acted on.
    marker.write_text(json.dumps({**payload, "hypervisor": "gone"}))
    before = lab.calls()
    jm.release_frozen_guests()
    assert marker.exists() and lab.calls() == before


def test_lost_anchor_snapshot_starts_a_new_chain(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        first = await _backup(jm, cfg)
        (lab.path / "snaps.json").write_text("{}")  # someone removed the snapshot
        await asyncio.sleep(1.1)  # chain folders are named to the second
        return first, await _backup(jm, cfg)

    first, second = asyncio.run(scenario())
    assert (second.status, second.level) == ("succeeded", "full")
    assert second.output_dir != first.output_dir
    assert lab.snaps() == {
        "libvirt/guest-vda": [f"ncbackup-{second.output_dir.name}-0"]
    }


def test_stale_snapshots_are_cleared_and_foreign_ones_kept(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    (lab.path / "snaps.json").write_text(
        json.dumps({"libvirt/guest-vda": ["ncbackup-old-3", "operator-snap"]})
    )
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "succeeded"
    assert lab.snaps() == {
        "libvirt/guest-vda": ["operator-snap", f"ncbackup-{job.output_dir.name}-0"]
    }


def test_chain_of_the_other_engine_is_not_continued(tmp_path):
    jm, cfg = _manager(tmp_path)
    vm = cfg.clusters[0].vms[0]
    now = datetime.datetime(2026, 5, 2, tzinfo=datetime.UTC)
    chain = tmp_path / "b" / UUID / "20260501_000000" / "20260501_010000"
    chain.mkdir(parents=True)
    (chain / "vda.full.data").touch()
    catalog.write_chain_meta(chain, False, None)  # a virtnbd chain
    assert jm._resolve_chain(vm, None, now, False, tmp_path / "b") == (chain, "inc")
    out, level = jm._resolve_chain(vm, None, now, False, tmp_path / "b", "rbd")
    assert level == "full" and out != chain


def test_an_unusable_rbd_disk_is_refused(tmp_path, monkeypatch, lab):
    jm, cfg = _manager(tmp_path)
    _disks(monkeypatch, extra=[Disk("vda", "network", None, "invalid pool name")])
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed" and "vda: invalid pool name" in job.error
    assert jm._active == {}


def test_mixed_vm_is_refused_whatever_disks_selects(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", extra=[Disk("vdb", "file")])
    for selected in (["vda"], ["vdb"]):
        jm, cfg = _manager(tmp_path, disks=selected)
        job = asyncio.run(_backup(jm, cfg))
        assert job.status == "failed"
        assert "Ceph RBD disks (vda) and other disks (vdb)" in job.error
        assert "a VM with both kinds is not backed up" in job.error
    assert lab.calls() == []


def test_unconfirmed_host_key_is_refused_before_any_command(tmp_path, monkeypatch, lab):
    """A `qemu+tls` host still runs rbd over ssh: without its host key in
    known_hosts the backup is refused up front, naming the host."""
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    hv = cfg.clusters[0].hypervisors[0]
    hv.fqdn, hv.uri = "fd33::1", "qemu+tls://root@[{fqdn}]/system"
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed" and "'hv1' (fd33::1) is not confirmed" in job.error
    assert lab.calls() == [] and jm._active == {}


def test_a_data_stream_gets_its_own_ssh_connection(tmp_path, monkeypatch):
    """Short commands share a connection per host; an export or import does
    not, so image data never queues behind them."""
    from nc_backup.config import qemu_ssh_dir
    from nc_backup.hypervisor import remote

    monkeypatch.setattr(remote, "_MUX_ROOM", 1000)  # tmp paths are long
    qemu_ssh_dir().mkdir(parents=True, exist_ok=True)
    (qemu_ssh_dir() / "id_ed25519").write_text("k")
    jm, cfg = _manager(tmp_path)
    hv = cfg.clusters[0].hypervisors[0]
    hv.fqdn, hv.uri = "h1.example.com", "qemu+ssh://root@{fqdn}/system"
    image = rbd.Image("libvirt", "guest-vda")
    assert "ControlMaster=auto" in jm._rbd_argv(hv, image, rbd.info(image))
    for args in (rbd.export_diff(image, "ncbackup-c-0"), rbd.import_diff(image)):
        argv = jm._rbd_argv(hv, image, args, stream=True)
        assert "ControlPath=none" in argv and "ControlMaster=auto" not in argv


def test_differential_adds_to_the_anchor_and_leaves_it(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]
    repo = tmp_path / "b"

    def latest(chain):
        files = catalog.chain_data_files(
            repo, UUID, chain.parent.name, chain.name, "vda"
        )
        return [f.name for f in files]

    async def scenario():
        full = await _backup(jm, cfg)
        first = await _backup(jm, cfg, "diff")
        await asyncio.sleep(1.1)  # differentials are named to the second
        second = await _backup(jm, cfg, "diff")
        chain = full.output_dir
        state = lab.snaps(), latest(chain)
        restore = await jm.submit_restore(cluster, cluster.vms[0])
        await restore.done.wait()
        inc = await _backup(jm, cfg)
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        return chain, first, second, state, restore, inc, verify

    chain, first, second, state, restore, inc, verify = asyncio.run(scenario())
    assert [(j.status, j.level, j.error) for j in (first, second, inc)] == [
        ("succeeded", "diff", None),
        ("succeeded", "diff", None),
        ("succeeded", "inc", None),
    ]
    assert first.output_dir == second.output_dir == inc.output_dir == chain
    one, two = (j.rbd.ident for j in (first, second))
    assert one.startswith("0-") and two.startswith("0-") and one < two
    assert {
        f"vda.diff.ncbackup.{two}.data",
        f"vda.diff.ncbackup.{two}.data.sha256",
        f"vdb.diff.ncbackup.{two}.data",
        f"vmconfig.ncbackup.{two}.xml",
        f"vda.ncbackup.{two}.rbd.json",
    } <= _files(chain)
    # Both start at the full's snapshot, which stayed the only one.
    anchor = f"ncbackup-{chain.name}-0"
    for ident in (one, two):
        diff = rbddiff.read(chain / f"vdb.diff.ncbackup.{ident}.data")
        assert diff.from_snap == anchor
        assert diff.to_snap == f"ncbackup-{chain.name}-{ident}"
    snaps, files = state
    assert snaps == {"libvirt/guest-vda": [anchor], "libvirt/guest-vdb": [anchor]}
    # The latest state is the full plus the newest differential ...
    assert files == ["vda.full.data", f"vda.diff.ncbackup.{two}.data"]
    assert restore.status == "succeeded"
    vda = lab.images()[0]
    assert [i[1] for i in lab.imports() if i[0] == vda] == [
        anchor,
        f"ncbackup-{chain.name}-{two}",
    ]
    assert lab.snaps()[vda] == []
    # ... until an increment replaces them; they are no restore points.
    assert inc.rbd.point == 1
    assert latest(chain) == ["vda.full.data", "vda.inc.ncbackup.1.data"]
    assert catalog.restore_points(repo, UUID, chain.parent.name, chain.name) == [
        "ncbackup.0",
        "ncbackup.1",
    ]
    assert lab.snaps()["libvirt/guest-vda"] == [f"ncbackup-{chain.name}-1"]
    # Verify still checks the replaced differentials.
    assert (verify.status, verify.error) == ("succeeded", None)
    assert (
        sum(".diff." in line and "sha256 matches" in line for line in verify.lines) == 4
    )


def test_the_base_is_restored_from_under_a_differential(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        full = await _backup(jm, cfg)
        await _backup(jm, cfg, "diff")
        job = await jm.submit_restore(cluster, cluster.vms[0], until="ncbackup.0")
        await job.done.wait()
        return full.output_dir, job

    chain, job = asyncio.run(scenario())
    assert catalog.restore_points(
        tmp_path / "b", UUID, chain.parent.name, chain.name
    ) == ["ncbackup.0"]
    assert (job.status, job.error) == ("succeeded", None)
    # Both images from the full's snapshot alone.
    assert [i[1] for i in lab.imports()] == [f"ncbackup-{chain.name}-0"] * 2


def test_restore_with_a_differential_uses_the_state_saved_with_it(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    cluster = cfg.clusters[0]

    async def scenario():
        full = await _backup(jm, cfg)
        diff = await _backup(jm, cfg, "diff")
        config = full.output_dir / f"vmconfig.ncbackup.{diff.rbd.ident}.xml"
        config.write_text(config.read_text().replace("<domain", "<domain id='7'", 1))
        ok = await jm.submit_restore(cluster, cluster.vms[0])
        await ok.done.wait()
        # One disk lost its differential: the disks no longer end together.
        (full.output_dir / f"vdb.diff.ncbackup.{diff.rbd.ident}.data").unlink()
        refusal = await restore_refusal(jm.submit_restore(cluster, cluster.vms[0]))
        assert "choose an earlier restore point" in refusal and "ncbackup.0" in refusal
        return ok

    ok = asyncio.run(scenario())
    assert (ok.status, ok.error) == ("succeeded", None)
    assert lab.defined().get("id") == "7"


def test_verify_on_demand(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]
    vm = cluster.vms[0]

    async def verify():
        job = await jm.submit_verify(cluster, vm)
        await job.done.wait()
        return job

    async def scenario():
        await _backup(jm, cfg)
        inc = await _backup(jm, cfg)
        good = await verify()
        data = inc.output_dir / "vda.inc.ncbackup.1.data"
        sidecar = data.with_name(data.name + ".sha256").read_text().split()
        assert sidecar == [hashlib.sha256(data.read_bytes()).hexdigest(), data.name]
        raw = bytearray(data.read_bytes())
        raw[-5] ^= 0xFF  # flip one data byte: still a well-formed diff
        data.write_bytes(raw)
        return good, await verify()

    good, bad = asyncio.run(scenario())
    assert (good.status, good.error) == ("succeeded", None)
    assert any("sha256 matches" in line for line in good.lines)
    assert good.progress == "Verifying vda.inc.ncbackup.1.data: 100% complete..."
    assert bad.status == "failed"
    assert "vda.inc.ncbackup.1.data: sha256 differs" in bad.error
    assert jm._active == {}


def test_verify_files_checks_the_chain_links(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        await _backup(jm, cfg)
        return await _backup(jm, cfg)

    chain = asyncio.run(scenario()).output_dir
    inc = chain / "vda.inc.ncbackup.1.data"
    lines: list[str] = []
    # The increment alone does not start where a full ends.
    problem = jobs_rbd.verify_files(
        [inc], None, lambda: False, lines.append, lambda *_: None
    )
    assert "starts at snapshot" in problem
    (chain / "vda.full.data").write_bytes(b"rbd diff v1\n")
    problem = jobs_rbd.verify_files(
        [chain / "vda.full.data", inc],
        None,
        lambda: False,
        lines.append,
        lambda *_: None,
    )
    assert problem.startswith("vda.full.data:")


# ---- restore ------------------------------------------------------------------


def _restore_scenario(jm, cfg, **request):
    """Full + incremental of a two-disk VM, then one restore of that chain."""

    async def scenario():
        cluster = cfg.clusters[0]
        full = await _backup(jm, cfg)
        await _backup(jm, cfg)
        job = await jm.submit_restore(cluster, cluster.vms[0], **request)
        await job.done.wait()
        return full.output_dir, job

    return asyncio.run(scenario())


def test_restore_into_new_images_and_define_a_copy(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    chain, job = _restore_scenario(jm, cfg)
    assert (job.status, job.error, job.kind) == ("succeeded", None, "restore")
    vda, vdb = lab.images()
    assert vda.startswith("libvirt/guest-vda-restored-") and vda[-15:-7].isdigit()
    assert vdb == vda.replace("guest-vda", "guest-vdb")
    # Every file of each disk, the full first, read whole from the repository.
    assert sorted(lab.imports(), key=lambda i: i[0]) == [
        [
            vda,
            f"ncbackup-{chain.name}-0",
            str((chain / "vda.full.data").stat().st_size),
        ],
        [
            vda,
            f"ncbackup-{chain.name}-1",
            str((chain / "vda.inc.ncbackup.1.data").stat().st_size),
        ],
        [
            vdb,
            f"ncbackup-{chain.name}-0",
            str((chain / "vdb.full.data").stat().st_size),
        ],
        [
            vdb,
            f"ncbackup-{chain.name}-1",
            str((chain / "vdb.inc.ncbackup.1.data").stat().st_size),
        ],
    ]
    # The new images keep no backup snapshot; the source images keep their anchor.
    anchor = [f"ncbackup-{chain.name}-1"]
    assert lab.snaps() == {
        "libvirt/guest-vda": anchor,
        "libvirt/guest-vdb": anchor,
        vda: [],
        vdb: [],
    }
    assert not any(c.startswith("rbd rm") for c in lab.calls())
    assert lab.calls().count("virsh pool-refresh") == 1  # the host's pool for them
    # Each image is built like the one backed up, not with the pool's defaults.
    built = (
        "--object-size 1048576 --image-feature layering,exclusive-lock "
        "--stripe-unit 65536 --stripe-count 4 --data-pool ec"
    )
    assert [c for c in lab.calls() if c.startswith("rbd create")] == [
        f"rbd create --size 1 {built} {image}" for image in (vda, vdb)
    ]
    # The disks import side by side: either may report last.
    assert job.progress in {
        f"Importing {dev}.inc.ncbackup.1.data: 100% complete...done."
        for dev in ("vda", "vdb")
    }
    assert job.streamed_bytes == sum(int(size) for _, _, size in lab.imports())
    assert job.summary()["engine"] == "rbd"
    # The copy, as the qcow restore defines one: own name from the configured
    # VM name, no uuid or MAC address, and only the restored disks (no vdc, no
    # cdrom), on the new images.
    domain = lab.defined()
    assert domain.findtext("name") == "web" + vda.removeprefix("libvirt/guest-vda")
    assert domain.find("uuid") is None
    assert domain.find(".//interface") is not None and domain.find(".//mac") is None
    disks = {
        d.find("target").get("dev"): d.find("source").attrib
        for d in domain.iter("disk")
    }
    assert disks == {
        "vda": {"protocol": "rbd", "name": vda},
        "vdb": {"protocol": "rbd", "name": vdb},
    }
    assert jm._active == {}


def test_restore_to_another_pool_one_disk_files_only(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    chain, job = _restore_scenario(
        jm,
        cfg,
        pool="scratchpool",
        mode="files_only",
        disks=["vdb"],
        until="ncbackup.0",
    )
    assert (job.status, job.error) == ("succeeded", None)
    (image,) = lab.images()
    assert image.startswith("scratch/guest-vdb-restored-")
    # The data pool went with the original pool; the rest of the build stays.
    (create,) = (c for c in lab.calls() if c.startswith("rbd create"))
    assert "--object-size 1048576" in create and "--data-pool" not in create
    assert [i[1] for i in lab.imports()] == [f"ncbackup-{chain.name}-0"]  # until
    assert "virsh define" not in lab.calls()
    assert any(f"restored vdb to {image}" in line for line in job.lines)
    assert "virsh pool-refresh" in lab.calls()  # libvirt lists the new volume


def test_restore_without_saved_image_parameters_says_so(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)

    saved = asyncio.run(_backup(jm, cfg)).output_dir / "vda.ncbackup.0.rbd.json"

    async def scenario():
        cluster = cfg.clusters[0]
        job = await jm.submit_restore(cluster, cluster.vms[0], mode="files_only")
        await job.done.wait()
        return job

    saved.unlink()
    job = asyncio.run(scenario())
    assert (job.status, job.error) == ("succeeded", None)
    (image,) = lab.images()
    assert f"rbd create --size 1 {image}" in lab.calls()
    assert any("no image parameters in this backup" in line for line in job.lines)
    # Parameters that are no use in a command refuse the restore.
    for bad in ("[]", '{"object_size": "4M; reboot"}', '{"data_pool": "-x"}'):
        saved.write_text(bad)
        job = asyncio.run(scenario())
        assert job.status == "failed" and "unusable image parameters" in job.error
    assert lab.images() == [image]


def test_import_progress_follows_the_shared_file_offset(tmp_path, monkeypatch):
    jm, _ = _manager(tmp_path)
    monkeypatch.setattr(jobs_rbd, "_PROGRESS_SECONDS", 0.01)
    frames = []
    monkeypatch.setattr(jm, "_publish", lambda job, kind, data: frames.append(data))
    path = tmp_path / "vda.full.data"
    path.write_bytes(b"x" * 1000)

    async def scenario():
        with path.open("rb") as data:
            task = asyncio.ensure_future(jm._rbd_import_progress(None, data, path.name))
            reader = os.dup(data.fileno())  # what the import process holds
            try:
                os.read(reader, 250)
                await asyncio.sleep(0.1)
            finally:
                os.close(reader)
                task.cancel()

    asyncio.run(scenario())
    assert set(frames) == {"Importing vda.full.data: 25% complete..."}


def test_a_new_vm_is_started_when_asked(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    _, job = _restore_scenario(jm, cfg, changes=Changes(start=True))
    assert (job.status, job.error) == ("succeeded", None)
    assert lab.calls()[-1] == "virsh start"
    name = lab.defined().findtext("name")
    assert job.commands[-1]["argv"][-2:] == ["start", name]
    assert job.lines[-1].endswith(f"started {name}")


def test_a_new_vm_that_does_not_start_stays(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    lab.fail("start")
    _, job = _restore_scenario(jm, cfg, changes=Changes(start=True))
    name = lab.defined().findtext("name")
    assert job.status == "failed"
    assert job.error == f"{name} is defined, but did not start: error: start failed"
    assert len(lab.images()) == 2  # the restored images are kept


def test_restore_redefine_keeps_the_name_only(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    _, job = _restore_scenario(jm, cfg, redefine=True)
    assert job.status == "succeeded"
    domain = lab.defined()
    # Unnamed in the config, so the uuid is the name. Without a <uuid> libvirt
    # refuses the definition while a VM of that name exists.
    assert domain.findtext("name") == UUID
    assert domain.find("uuid") is None
    assert domain.find(".//disk/source[@protocol='rbd']").get("name") in lab.images()


def test_restore_takes_a_name_a_pool_per_disk_and_nic_choices(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    changes = Changes(
        name="web-copy",
        pools={"vdb": "scratchpool"},
        nics=(NicChoice(0, network="lab", keep_mac=True),),
    )
    _, job = _restore_scenario(jm, cfg, changes=changes)
    assert (job.status, job.error) == ("succeeded", None)
    vda, vdb = lab.images()
    assert vda.startswith("libvirt/guest-vda-restored-")
    assert vdb.startswith("scratch/guest-vdb-restored-")
    domain = lab.defined()
    assert domain.findtext("name") == "web-copy"  # as given, no timestamp
    (nic,) = domain.iter("interface")
    assert nic.find("source").attrib == {"network": "lab"}
    assert nic.find("mac").get("address") == "52:54:00:00:00:01"
    cluster = cfg.clusters[0]

    def refusal(**changed) -> str:
        submit = jm.submit_restore(cluster, cluster.vms[0], changes=Changes(**changed))
        return asyncio.run(restore_refusal(submit))

    # The host has that VM now, and no such network or pool.
    assert "already has a VM named 'web-copy'" in refusal(name="web-copy")
    nowhere = (NicChoice(0, network="nowhere"),)
    assert "has no libvirt network 'nowhere'" in refusal(nics=nowhere)
    assert "has no NIC 2" in refusal(nics=(NicChoice(1),))
    assert "storage pool 'nope'" in refusal(pools={"vda": "nope"})
    assert "'vdz', which is not restored" in refusal(pools={"vdz": "vms"})
    assert len(lab.images()) == 2 and jm._active == {}


def test_a_host_without_the_vms_ceph_client_restores_as_its_pool(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path, name="web")
    chain = asyncio.run(_backup(jm, cfg)).output_dir
    secret = "5ec2e7e7-0000-4000-8000-000000000001"
    access = (
        f"<host name='mon1' port='6789'/><auth type='ceph' username='pools'>"
        f"<secret uuid='{secret}'/></auth>"
    )
    (lab.path / "pool-access").write_text(access)
    asked = []

    def pool_stats(hv, image, args, record):
        asked.append(image.auth and image.auth.user)
        known = image.auth is not None  # the VM's own client is not, here
        return subprocess.CompletedProcess(args, 0 if known else 1, "", "no secret")

    monkeypatch.setattr(jm, "_rbd", pool_stats)
    plan = jm._rbd_restore_plan(
        cfg.clusters[0].hypervisors[0],
        *(chain.parents[2], UUID, chain.parent.name, chain.name),
        pool="scratchpool",
        pools={"vms": "libvirt", "scratchpool": "scratch"},
        until=None,
        name="web",
        redefine=False,
        disks=[],
    )
    assert asked == [None, "pools"]
    ((image, _),) = plan.disks.values()
    assert image.auth == rbd.CephAuth(("mon1:6789",), "pools", secret)
    (disk,) = ET.fromstring(plan.domain_xml).iter("disk")
    assert disk.find("source/host").attrib == {"name": "mon1", "port": "6789"}
    assert disk.find("auth").get("username") == "pools"
    assert disk.find("auth/secret").attrib == {"type": "ceph", "uuid": secret}
    # A pool that does not say how it reaches Ceph leaves the refusal.
    (lab.path / "pool-access").write_text("")
    with pytest.raises(ValueError, match="Ceph pool 'scratch': rbd pool stats"):
        jm._rbd_restore_plan(
            cfg.clusters[0].hypervisors[0],
            *(chain.parents[2], UUID, chain.parent.name, chain.name),
            pool="scratchpool",
            pools={"vms": "libvirt", "scratchpool": "scratch"},
            until=None,
            name=None,
            redefine=False,
            disks=[],
        )
    (lab.path / "pool-access").write_text(access)
    # A disk left in its own pool: where the host lacks the secret its saved
    # definition names, the restore is that pool's too.
    theirs = "5ec2e7e7-0000-4000-8000-000000000002"
    config = next(chain.glob("vmconfig.*.xml"))
    auth = f"<auth username='vm'><secret type='ceph' uuid='{theirs}'/></auth>"
    config.write_text(
        config.read_text().replace("<target dev='vda'/>", f"{auth}<target dev='vda'/>")
    )
    plans = []
    for known in (theirs, ""):
        (lab.path / "secrets").write_text(known)
        plan = jm._rbd_restore_plan(
            cfg.clusters[0].hypervisors[0],
            *(chain.parents[2], UUID, chain.parent.name, chain.name),
            pool=None,
            pools={"vms": "libvirt", "scratchpool": "scratch"},
            until=None,
            name="web",
            redefine=False,
            disks=[],
        )
        ((image, _),) = plan.disks.values()
        plans.append((image.pool, image.auth.user))
    assert plans == [("libvirt", "vm"), ("libvirt", "pools")]


def test_restore_never_touches_an_existing_image(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    lab.fail("create", "libvirt/guest-vdb")  # as if that name were taken
    jm, cfg = _manager(tmp_path)
    _, job = _restore_scenario(jm, cfg)
    assert (
        job.status == "failed" and "rbd create libvirt/guest-vdb-restored" in job.error
    )
    # vda's new image was this run's, so it is removed; nothing else is.
    removed = [c.split()[-1] for c in lab.calls() if c.startswith("rbd rm")]
    assert len(removed) == 1 and removed[0].startswith("libvirt/guest-vda-restored-")
    assert lab.images() == []
    assert not any(c.startswith("rbd import-diff") for c in lab.calls())
    assert not (lab.path / "defined.xml").exists()


def test_disks_are_imported_side_by_side(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    (lab.path / "together").write_text("import-diff 2")
    _, job = _restore_scenario(jm, cfg)
    assert job.status == "succeeded", job.error
    # Each disk still gets its own files in order: the full's first.
    for image in lab.images():
        snaps = [snap for target, snap, _ in lab.imports() if target == image]
        assert [snap[-2:] for snap in snaps] == ["-0", "-1"]


def test_failed_import_removes_the_new_images(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    lab.fail("import-diff", "libvirt/guest-vdb")
    jm, cfg = _manager(tmp_path)
    _, job = _restore_scenario(jm, cfg)
    assert job.status == "failed" and "import-diff of vdb.full.data" in job.error
    assert lab.images() == []
    assert not (lab.path / "defined.xml").exists()
    assert set(lab.snaps()) >= {"libvirt/guest-vda", "libvirt/guest-vdb"}
    assert jm._active == {}


def test_cancelled_restore_removes_the_new_images(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        await _backup(jm, cfg)
        (lab.path / "hang").touch()
        job = await jm.submit_restore(cluster, cluster.vms[0])
        await _cancel_during_transfer(jm, job, lab, "rbd import-diff")
        return job

    job = asyncio.run(scenario())
    assert job.status == "cancelled"
    assert lab.images() == []
    assert not (lab.path / "defined.xml").exists()
    assert jm._active == {}


def test_restore_requests_the_chain_cannot_serve(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        await _backup(jm, cfg)
        await _backup(jm, cfg)
        for request, message in (
            ({"until": "ncbackup.7"}, "unknown restore point"),
            ({"mode": "files_only", "disks": ["vdz"]}, "disk 'vdz' is not in this"),
            # The VM's Ceph client can't use the pool's Ceph pool.
            ({"pool": "scratchpool"}, "Ceph pool 'scratch': rbd pool stats failed"),
        ):
            (lab.path / "fail").write_text("pool" if "stats" in message else "")
            refusal = await restore_refusal(
                jm.submit_restore(cluster, cluster.vms[0], **request)
            )
            assert message in refusal
        # `pool` is a libvirt rbd pool on the target, not a Ceph pool name.
        refusal = await restore_refusal(
            jm.submit_restore(cluster, cluster.vms[0], pool="scratch")
        )
        assert "Ceph RBD storage pool 'scratch'" in refusal
        # A host without a libvirt rbd pool for the images' Ceph pool is no
        # target, nor is one whose pool is not active.
        for listed in ("scratchpool", ""):
            (lab.path / "pools").write_text(listed)
            refusal = await restore_refusal(jm.submit_restore(cluster, cluster.vms[0]))
            assert "no active libvirt rbd pool for" in refusal
        # A restore that got no further left the chain as it was: the next
        # backup continues it.
        assert not jm._last_job_broken(cluster.vms[0].uuid)

    asyncio.run(scenario())
    assert lab.images() == [] and jm._active == {}


def test_rbd_remove_only_takes_restored_images():
    with pytest.raises(rbd.InvalidName, match="not a restored image"):
        rbd.remove(rbd.Image("libvirt", "guest-vda"))
    image = rbd.restore_target(
        rbd.Image("libvirt", "guest-vda", "ns"), "20260101_000000"
    )
    assert image.spec == "libvirt/ns/guest-vda-restored-20260101_000000"
    assert rbd.remove(image)[-1] == image.spec
    other = rbd.restore_target(rbd.Image("libvirt", "guest-vda", "ns"), "s", "scratch")
    assert other.spec == "scratch/guest-vda-restored-s"


# ---- what a VM needs besides its disks ----------------------------------------

NEW_UUID = "22222222-2222-2222-2222-222222222222"


def _uefi_tpm_host(tmp_path, monkeypatch, lab):
    """A host dir with the guest's firmware, NVRAM and TPM state, and the
    guest's definition naming them; the kernel it names does not exist."""
    host = tmp_path / "host"
    tpm = host / "swtpm" / UUID / "tpm2"
    tpm.mkdir(parents=True)
    (tpm / "tpm2-00.permall").write_bytes(b"tpm state")
    (tpm / ".lock").write_bytes(b"")
    (host / "OVMF_CODE.fd").write_bytes(b"firmware")
    (host / "guest_VARS.fd").write_bytes(b"nvram")
    (lab.path / "os").write_text(
        f"<loader>{host}/OVMF_CODE.fd</loader><nvram>{host}/guest_VARS.fd</nvram>"
        f"<kernel>{host}/vmlinuz</kernel>"
    )
    (lab.path / "devices").write_text(
        "<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>"
    )
    (lab.path / "autostart").touch()
    monkeypatch.setattr(vmstate, "_TPM_DIR", str(host / "swtpm"))
    monkeypatch.setattr(vmstate, "RESTORE_ROOT", f"{host}/")
    return host


def test_firmware_nvram_tpm_and_autostart_are_saved_and_restored(
    tmp_path, monkeypatch, lab
):
    host = _uefi_tpm_host(tmp_path, monkeypatch, lab)
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        full = await _backup(jm, cfg)
        chain = full.output_dir
        saved = {
            n: (chain / n).read_bytes() for n in _files(chain) if "ncbackup.0" in n
        }
        (host / "guest_VARS.fd").unlink()  # the VM is gone; its firmware is not
        restore = await jm.submit_restore(cluster, cluster.vms[0])
        await restore.done.wait()
        return full, saved, restore

    full, saved, restore = asyncio.run(scenario())
    assert (full.status, full.error) == ("succeeded", None)
    assert saved.pop("vmconfig.ncbackup.0.xml")
    for dev in ("vda", "vdb"):
        assert json.loads(saved.pop(f"{dev}.ncbackup.0.rbd.json"))["size"] == 8192
    assert saved == {
        "OVMF_CODE.fd.ncbackup.0": b"firmware",
        "guest_VARS.fd.ncbackup.0": b"nvram",
        "swtpm-tpm2-00.permall.ncbackup.0": b"tpm state",
        "autostart.ncbackup.0": b"True",
    }
    assert any(f"{host}/vmlinuz is not there" in line for line in full.lines)
    assert not any(n.endswith(".partial") for n in _files(full.output_dir))

    assert (restore.status, restore.error) == ("succeeded", None)
    assert (host / "guest_VARS.fd").read_bytes() == b"nvram"
    assert any(f"{host}/OVMF_CODE.fd exists: kept" in line for line in restore.lines)
    state = host / "swtpm" / NEW_UUID / "tpm2" / "tpm2-00.permall"  # the copy's own
    assert state.read_bytes() == b"tpm state"
    assert (state.stat().st_mode & 0o777, state.parent.stat().st_mode & 0o777) == (
        0o600,
        0o700,
    )
    assert "virsh autostart" in lab.calls()


def test_state_that_cannot_be_read_fails_the_backup(tmp_path, monkeypatch, lab):
    host = _uefi_tpm_host(tmp_path, monkeypatch, lab)
    (host / "guest_VARS.fd").chmod(0)
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    job = asyncio.run(_backup(jm, cfg))
    assert job.status == "failed" and "guest_VARS.fd failed" in job.error
    assert lab.snaps() == {"libvirt/guest-vda": []}
    assert not job.output_dir.exists()


def test_restore_writes_no_file_outside_the_state_root(tmp_path, monkeypatch, lab):
    host = _uefi_tpm_host(tmp_path, monkeypatch, lab)
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        await _backup(jm, cfg)
        (host / "guest_VARS.fd").unlink()
        monkeypatch.setattr(vmstate, "RESTORE_ROOT", "/var/lib/libvirt/")
        job = await jm.submit_restore(cluster, cluster.vms[0], mode="files_only")
        await job.done.wait()
        return job

    job = asyncio.run(scenario())
    assert job.status == "succeeded"
    assert not (host / "guest_VARS.fd").exists()
    assert any("is outside /var/lib/libvirt/: not restored" in x for x in job.lines)


def test_compressed_backup_verifies_and_restores_the_stream(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(
        tmp_path, compress=True, compress_level=5, compress_chunk_size=4194304
    )
    cluster = cfg.clusters[0]

    async def scenario():
        full = await _backup(jm, cfg)
        inc = await _backup(jm, cfg)
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        restore = await jm.submit_restore(cluster, cluster.vms[0])
        await restore.done.wait()
        return full, inc, verify, restore

    full, inc, verify, restore = asyncio.run(scenario())
    chain = full.output_dir
    assert [j.status for j in (full, inc, verify, restore)] == ["succeeded"] * 4
    assert (inc.level, inc.output_dir) == ("inc", chain)
    assert catalog.read_chain_meta(chain)["compress"] is True
    assert catalog.read_chain_meta(chain)["compress_level"] == 5
    # The chunk size is for file disks: said, and not the chain's.
    assert "compress_chunk_size" not in catalog.read_chain_meta(chain)
    assert any(
        "`compress_chunk_size` setting does not apply to Ceph RBD" in line
        for line in full.lines
    )
    streams = []
    for name in ("vda.full.data", "vda.inc.ncbackup.1.data"):
        path = chain / name
        stream = zstd.decompress(path.read_bytes())
        assert stream.startswith(rbddiff.MAGIC)
        streams.append(stream)
        # The digest is that of the stream, the index that of the file.
        recorded = (chain / f"{name}.sha256").read_text().split()
        assert recorded == [hashlib.sha256(stream).hexdigest(), name]
        diff = rbddiff.read_index(path)
        assert tuple(diff.frames) == (0,) and diff == rbddiff.read(path)
    assert any("vda.full.data:" in x and "sha256 matches" in x for x in verify.lines)
    # The import got each stream, not the file; both count as streamed.
    assert [int(size) for _, _, size in lab.imports()] == [len(s) for s in streams]
    assert full.streamed_bytes == len(streams[0])
    assert restore.streamed_bytes == sum(len(s) for s in streams)

    # A damaged file fails a verify and a restore.
    raw = bytearray((chain / "vda.full.data").read_bytes())
    raw[-6] ^= 1
    (chain / "vda.full.data").write_bytes(raw)

    async def damaged():
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        await asyncio.sleep(1.1)  # restored images are named to the second
        restore = await jm.submit_restore(cluster, cluster.vms[0])
        await restore.done.wait()
        return verify, restore

    verify, restore = asyncio.run(damaged())
    assert verify.status == "failed" and "zstd frame" in verify.error
    assert restore.status == "failed" and "zstd frame" in restore.error


def test_compression_toggle_continues_the_chain(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        full = await _backup(jm, cfg)
        cluster.vms[0].compress = True
        inc = await _backup(jm, cfg)
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        restore = await jm.submit_restore(cluster, cluster.vms[0])
        await restore.done.wait()
        return full, inc, verify, restore

    full, inc, verify, restore = asyncio.run(scenario())
    chain = full.output_dir
    assert [j.status for j in (full, inc, verify, restore)] == ["succeeded"] * 4
    assert (inc.level, inc.output_dir) == ("inc", chain)
    # A plain full and a compressed increment, verified and restored as one chain.
    plain, packed = chain / "vda.full.data", chain / "vda.inc.ncbackup.1.data"
    assert plain.read_bytes().startswith(rbddiff.MAGIC)
    stream = zstd.decompress(packed.read_bytes())
    assert stream.startswith(rbddiff.MAGIC)
    assert [int(size) for _, _, size in lab.imports()] == [
        plain.stat().st_size,
        len(stream),
    ]


def test_backup_indexes_its_files_and_verify_restores_an_index(
    tmp_path, monkeypatch, lab
):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def verify():
        job = await jm.submit_verify(cluster, cluster.vms[0])
        await job.done.wait()
        return job

    async def scenario():
        await _backup(jm, cfg)
        inc = await _backup(jm, cfg)
        chain = inc.output_dir
        for name in ("vda.full.data", "vda.inc.ncbackup.1.data"):
            assert rbddiff.read_index(chain / name) == rbddiff.read(chain / name)
        rbddiff.index_path(chain / "vda.full.data").unlink()
        first = await verify()
        again = await verify()
        return chain, first, again

    chain, first, again = asyncio.run(scenario())
    assert first.status == "succeeded"
    assert any("vda.full.data:" in x and "index written" in x for x in first.lines)
    full = chain / "vda.full.data"
    assert rbddiff.read_index(full) == rbddiff.read(full)
    assert not any("index" in x for x in again.lines)  # sound: left alone


def test_deleting_a_chain_drops_its_snapshots_only(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    chain = asyncio.run(_backup(jm, cfg)).output_dir
    anchor = f"ncbackup-{chain.name}-0"
    other = ["someones-snapshot", "ncbackup-20200101_000000-3"]
    (lab.path / "snaps.json").write_text(
        json.dumps({"libvirt/guest-vda": [*other, anchor]})
    )
    jm.drop_rbd_anchors(cfg.clusters[0], chain.with_name("20200101_000001"))  # no chain
    assert lab.snaps() == {"libvirt/guest-vda": [*other, anchor]}
    jm.drop_rbd_anchors(cfg.clusters[0], chain)
    assert lab.snaps() == {"libvirt/guest-vda": other}
    # Of several chains, an image loses the snapshots of the chains that
    # backed it up, and a disk a chain left out loses none.
    newer = chain.with_name("20991231_000000")
    shutil.copytree(chain, newer)
    config = next(newer.glob("vmconfig.*.xml"))
    config.write_text(config.read_text().replace("guest-vda", "guest-new"))
    catalog.write_chain_meta(
        newer, False, None, engine="rbd", disks={"vda": "libvirt/guest-new"}
    )
    both = [anchor, f"ncbackup-{newer.name}-0"]
    images = ("libvirt/guest-vda", "libvirt/guest-new", "libvirt/guest-vdb")
    (lab.path / "snaps.json").write_text(json.dumps(dict.fromkeys(images, both)))
    jm.drop_rbd_anchors(cfg.clusters[0], chain, newer)
    assert lab.snaps() == dict(zip(images, (both[1:], both[:1], both)))
    # An image two chains hold is asked for once, as the newer one says; one
    # that left it out has no say.
    secret = "5ec2e7e7-0000-4000-8000-000000000002"
    auth = "<auth username='{}'><secret type='ceph' uuid='{}'/></auth>"
    saved = next(chain.glob("vmconfig.*.xml")).read_text()
    assert "<target dev='vda'/>" in saved and "<target dev='vdb'/>" in saved
    for dev, user in (("vda", "new"), ("vdb", "stranger")):
        target = f"<target dev='{dev}'/>"
        saved = saved.replace(target, auth.format(user, secret) + target)
    config.write_text(saved)
    catalog.write_chain_meta(
        newer, False, None, engine="rbd", disks={"vda": "libvirt/guest-vda"}
    )
    asked = []

    def listing(hv, image, argv, record):
        asked.append((image.spec, image.auth and image.auth.user))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    with monkeypatch.context() as patched:
        patched.setattr(jm, "_rbd", listing)
        jm.drop_rbd_anchors(cfg.clusters[0], chain, newer)
    assert asked == [("libvirt/guest-vda", "new")]
    assert catalog.chain_ceph_pools(chain) == ["libvirt"]
    assert catalog.chain_ceph_pools(chain.with_name("20200101_000001")) == []
    lab.fail("snap-ls")  # the image is gone: nothing to do, nothing raised
    jm.drop_rbd_anchors(cfg.clusters[0], chain)


def test_guest_os_info_and_bitlocker_keys_are_saved(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda")
    jm, cfg = _manager(tmp_path)
    first = asyncio.run(_backup(jm, cfg))  # no guest agent: nothing, no failure
    assert first.status == "succeeded"
    assert not any(
        n.startswith(("osinfo", "bitlocker")) for n in _files(first.output_dir)
    )
    (lab.path / "guestinfo").write_text(
        "os.id               : mswindows\n"
        "hostname            : win\n"
        "fs.0.mountpoint     : C:\\\n"
        "fs.1.mountpoint     : D:\\\n"
        "fs.2.mountpoint     : System Reserved\n"
    )
    chain = asyncio.run(_backup(jm, cfg)).output_dir
    info = json.loads((chain / "osinfo.ncbackup.1").read_text())
    assert (info["os.id"], info["hostname"]) == ("mswindows", "win")
    # C: is protected, D: is not; the key text is what manage-bde printed.
    keys = {n: (chain / n).read_text() for n in _files(chain) if "bitlocker" in n}
    assert keys == {
        "bitlocker.recovery.key.C.ncbackup.1": "manage-bde -protectors -get C:"
    }


def test_restore_into_a_zone_hands_the_images_to_cloudstack(tmp_path, monkeypatch, lab):
    """In a CloudStack zone no domain is defined: each new image becomes a
    volume on the storage pool its host's libvirt pool is named after, and
    those the stopped VM's disks. A hand-over that fails keeps the images."""
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path, name="web")
    servers = [
        {"name": "lab", "url": "https://cs/api", "api_key": "k", "secret_key": "s"}
    ]
    zone = cfg.clusters[0].model_copy(
        update={"cloudstack": CloudStackZone(server="lab", zone="dc1")}
    )
    cfg = AppConfig.model_validate(
        cfg.model_dump() | {"virtual_infrastructure": servers}
    ).model_copy(update={"clusters": [zone]})
    jm = JobManager(lambda: cfg)
    vm = {"id": UUID, "name": "web", "state": "Stopped", "zonename": "dc1"}
    own = [{"id": "root", "name": "ROOT-1", "virtualmachineid": UUID, "deviceid": 0}]
    api = FakeCloudStack(vm, own, [{"id": "vms", "zonename": "dc1", "state": "Up"}])
    monkeypatch.setattr(cs_jobs, "Api", api)
    _, job = _restore_scenario(jm, cfg, mode="replace")
    assert (job.status, job.error, job.level) == ("succeeded", None, "replace")
    vda, vdb = lab.images()
    assert "virsh define" not in lab.calls()
    imports = [params for command, params in api.jobs if command == "importVolume"]
    assert [(p["storageid"], f"libvirt/{p['path']}") for p in imports] == [
        ("vms", vda),
        ("vms", vdb),
    ]
    assert [c for c, _ in api.jobs][2:] == ["detachVolume"] + ["attachVolume"] * 2
    # No description of the VM to deploy one from: refused before any image.
    refusal = asyncio.run(
        restore_refusal(jm.submit_restore(zone, zone.vms[0], mode="new_vm"))
    )
    assert "CloudStack does not describe this VM" in refusal
    api.refuse = {"importVolume"}

    async def again():
        await asyncio.sleep(1.1)  # the images are named by the second
        failed = await jm.submit_restore(zone, zone.vms[0], mode="volumes")
        await failed.done.wait()
        return failed

    failed = asyncio.run(again())
    assert (failed.status, failed.error) == (
        "failed",
        "CloudStack: importVolume: refused",
    )
    assert len(lab.images()) == 4 and not any("rbd rm" in c for c in lab.calls())


def test_publish_failure_rolls_back_all_disks(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)

    async def scenario():
        full = await _backup(jm, cfg)
        before = _files(full.output_dir)
        snapshots = lab.snaps()
        rename = type(tmp_path).rename

        def fail_second_disk(path, target):
            if path.name == "vdb.inc.ncbackup.1.data.partial":
                raise OSError("publish failed")
            return rename(path, target)

        monkeypatch.setattr(type(tmp_path), "rename", fail_second_disk)
        inc = await _backup(jm, cfg)
        assert inc.status == "failed" and inc.chain_intact
        assert _files(full.output_dir) == before
        assert lab.snaps() == snapshots

    asyncio.run(scenario())


def test_incomplete_increment_is_never_offered_or_verified(tmp_path, monkeypatch, lab):
    _disks(monkeypatch, "vda", "vdb")
    jm, cfg = _manager(tmp_path)
    cluster = cfg.clusters[0]

    async def scenario():
        await _backup(jm, cfg)
        inc = await _backup(jm, cfg)
        (inc.output_dir / "vdb.inc.ncbackup.1.data").unlink()
        chain = catalog.list_chains(tmp_path / "b", UUID)[0]
        assert chain["points"] == 1 and chain["restore_points"] == ["ncbackup.0"]
        assert set(chain["restore_point_times"]) == {"ncbackup.0"}
        refusal = await restore_refusal(jm.submit_restore(cluster, cluster.vms[0]))
        assert (
            "incomplete backup — choose an earlier restore point such as 'ncbackup.0'"
            in refusal
        )
        restore = await jm.submit_restore(cluster, cluster.vms[0], until="ncbackup.0")
        await restore.done.wait()
        assert restore.status == "succeeded", restore.error
        verify = await jm.submit_verify(cluster, cluster.vms[0])
        await verify.done.wait()
        assert verify.status == "failed"
        assert "incomplete" in verify.error

    asyncio.run(scenario())


def test_verify_keeps_the_index_of_a_file_with_1_mib_frames(tmp_path, monkeypatch):
    stream = (
        rbddiff.MAGIC
        + b"s"
        + (8 << 20).to_bytes(8, "little")
        + b"w"
        + (0).to_bytes(8, "little")
        + (3 << 20).to_bytes(8, "little")
        + os.urandom(3 << 20)
        + b"e"
    )
    path = tmp_path / "vda.full.data"
    monkeypatch.setattr(rbddiff, "FRAME", 1 << 20)  # as files written before
    with path.open("wb") as out:
        packer = rbddiff.Compressor(out, 1)
        packer.write(stream)
        packer.finish()
    monkeypatch.undo()
    walked = rbddiff.read(path)
    assert walked.frame == 1 << 20 and len(walked.frames) == 4
    digest, diff = jobs_rbd._scan(path, lambda: False, lambda _: None)
    assert digest == hashlib.sha256(stream).hexdigest() and diff == walked


def _feed(stream: bytes) -> tuple[int, threading.Thread, list[BaseException]]:
    """A pipe's read end, and the thread writing `stream` into it."""
    read_end, write_end = os.pipe()
    errors: list[BaseException] = []

    def write():
        try:
            with open(write_end, "wb") as sink:
                sink.write(stream)
        except BrokenPipeError as exc:
            errors.append(exc)

    writer = threading.Thread(target=write)
    writer.start()
    return read_end, writer, errors


@pytest.mark.parametrize("level", [None, 1])
def test_tee_copies_a_stream_longer_than_its_buffers(tmp_path, level):
    data = os.urandom(1 << 20) * 12  # past the eight 1 MiB buffers
    stream = (
        rbddiff.MAGIC
        + b"s"
        + struct.pack("<Q", 16 << 20)
        + b"w"
        + struct.pack("<QQ", 0, len(data))
        + data
        + b"e"
    )
    read_end, writer, _ = _feed(stream)
    path = tmp_path / "vda.full.data"
    with path.open("wb") as out:
        digest, diff, size = jobs_rbd._tee(read_end, out, level)
    writer.join()
    stored = path.read_bytes()
    assert (stored if level is None else zstd.decompress(stored)) == stream
    assert (digest, size) == (hashlib.sha256(stream).hexdigest(), len(stream))
    assert diff == rbddiff.read(path)


def test_tee_raises_a_write_error_and_closes_the_pipe(tmp_path):
    class Full(io.BytesIO):
        def write(self, chunk):
            if self.tell() > 3 << 20:
                raise OSError(28, "No space left on device")
            return super().write(chunk)

    read_end, writer, errors = _feed(os.urandom(1 << 20) * 64)
    with pytest.raises(OSError, match="No space"):
        jobs_rbd._tee(read_end, Full(), None)
    writer.join(timeout=10)
    assert not writer.is_alive() and errors  # the writer saw the pipe close
