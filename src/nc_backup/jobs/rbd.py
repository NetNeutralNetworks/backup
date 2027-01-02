"""The Ceph RBD backup engine for `JobManager`, as a mixin.

A VM whose disks are all RBD images is backed up with image snapshots and
`rbd export-diff`: the commands run on the hypervisor (see `ceph/rbd.py`) and each
diff streams back into the chain folder. `JobManager` mixes this in, so `self`
is the same object.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, BinaryIO, TextIO

from ..ceph import rbd, rbddiff
from ..config import Cluster, Hypervisor, Vm, qemu_ssh_dir, qemu_tls_dir, state_dir
from ..hypervisor import discovery, hostkeys, remote, vmstate
from ..hypervisor import nics as host_nics
from ..repository import catalog
from .engine import DEFAULT_COMPRESS_LEVEL, chain_dir_name
from .errors import JobError

if TYPE_CHECKING:
    from .job import Job

logger = logging.getLogger(__name__)

# One file per guest that is frozen or suspended for its snapshots, so a run
# that dies in between is undone at the next start (see release_frozen_guests).
_MARKER_DIR = "rbd-frozen"
# A guest release, or the removal of a half-restored image, that fails is retried.
_RETRY_ATTEMPTS = 3
_RETRY_SECONDS = 2.0
_TIMED_OUT = 124
_SSH_FAILED = 255
_HASH_CHUNK = 1 << 20
_TEE_BUFFERS = 8  # chunks between _tee's reading and writing thread
# An export's pipe: while _tee compresses, the default 64 KiB fills at once and
# stalls ssh. 1 MiB is the most an unprivileged process may set by default.
_PIPE_SIZE = 1 << 20
_PROGRESS_SECONDS = 1.0  # between two progress frames of an import or verify
# A VM's disks exported or imported at once, each over its own hypervisor
# session (below sshd's default MaxStartups of 10).
_PARALLEL_DISKS = 4

Record = Callable[[list[str]], None]


class _Cancelled(Exception):
    """The job was cancelled between two steps."""


@dataclass
class RbdRun:
    """What one RBD backup works on. Set at submit, in memory only."""

    hv: Hypervisor
    disks: dict[str, rbd.Image]  # target dev → image
    # Restore point this run writes (0 = the chain's full); for a differential
    # the point it adds to.
    point: int
    threshold: int | None = None  # skip an incremental below these changed bytes
    # The chain can be continued: the run completed, or was undone cleanly.
    intact: bool = False
    notes: tuple[str, ...] = ()  # said at the start of the run
    diff: int | None = None  # a differential: when it was taken (epoch seconds)

    @property
    def ident(self) -> int | str:
        """What this run's snapshot and files are named after."""
        return self.point if self.diff is None else f"{self.point}-{self.diff}"

    def snapshots(self, chain: str) -> tuple[str, str | None]:
        """This run's snapshot and the one its export starts from (None: a full)."""
        parent = self.point if self.diff is not None else self.point - 1
        return (
            rbd.snap_name(chain, self.ident),
            rbd.snap_name(chain, parent) if parent >= 0 else None,
        )


@dataclass
class RbdRestore:
    """What one restore of an RBD chain does. Set at submit, in memory only."""

    hv: Hypervisor
    # target dev → the new image and the chain files it is built from, full first
    disks: dict[str, tuple[rbd.Image, list[pathlib.Path]]]
    saved_xml: str  # the definition saved with the restore point
    chain: pathlib.Path
    point: int | str  # restore point, or the ident of the differential on top
    name: str | None = None  # define the VM under this name; None = images only
    libvirt_pools: tuple[str, ...] = ()  # the pools that take the images
    domain_xml: str | None = None  # ... from this definition
    # target dev → `rbd create` options that build its image like the one
    # backed up; a disk without saved image parameters is not in here
    options: dict[str, list[str]] = field(default_factory=dict)


def restored_domain_xml(
    xml: str,
    images: dict[str, rbd.Image],
    name: str,
    pools: dict[str, ET.Element] | None = None,
) -> str:
    """A saved domain XML as `virtnbdrestore -c -N <name>` leaves one: named
    `name`, without uuid and MAC addresses (libvirt assigns new ones), and with
    only the restored disks, pointed at their new images. So the definition
    never shares an image with the original VM, and can't replace a VM that
    still exists. A disk in a Ceph pool of `pools` reaches Ceph as that
    libvirt pool's `<source>` does: by its monitors, cephx user and secret."""
    root = ET.fromstring(xml)
    for uuid in root.findall("uuid"):
        root.remove(uuid)
    name_el = root.find("name")
    if name_el is None:
        raise ValueError("the saved VM definition has no name")
    name_el.text = name
    for devices in root.findall("devices"):
        for interface in devices.findall("interface"):
            for mac in interface.findall("mac"):
                interface.remove(mac)
        for disk in devices.findall("disk"):
            target, source = disk.find("target"), disk.find("source")
            image = images.get(target.get("dev") or "") if target is not None else None
            if disk.get("device") != "disk" or image is None or source is None:
                devices.remove(disk)
                continue
            source.set("name", image.spec)
            pool = (pools or {}).get(image.pool)
            if pool is None:
                continue
            for parent in (disk, source):
                for old in parent.findall("auth") + parent.findall("host"):
                    parent.remove(old)
            for host in pool.findall("host"):
                ET.SubElement(source, "host", host.attrib)
            auth, secret = pool.find("auth"), pool.find("auth/secret")
            made = ET.SubElement(disk, "auth", username=auth.get("username") or "")
            ET.SubElement(made, "secret", type="ceph", uuid=secret.get("uuid") or "")
    return ET.tostring(root, encoding="unicode")


def rbd_disks(disks: list[discovery.Disk]) -> dict[str, rbd.Image]:
    """dev → image when every disk is a Ceph RBD image, {} when none is. A mix,
    or an RBD disk that can't be used, is refused."""
    ceph = [d for d in disks if d.rbd is not None or d.problem]
    if not ceph:
        return {}
    for disk in ceph:
        if disk.rbd is None:
            raise ValueError(f"disk {disk.dev}: {disk.problem}")
    if len(ceph) != len(disks):
        raise ValueError(
            "the VM has Ceph RBD disks "
            f"({', '.join(d.dev for d in ceph)}) and other disks "
            f"({', '.join(d.dev for d in disks if d not in ceph)}); "
            "a VM with both kinds is not backed up"
        )
    return {disk.dev: disk.rbd for disk in ceph if disk.rbd is not None}


def _marker(uuid: str) -> pathlib.Path:
    return state_dir() / _MARKER_DIR / f"{uuid}.json"


def _mark(job: Job, hv: Hypervisor, release: str) -> None:
    """Note, before quiescing a guest, the virsh subcommand that releases it."""
    marker = _marker(job.uuid)
    payload = {"cluster": job.cluster, "hypervisor": hv.name, "release": release}
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, marker)
    except OSError as exc:
        raise JobError(
            f"cannot record the guest freeze under {marker.parent}: {exc}"
        ) from exc


def _failed(what: str, result: subprocess.CompletedProcess[str]) -> JobError:
    detail = (result.stderr or result.stdout).strip().splitlines()
    reason = f": {detail[-1]}" if detail else ""
    return JobError(f"{what} failed (exit code {result.returncode}){reason}")


def _scan(
    path: pathlib.Path, stop: Callable[[], bool], progress: Callable[[int], None]
) -> tuple[str, rbddiff.Diff] | None:
    """One pass over a diff file: the SHA-256 of its stream and its parsed
    Diff, structure checked. Reports the bytes of the file read so far to
    `progress`; None when `stop` turns true on the way."""
    digest = hashlib.sha256()
    indexer = rbddiff.Indexer()
    frames: list[int] = []
    frame = 0  # a compressed file's first piece is a whole frame
    with path.open("rb") as f:
        for chunk in rbddiff.stream(f, frames):
            if stop():
                return None
            frame = frame or len(chunk)
            digest.update(chunk)
            indexer.feed(chunk)
            progress(f.tell())
    return digest.hexdigest(), indexer.finish(frames, frame)


def _tee(
    pipe: int, out: BinaryIO, level: int | None
) -> tuple[str, rbddiff.Diff | None, int]:
    """Copy a pipe into a file, compressed at zstd `level` unless that is None;
    returns the SHA-256 of what came through, its parsed Diff (None when it
    does not parse: the verify reports that) and its length. This thread reads,
    hashes and parses; a second one compresses and writes, so the two overlap.
    They pass a fixed set of buffers: nothing is allocated per read. The pipe
    is closed on the way out, so its writer never blocks on a dead reader."""
    digest = hashlib.sha256()
    indexer: rbddiff.Indexer | None = rbddiff.Indexer()
    packer = None if level is None else rbddiff.Compressor(out, level)
    write = out.write if packer is None else packer.write
    free: queue.SimpleQueue[memoryview] = queue.SimpleQueue()
    for _ in range(_TEE_BUFFERS):
        free.put(memoryview(bytearray(_HASH_CHUNK)))
    filled: queue.SimpleQueue[tuple[memoryview, int] | None] = queue.SimpleQueue()
    failed: list[BaseException] = []

    def store() -> None:
        while (item := filled.get()) is not None:
            buffer, n = item
            if not failed:
                try:
                    write(buffer[:n])
                except BaseException as exc:  # raised in the reading thread
                    failed.append(exc)
            free.put(buffer)

    writer = threading.Thread(target=store, name="rbd-tee-write")
    writer.start()
    size = 0
    try:
        with open(pipe, "rb", buffering=0) as source:
            while not failed:
                buffer = free.get()
                n = source.readinto(buffer)
                if not n:
                    break
                filled.put((buffer, n))
                chunk = buffer[:n]  # read here while the writer reads it too
                digest.update(chunk)
                size += n
                if indexer is not None:
                    try:
                        indexer.feed(chunk)
                    except rbddiff.DiffError:
                        indexer = None
    finally:
        filled.put(None)
        writer.join()
    if failed:
        raise failed[0]
    frames = () if packer is None else packer.finish()
    out.flush()
    try:
        diff = indexer.finish(frames, rbddiff.FRAME) if indexer else None
    except rbddiff.DiffError:
        diff = None
    return digest.hexdigest(), diff, size


def _unpack_into(data: BinaryIO, pipe: int) -> int:
    """Write the stream of a compressed diff file to a pipe, closed on the way
    out so its reader sees the end; returns the stream's length."""
    size = 0
    with open(pipe, "wb") as sink:  # buffered: a write is never partial
        for chunk in rbddiff.stream(data):
            sink.write(chunk)
            size += len(chunk)
    return size


def _keep_index(path: pathlib.Path, diff: rbddiff.Diff, size: int) -> str:
    """Give a verified diff file an index matching `diff`, unless it has one.
    Returns a note for the log."""
    try:
        if rbddiff.read_index(path) == diff:
            return ""
    except Exception:  # missing or damaged: replaced below
        pass
    target = rbddiff.index_path(path)
    partial = target.with_name(target.name + ".partial")
    try:
        rbddiff.write_index(partial, diff, size)
        partial.replace(target)
    except OSError as exc:
        return f", index not written: {exc}"
    return ", index written"


def _partial(
    final: pathlib.Path, partials: dict[pathlib.Path, pathlib.Path]
) -> pathlib.Path:
    """The name `final` is written under until the run completes."""
    partial = final.with_name(final.name + ".partial")
    partials[partial] = final
    return partial


def verify_files(
    files: list[pathlib.Path],
    after: str | None,
    stop: Callable[[], bool],
    say: Callable[[str], None],
    progress: Callable[[str, int, int], None],
) -> str | None:
    """Check one disk's files in chain order. Each must be a complete rbd diff
    that starts at the snapshot the previous one ends at (`after` for the
    first) and hash to its `.sha256` sidecar — the digest of the stream as the
    backup received it, before any compression. `progress` gets (file name,
    bytes read, file size). A
    file found sound gets an index (see `rbddiff.load`) if it lacks a matching
    one. Returns the first problem, None when all is well."""
    for path in files:
        try:
            size = path.stat().st_size
            scanned = _scan(path, stop, lambda done: progress(path.name, done, size))
            if scanned is None:
                return "cancelled"
            digest, diff = scanned
            if diff.from_snap != after:
                return (
                    f"{path.name}: starts at snapshot {diff.from_snap}, "
                    f"expected {after}"
                )
            after = diff.to_snap
            sidecar = path.with_name(path.name + ".sha256")
            if sidecar.exists():
                if sidecar.read_text(encoding="utf-8").split()[:1] != [digest]:
                    return f"{path.name}: sha256 differs from {sidecar.name}"
                note = "sha256 matches"
            else:
                note = "no sha256 recorded"
            note += _keep_index(path, diff, size)
        except (OSError, rbddiff.DiffError) as exc:
            return f"{path.name}: {exc}"
        say(
            f"[nc-backup] {path.name}: {diff.data_bytes} bytes of data in "
            f"{len(diff.extents)} extents, {note}"
        )
    return None


class RbdJobsMixin:
    """`JobManager`'s Ceph RBD backups. Not usable on its own."""

    # ---- short commands on the hypervisor (sync; run off the loop) ----------

    def _rbd_exec(
        self,
        argv: list[str],
        record: Record,
        stdin: str | BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one short command, bounded by `discovery_timeout`; `stdin` is
        text to feed it or a file it reads, `stdout` a file it writes. Never
        raises."""
        record(argv)
        timeout = self._config().config.runner.discovery_timeout
        feed: dict[str, Any] = (
            {"input": stdin}
            if isinstance(stdin, str)
            else {"stdin": stdin or subprocess.DEVNULL}
        )
        try:
            return subprocess.run(
                argv,
                stdout=stdout or subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
                **feed,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                argv, _TIMED_OUT, "", f"timed out after {timeout:g}s"
            )
        except OSError as exc:
            return subprocess.CompletedProcess(argv, 127, "", str(exc))

    @staticmethod
    def _require_host_key(hv: Hypervisor) -> None:
        """Refuse before the first command when ssh would reject the host."""
        host = hostkeys.untrusted_login(hv, qemu_ssh_dir())
        if host is not None:
            raise ValueError(
                f"the SSH host key of hypervisor '{hv.name}' ({host}) is not "
                "confirmed: scan and confirm it (Clusters › Scan host keys, or "
                "nbctl hostkeys scan)"
            )

    def _on_host(
        self, hv: Hypervisor, argv: list[str], *, shared: bool = True
    ) -> list[str]:
        prefix = remote.ssh_prefix(hv, qemu_ssh_dir(), shared=shared)
        if prefix is None:
            raise JobError(f"no ssh key to run commands on hypervisor '{hv.name}'")
        return remote.command(prefix, argv)

    def _rbd_argv(
        self, hv: Hypervisor, image: rbd.Image, args: list[str], *, stream: bool = False
    ) -> list[str]:
        """`rbd <args>` on the hypervisor; a `stream` of image data gets an
        ssh connection of its own."""
        return self._on_host(hv, rbd.host_argv(image, args), shared=not stream)

    def _host_file(
        self, hv: Hypervisor, op: str, path: str, record: Record, **io: Any
    ) -> subprocess.CompletedProcess[str]:
        return self._rbd_exec(
            self._on_host(hv, vmstate.host_argv(op, path)), record, **io
        )

    def _rbd(
        self, hv: Hypervisor, image: rbd.Image, args: list[str], record: Record
    ) -> subprocess.CompletedProcess[str]:
        return self._rbd_exec(self._rbd_argv(hv, image, args), record)

    def _rbd_virsh(
        self, hv: Hypervisor, record: Record, *args: str
    ) -> subprocess.CompletedProcess[str]:
        uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
        virsh = shlex.split(self._config().config.runner.virsh_command)
        return self._rbd_exec([*virsh, "-c", uri, *args], record)

    def _rbd_pool_access(
        self, hv: Hypervisor, pool: str
    ) -> tuple[ET.Element, rbd.CephAuth] | None:
        """How libvirt rbd pool `pool` of `hv` reaches Ceph: its `<source>` and
        the client that names. None unless it names a secret by its uuid."""
        dumped = self._rbd_virsh(hv, lambda argv: None, "pool-dumpxml", pool)
        try:
            source = ET.fromstring(dumped.stdout).find("source")
            auth = source.find("auth") if source is not None else None
            if source is None or auth is None:
                return None
            return source, discovery.ceph_auth(source, auth)
        except ET.ParseError, rbd.InvalidName:
            return None

    def _rbd_snap_names(
        self, hv: Hypervisor, image: rbd.Image, record: Record
    ) -> list[str]:
        result = self._rbd(hv, image, rbd.snap_ls(image), record)
        if result.returncode != 0:
            raise _failed(f"rbd snap ls {image.spec}", result)
        try:
            return rbd.parse_snap_names(result.stdout)
        except ValueError as exc:
            raise JobError(f"rbd snap ls {image.spec}: {exc}") from exc

    def _rbd_size(
        self,
        hv: Hypervisor,
        disks: dict[str, rbd.Image],
        parent: str | None,
        record: Record,
    ) -> int:
        """Bytes a run will write: changed since snapshot `parent`, else (a
        full) what the images hold."""
        total = 0
        for image in disks.values():
            args = rbd.diff(image, parent) if parent else rbd.du(image)
            result = self._rbd(hv, image, args, record)
            if result.returncode != 0:
                raise _failed(f"rbd {args[0]} {image.spec}", result)
            parse = rbd.parse_diff_bytes if parent else rbd.parse_du_bytes
            try:
                total += parse(result.stdout)
            except (ValueError, KeyError, TypeError) as exc:
                raise JobError(f"rbd {args[0]} {image.spec}: {exc}") from exc
        return total

    def _rbd_remove_snapshots(
        self, hv: Hypervisor, images: list[rbd.Image], snap: str, record: Record
    ) -> list[str]:
        """Remove snapshot `snap` from each image; returns what could not be."""
        failures = []
        for image in images:
            result = self._rbd(hv, image, rbd.snap_rm(image, snap), record)
            if result.returncode != 0:
                what = f"rbd snap rm {image.spec}@{snap}"
                failures.append(str(_failed(what, result)))
        return failures

    def _rbd_clear_snapshots(
        self,
        hv: Hypervisor,
        disks: dict[str, rbd.Image],
        keep: str | None,
        record: Record,
    ) -> None:
        """Remove this service's leftover snapshots from every image, except
        the incremental's parent `keep` — which has to be there."""
        for image in disks.values():
            names = self._rbd_snap_names(hv, image, record)
            if keep is not None and keep not in names:
                raise JobError(
                    f"snapshot {keep} is gone from {image.spec}; the next "
                    "backup starts a new chain"
                )
            for name in names:
                if name.startswith(rbd.SNAP_PREFIX) and name != keep:
                    result = self._rbd(hv, image, rbd.snap_rm(image, name), record)
                    if result.returncode != 0:
                        raise _failed(f"rbd snap rm {image.spec}@{name}", result)

    def _rbd_domain_xml(self, hv: Hypervisor, uuid: str, record: Record) -> str:
        # The persistent definition: what a restore defines the VM from.
        result = self._rbd_virsh(hv, record, "dumpxml", "--inactive", uuid)
        if result.returncode != 0:
            raise _failed("virsh dumpxml", result)
        return result.stdout

    def _rbd_save_state(
        self,
        hv: Hypervisor,
        uuid: str,
        xml: str,
        chain: pathlib.Path,
        point: int,
        partials: dict[pathlib.Path, pathlib.Path],
        record: Record,
    ) -> list[str]:
        """Save what the VM needs besides its disks (see `vmstate`) into the
        chain, as partial files. A file the definition names but the host
        lacks is noted; one that can't be read fails the run. Returns notes."""
        notes: list[str] = []
        try:
            wanted = vmstate.boot_files(xml)
            device = vmstate.tpm(xml, uuid)
        except (vmstate.InvalidPath, ET.ParseError) as exc:
            raise JobError(str(exc)) from exc
        if device is not None:
            listing = ""
            if not device.is_file:
                result = self._host_file(hv, "list", device.path, record)
                if result.returncode not in (0, 3):
                    raise _failed(f"listing TPM state {device.path}", result)
                listing = result.stdout
            state = vmstate.tpm_files(device, listing)
            if not state:
                notes.append(f"[nc-backup] no TPM state in {device.path}")
            if device.secret:
                notes.append(
                    "[nc-backup] the TPM state is encrypted with libvirt secret "
                    f"{device.secret}: a restore elsewhere needs that secret"
                )
            wanted.update(state)
        for name, path in wanted.items():
            final = chain / vmstate.saved_name(name, point)
            partial = _partial(final, partials)
            with partial.open("wb") as out:
                result = self._host_file(hv, "read", path, record, stdout=out)
            if result.returncode == 3:
                del partials[partial]
                partial.unlink()
                notes.append(f"[nc-backup] {path} is not there: not saved")
            elif result.returncode != 0:
                raise _failed(f"reading {path}", result)
            else:
                notes.append(f"[nc-backup] saved {path} as {final.name}")
        result = self._rbd_virsh(hv, record, "dominfo", uuid)
        if result.returncode != 0:
            raise _failed("virsh dominfo", result)
        if re.search(r"^Autostart:\s+enable", result.stdout, re.MULTILINE):
            final = chain / vmstate.saved_name(vmstate.AUTOSTART, point)
            _partial(final, partials).write_bytes(b"True")
        return notes

    def _rbd_save_guest_info(
        self,
        hv: Hypervisor,
        uuid: str,
        chain: pathlib.Path,
        point: int,
        partials: dict[pathlib.Path, pathlib.Path],
        record: Record,
    ) -> list[str]:
        """Best-effort, as virtnbdbackup: what the guest agent reports about
        the OS and, for Windows, each volume's BitLocker recovery key. Nothing
        is saved without an agent. Returns notes."""
        result = self._rbd_virsh(hv, record, "guestinfo", uuid)
        if result.returncode != 0:
            return []
        info = vmstate.guest_info(result.stdout)
        final = chain / vmstate.saved_name(vmstate.OSINFO, point)
        _partial(final, partials).write_text(json.dumps(info, indent=4), "utf-8")
        notes = [f"[nc-backup] saved the guest's OS info as {final.name}"]
        volumes = vmstate.windows_volumes(info)
        if not volumes or self._guest_bde(hv, uuid, ["-status"], record) is None:
            return notes
        for volume in volumes:
            protected = ["-status", "-ProtectionAsErrorLevel", volume]
            if self._guest_bde(hv, uuid, protected, record) is None:
                continue  # BitLocker is off for this volume
            keys = self._guest_bde(hv, uuid, ["-protectors", "-get", volume], record)
            if keys is None:
                notes.append(f"[nc-backup] no BitLocker recovery key read for {volume}")
                continue
            name = f"{vmstate.BITLOCKER}.{volume[0]}"
            final = chain / vmstate.saved_name(name, point)
            _partial(final, partials).write_text(keys, "utf-8")
            notes.append(f"[nc-backup] saved the BitLocker recovery key of {volume}")
        return notes

    def _guest_bde(
        self, hv: Hypervisor, uuid: str, args: list[str], record: Record
    ) -> str | None:
        """Output of `manage-bde.exe <args>` run in the guest through its
        agent; None when it can't be run or exits non-zero."""

        def agent(execute: str, **arguments: Any) -> Any:
            command = json.dumps({"execute": execute, "arguments": arguments})
            result = self._rbd_virsh(hv, record, "qemu-agent-command", uuid, command)
            return json.loads(result.stdout)["return"]

        try:
            run = agent(
                "guest-exec",
                path="manage-bde.exe",
                arg=args,
                **{"capture-output": True},
            )
            for _ in range(60):
                status = agent("guest-exec-status", pid=run["pid"])
                if status.get("exited"):
                    if status.get("exitcode", 1) != 0:
                        return None
                    out = base64.b64decode(status.get("out-data", ""))
                    return out.decode(errors="replace")
                time.sleep(0.5)
        except ValueError, KeyError, TypeError:
            pass
        return None

    # ---- planning (at submit) ----------------------------------------------

    def _rbd_plan(
        self,
        vm: Vm,
        level: str | None,
        hv: Hypervisor,
        disks: dict[str, rbd.Image],
        now: datetime.datetime,
        last_broken: bool,
        backup_dir: pathlib.Path,
        record: Record,
    ) -> tuple[pathlib.Path, str, RbdRun, int]:
        """Chain folder, level, run state and size estimate for an RBD backup."""
        self._require_host_key(hv)
        chain, eff_level = self._resolve_chain(
            vm, level, now, last_broken, backup_dir, "rbd"
        )
        run = RbdRun(hv, disks, 0, vm.threshold)
        if eff_level in ("inc", "diff"):
            last = self._rbd_last_point(hv, chain, disks, record)
            if last is None:
                chain, eff_level = chain.parent / chain_dir_name(now), "full"
            elif eff_level == "diff":
                run.point, run.diff = last, int(now.timestamp())
            else:
                run.point = last + 1
        # Chain folders and differentials are named to the second; never write
        # into another's.
        if eff_level in ("full", "copy") and chain.is_dir() and any(chain.iterdir()):
            raise ValueError(f"chain folder {chain.name} is taken; try again")
        if any(
            (chain / rbd.data_file(d, eff_level, run.ident)).exists() for d in disks
        ):
            raise ValueError(f"backup {run.ident} of {chain.name} exists; try again")
        reserved = 0
        if self._config().config.backup.min_free_percent > 0:
            parent = run.snapshots(chain.name)[1]
            try:
                reserved = self._rbd_size(hv, disks, parent, record)
            except JobError as exc:  # best-effort, like the virtnbd estimate
                logger.warning("size estimate for %s failed: %s", vm.uuid, exc)
                reserved = self._rbd_provisioned(hv, disks, record)
        run.notes = tuple(
            f"[nc-backup] the VM's `{name}` setting does not apply to Ceph RBD disks"
            for name in ("raw", "compress_chunk_size")
            if getattr(vm, name)
        )
        return chain, eff_level, run, reserved

    def _rbd_provisioned(
        self, hv: Hypervisor, disks: dict[str, rbd.Image], record: Record
    ) -> int:
        """The images' provisioned bytes: the estimate when usage can't be had.
        0 when that fails too."""
        total = 0
        for image in disks.values():
            result = self._rbd(hv, image, rbd.info(image), record)
            try:
                total += int(json.loads(result.stdout)["size"])
            except ValueError, KeyError, TypeError:
                return 0
        return total

    def _rbd_last_point(
        self,
        hv: Hypervisor,
        chain: pathlib.Path,
        disks: dict[str, rbd.Image],
        record: Record,
    ) -> int | None:
        """The newest restore point of `chain`, or None when the chain can't be
        continued: its disks changed, or an image lost that point's snapshot."""
        meta = catalog.read_chain_meta(chain) or {}
        if not catalog.rbd_complete(chain):
            return None
        last = catalog.last_point(chain)
        if last is None or meta.get("disks") != {
            dev: image.spec for dev, image in disks.items()
        }:
            return None
        try:
            anchor = rbd.snap_name(chain.name, last)
            for image in disks.values():
                if anchor not in self._rbd_snap_names(hv, image, record):
                    return None
        except JobError, rbd.InvalidName:
            return None
        return last

    # ---- the backup phase ---------------------------------------------------

    async def _rbd_thread(
        self,
        job: Job,
        fn: Callable[..., Any],
        *args: Any,
        phase: str = "backup",
        always: bool = False,
    ) -> Any:
        """Run sync step `fn(*args, record)` off the loop and note its commands
        on the job. A cancelled job starts no further step, unless `always`."""
        if job.status == "cancelling" and not always:
            raise _Cancelled
        commands: list[list[str]] = []
        try:
            return await asyncio.to_thread(fn, *args, commands.append)
        finally:
            for argv in commands:
                self._add_command(job, phase, argv)

    async def _rbd_backup(self, job: Job, log_file: TextIO | None) -> tuple[int, bool]:
        """The backup phase of an RBD job: snapshot every disk under one freeze,
        export the diffs into the chain side by side, then move the anchor
        snapshot (a differential leaves it where it is). Returns (rc, timed_out) like
        `_exec_phase`; a run that does not complete takes its snapshots and
        partial files back."""
        run, chain = job.rbd, job.output_dir
        assert run is not None and chain is not None
        hv, disks = run.hv, run.disks
        snap, parent = run.snapshots(chain.name)
        created: list[rbd.Image] = []
        partials: dict[pathlib.Path, pathlib.Path] = {}  # partial → final name
        published: list[pathlib.Path] = []
        try:
            for note in run.notes:
                self._say(job, log_file, note)
            await self._rbd_thread(job, self.release_frozen_guests, job.uuid)
            if parent and await self._rbd_below_threshold(job, parent, log_file):
                job.threshold_skipped = run.intact = True
                return 0, False
            # A copy stands alone: it leaves the anchor of the VM's chain be.
            if job.level != "copy":
                await self._rbd_thread(
                    job, self._rbd_clear_snapshots, hv, disks, parent
                )
            if parent is None:
                await asyncio.to_thread(
                    catalog.write_chain_meta,
                    chain,
                    job.compress,
                    job.compress_level,
                    engine="rbd",
                    disks={dev: image.spec for dev, image in disks.items()},
                )
                # Without the marker the chain would be read as virtnbd's.
                if catalog.chain_engine(chain) != "rbd":
                    raise JobError(f"could not write the chain marker in {chain}")
            xml = await self._rbd_thread(job, self._rbd_domain_xml, hv, job.uuid)
            notes: list[str] = []
            try:
                await self._rbd_thread(
                    job, self._rbd_freeze_and_snapshot, job, snap, created, notes
                )
            finally:
                for note in notes:
                    self._say(job, log_file, note)
            # NVRAM and TPM state as they are right after the snapshot.
            for note in await self._rbd_thread(
                job,
                self._rbd_save_state,
                hv,
                job.uuid,
                xml,
                chain,
                run.ident,
                partials,
            ):
                self._say(job, log_file, note)
            for note in await self._rbd_thread(
                job,
                self._rbd_save_guest_info,
                hv,
                job.uuid,
                chain,
                run.ident,
                partials,
            ):
                self._say(job, log_file, note)
            for dev, image in disks.items():
                # How the image is built (size, features, object size, data pool).
                info = await self._rbd_thread(
                    job, self._rbd, hv, image, rbd.info(image)
                )
                if info.returncode == 0:
                    name = rbd.info_file(dev, run.ident)
                    _partial(chain / name, partials).write_text(info.stdout, "utf-8")
            rc, timed_out = await self._rbd_export_all(
                job, snap, parent, partials, log_file
            )
            if timed_out or job.status == "cancelling":
                return rc, timed_out
            config = chain / rbd.config_file(run.ident)
            _partial(config, partials).write_text(xml, encoding="utf-8")
            # Publish the data last, once its metadata and checksums are in place.
            for partial, final in sorted(
                partials.items(), key=lambda pair: pair[1].suffix == ".data"
            ):
                partial.rename(final)
                published.append(final)
            run.intact = True
        except _Cancelled:
            return -1, False
        finally:
            if not run.intact and not job.stuck:
                run.intact = await self._rbd_undo(
                    job, snap, created, [*published, *partials]
                )
        # The new snapshot is the anchor of the next incremental. A copy keeps
        # none; a differential keeps the one it started from.
        stale = snap if job.level in ("copy", "diff") else parent
        if stale is not None:
            for failure in await self._rbd_thread(
                job, self._rbd_remove_snapshots, hv, created, stale, always=True
            ):
                self._say(job, log_file, f"[nc-backup] {failure}")
        return 0, False

    async def _rbd_export_all(
        self,
        job: Job,
        snap: str,
        parent: str | None,
        partials: dict[pathlib.Path, pathlib.Path],
        log_file: TextIO | None,
    ) -> tuple[int, bool]:
        """Export every disk's diff with its checksum and index, side by side.
        Returns the first export that timed out or failed as (rc, timed_out);
        an export that cannot finish stops the others."""
        run, chain = job.rbd, job.output_dir
        assert run is not None and chain is not None
        gate, stop = asyncio.Semaphore(_PARALLEL_DISKS), asyncio.Event()

        async def export(dev: str, image: rbd.Image) -> tuple[int, bool]:
            final = chain / rbd.data_file(dev, job.level, run.ident)
            argv = self._rbd_argv(
                run.hv, image, rbd.export_diff(image, snap, parent), stream=True
            )
            partial = _partial(final, partials)
            async with gate:
                if stop.is_set():  # another export failed while this one waited
                    return -1, False
                self._say(job, log_file, f"[nc-backup] exporting {dev}: {image.spec}")
                rc, timed_out, digest, diff = await self._rbd_export(
                    job, argv, partial, log_file, dev
                )
            if timed_out or job.status == "cancelling":
                return rc, timed_out
            if rc != 0:
                raise JobError(
                    f"rbd export-diff of {image.spec} failed (exit code {rc})"
                )
            sidecar = final.with_name(final.name + ".sha256")
            _partial(sidecar, partials).write_text(
                f"{digest}  {final.name}\n", encoding="utf-8"
            )
            if diff is not None:  # else mounts walk the file instead
                index = _partial(rbddiff.index_path(final), partials)
                await asyncio.to_thread(
                    rbddiff.write_index, index, diff, partial.stat().st_size
                )
            return 0, False

        tasks = [asyncio.ensure_future(export(*disk)) for disk in run.disks.items()]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            stop.set()
            for proc in self._live_procs(job):
                self._signal(proc, signal.SIGTERM)
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return next(((rc, t) for rc, t in results if t or rc != 0), (0, False))

    async def _rbd_export(
        self,
        job: Job,
        argv: list[str],
        partial: pathlib.Path,
        log_file: TextIO | None,
        label: str,
    ) -> tuple[int, bool, str, rbddiff.Diff | None]:
        """Run one export into `partial`, hashing and parsing the stream on its
        way to the file, where it is compressed if the job says so; its output
        lines carry `label`. Returns (rc, timed_out, sha256, its Diff or None)."""
        level = (job.compress_level or DEFAULT_COMPRESS_LEVEL) if job.compress else None
        with partial.open("wb") as out:
            read_end, write_end = os.pipe()
            try:
                fcntl.fcntl(read_end, fcntl.F_SETPIPE_SZ, _PIPE_SIZE)
            except OSError:  # over the host's limit: the default size works
                pass
            tee = asyncio.ensure_future(asyncio.to_thread(_tee, read_end, out, level))
            try:
                with open(write_end, "wb") as sink:
                    rc, timed_out = await self._exec_phase(
                        job, argv, "backup", log_file, stdout=sink, label=label
                    )
            finally:
                try:
                    digest, diff, streamed = await tee
                except OSError as exc:
                    raise JobError(f"writing {partial.name}: {exc}") from exc
            await asyncio.to_thread(os.fsync, out.fileno())
            job.streamed_bytes += streamed
        return rc, timed_out, digest, diff

    async def _rbd_below_threshold(
        self, job: Job, parent: str, log_file: TextIO | None
    ) -> bool:
        run = job.rbd
        assert run is not None
        if run.threshold is None:
            return False
        try:
            changed = await self._rbd_thread(
                job, self._rbd_size, run.hv, run.disks, parent
            )
        except JobError as exc:
            self._say(job, log_file, f"[nc-backup] {exc}; threshold not applied")
            return False
        if changed >= run.threshold:
            return False
        self._say(
            job,
            log_file,
            f"[nc-backup] skipping backup: {changed} changed bytes is below the "
            f"threshold of {run.threshold}",
        )
        return True

    async def _rbd_undo(
        self,
        job: Job,
        snap: str,
        created: list[rbd.Image],
        partials: list[pathlib.Path],
    ) -> bool:
        """Take back a run that did not complete. True when nothing is left."""
        assert job.rbd is not None
        failures = await self._rbd_thread(
            job,
            self._rbd_remove_snapshots,
            job.rbd.hv,
            created,
            snap,
            phase="recovery",
            always=True,
        )
        for partial in partials:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                failures.append(f"could not remove {partial.name}: {exc}")
        for failure in failures:
            logger.warning("job %s: %s", job.id, failure)
        return not failures

    # ---- the freeze window (sync, in one piece) ------------------------------

    def _rbd_freeze_and_snapshot(
        self,
        job: Job,
        snap: str,
        created: list[rbd.Image],
        notes: list[str],
        record: Record,
    ) -> None:
        """Snapshot every disk at one moment: quiesce the guest, snapshot,
        release it. One worker-thread call, so a cancelled task can't stop it
        between the freeze and the thaw. `created` and `notes` fill as it goes."""
        run = job.rbd
        assert run is not None
        state = self._rbd_virsh(run.hv, record, "domstate", job.uuid)
        if state.returncode != 0:
            raise _failed("virsh domstate", state)
        release = None
        if state.stdout.strip() == "running":
            release = self._rbd_freeze(job, notes, record)
        try:
            self._rbd_snap_create_all(
                run.hv, list(run.disks.values()), snap, created, record
            )
        finally:
            if release is not None:
                for attempt in range(_RETRY_ATTEMPTS):
                    if attempt:
                        time.sleep(_RETRY_SECONDS)
                    if self._rbd_release(run.hv, job.uuid, release, record):
                        break
                else:
                    state = "suspended" if release == "resume" else "frozen"
                    raise JobError(
                        f"the guest is still {state}: `virsh {release}` keeps "
                        f"failing on {run.hv.name}; run it by hand"
                    )

    def _rbd_snap_create_all(
        self,
        hv: Hypervisor,
        images: list[rbd.Image],
        snap: str,
        created: list[rbd.Image],
        record: Record,
    ) -> None:
        """Snapshot every image at once, in one hypervisor session: the freeze
        lasts one round trip, not one per disk. `created` gets each image the
        snapshot may exist on, for the undo."""
        commands = [rbd.host_argv(i, rbd.snap_create(i, snap)) for i in images]
        result = self._rbd_exec(self._on_host(hv, rbd.parallel_argv(commands)), record)
        codes = rbd.parse_parallel(result.stdout, len(images))
        created.extend(
            i for i, code in zip(images, codes, strict=True) if code in (0, None)
        )
        for index, (image, code) in enumerate(zip(images, codes, strict=True)):
            if code is None:
                raise _failed(f"rbd snap create {image.spec}@{snap}", result)
            if code != 0:
                output = [
                    line.partition(": ")[2]
                    for line in result.stderr.splitlines()
                    if line.startswith(f"{index}: ")
                ]
                reason = f": {output[-1]}" if output else ""
                raise JobError(
                    f"rbd snap create {image.spec}@{snap} failed (exit code {code}){reason}"
                )

    def _rbd_freeze(self, job: Job, notes: list[str], record: Record) -> str | None:
        """Quiesce a running guest. Returns the virsh subcommand that releases
        it; None when it stays unquiesced (no guest agent, and a single disk
        needs no consistency across disks)."""
        run = job.rbd
        assert run is not None
        _mark(job, run.hv, "domfsthaw")
        freeze = self._rbd_virsh(run.hv, record, "domfsfreeze", job.uuid)
        if freeze.returncode == 0:
            return "domfsthaw"
        # A freeze that timed out may still be freezing: without a thaw the
        # guest's state is unknown, so stop here and keep the marker.
        thawed = self._rbd_release(run.hv, job.uuid, "domfsthaw", record)
        if not thawed and freeze.returncode == _TIMED_OUT:
            raise JobError(
                "the guest agent did not answer the freeze in time and the thaw "
                f"failed; check the guest, then `virsh domfsthaw` on {run.hv.name}"
            )
        _marker(job.uuid).unlink(missing_ok=True)
        if len(run.disks) == 1:
            notes.append(
                "[nc-backup] the guest agent did not freeze the filesystems; "
                "the snapshot is crash-consistent"
            )
            return None
        _mark(job, run.hv, "resume")
        suspend = self._rbd_virsh(run.hv, record, "suspend", job.uuid)
        if suspend.returncode != 0:
            self._rbd_release(run.hv, job.uuid, "resume", record)
            raise _failed("virsh suspend", suspend)
        notes.append(
            "[nc-backup] the guest agent did not freeze the filesystems; the VM "
            "is suspended while its disks are snapshotted"
        )
        return "resume"

    def _rbd_release(
        self, hv: Hypervisor, uuid: str, release: str, record: Record
    ) -> bool:
        """Thaw or resume a guest, once. True when it runs free again; its
        marker is then dropped."""
        released = self._rbd_virsh(hv, record, release, uuid).returncode == 0
        if not released and release == "resume":
            # Nothing to resume unless the VM is paused.
            state = self._rbd_virsh(hv, record, "domstate", uuid)
            released = state.returncode == 0 and state.stdout.strip() != "paused"
        if released:
            _marker(uuid).unlink(missing_ok=True)
        return released

    def release_frozen_guests(
        self, uuid: str | None = None, record: Record | None = None
    ) -> None:
        """Thaw or resume guests that an interrupted RBD backup left quiesced.
        Runs at startup for all of them, and before an RBD backup for its VM."""
        directory = state_dir() / _MARKER_DIR
        markers = [_marker(uuid)] if uuid else sorted(directory.glob("*.json"))
        for marker in markers:
            try:
                guest = str(uuidlib.UUID(marker.stem))
                data = json.loads(marker.read_text(encoding="utf-8"))
                release = data["release"]
                hv = next(
                    h
                    for h in self._cluster_hypervisors(data["cluster"])
                    if h.name == data["hypervisor"]
                )
                if release not in ("domfsthaw", "resume"):
                    raise ValueError(f"unknown release {release!r}")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
                logger.error("freeze marker %s is unusable: %r", marker, exc)
                continue
            if self._rbd_release(hv, guest, release, record or (lambda argv: None)):
                logger.warning(
                    "guest %s on %s: %s after an interrupted backup",
                    guest,
                    hv.name,
                    release,
                )
            else:
                logger.error(
                    "guest %s on %s may still be quiesced: virsh %s failed",
                    guest,
                    hv.name,
                    release,
                )

    # ---- restore --------------------------------------------------------------

    def _rbd_restore_plan(
        self,
        hv: Hypervisor,
        backup_dir: pathlib.Path,
        uuid: str,
        rotation: str,
        chain: str,
        *,
        pool: str | None,  # a libvirt rbd pool of `hv`; None = each disk's own
        pools: dict[str, str],  # the active libvirt rbd pools of `hv` → Ceph pool
        until: str | None,
        name: str | None,
        redefine: bool,
        disks: list[str],
        disk_pools: dict[str, str] | None = None,  # target dev → its own `pool`
        nics: list[host_nics.Choice] | None = None,  # None: every NIC as saved
    ) -> RbdRestore:
        """What a restore of an RBD chain does: every disk into a new image
        `<image>-restored-<timestamp>`, in its original pool, in `pool` or in
        its own of `disk_pools`; with `name`, the VM is then defined under it
        (plus `-restored-<timestamp>` unless `redefine`), its NICs connected
        as `nics` says. Raises ValueError for a request the chain can't
        serve."""
        chain_dir = catalog.chain_path(backup_dir, uuid, rotation, chain)
        point: int | str | None = catalog.last_point(chain_dir)
        if until is not None:
            if not catalog.is_restore_point(backup_dir, uuid, rotation, chain, until):
                raise ValueError(f"unknown restore point {until!r} for this chain")
            point = int(until.rsplit(".", 1)[1])
        if point is None:
            raise ValueError("the chain has no full backup")
        in_chain = catalog.chain_disks(p.name for p in chain_dir.iterdir())
        files = {
            dev: catalog.chain_data_files(
                backup_dir, uuid, rotation, chain, dev, until=until
            )
            for dev in in_chain
        }
        # Every disk must end at the same backup, or the VM would be torn.
        tails = {f[-1].name.removeprefix(dev) for dev, f in files.items() if f}
        if len(tails) != 1 or (until is None and not catalog.rbd_complete(chain_dir)):
            points = catalog.restore_points(backup_dir, uuid, rotation, chain)
            if until is None and points:
                raise ValueError(
                    "incomplete backup — choose an earlier restore point "
                    f"such as {points[-1]!r}"
                )
            raise ValueError("the chain has no complete backup across all disks")
        point = rbd.diff_ident(next(iter(tails))) or point
        # The saved definition names each disk's image and how to reach Ceph.
        try:
            xml = (chain_dir / rbd.config_file(point)).read_text(encoding="utf-8")
            saved = discovery.parse_disks(xml)
        except (OSError, ET.ParseError) as exc:
            raise ValueError(
                f"no usable VM definition saved with restore point {point}: {exc}"
            ) from exc
        sources = {d.dev: d.rbd for d in saved if d.rbd is not None}
        into = {dev: pool for dev in sources if pool is not None} | (disk_pools or {})
        for chosen in sorted({pool, *into.values()} - {None}):
            if chosen not in pools:
                raise discovery.PoolNotFound(chosen, "rbd")
        self._require_host_key(hv)
        libvirt_pool = {ceph: name for name, ceph in pools.items()}
        # Ceph pool → its libvirt pool's `<source>` and Ceph client, where the
        # restore and the VM defined take those in place of the VM's own.
        own: dict[str, tuple[ET.Element, rbd.CephAuth]] = {}
        via = next(iter(sources.values()), None)

        def quiet(argv: list[str]) -> None:
            pass

        def as_its_pool(ceph_pool: str, refusal: str) -> None:
            access = self._rbd_pool_access(hv, libvirt_pool[ceph_pool])
            stats = rbd.pool_stats(ceph_pool)
            if access is None or (
                self._rbd(hv, replace(via, auth=access[1]), stats, quiet).returncode
                != 0
            ):
                raise ValueError(refusal)
            own[ceph_pool] = access

        for ceph_pool in sorted({pools[p] for p in into.values()} if sources else ()):
            # The VM's Ceph client must be able to use the pool too. A host
            # that does not know that client takes the pool's.
            result = self._rbd(hv, via, rbd.pool_stats(ceph_pool), quiet)
            if result.returncode != 0:
                failed = _failed(f"Ceph pool '{ceph_pool}': rbd pool stats", result)
                as_its_pool(ceph_pool, str(failed))
        devs = in_chain if name or not disks else disks
        # A disk that stays in its own pool: on a host without the secret of
        # the VM's Ceph client, as that pool reaches Ceph too.
        kept = {sources[d].pool for d in devs if d in sources and d not in into}
        kept = kept & set(libvirt_pool) - set(own)
        secret = via.auth.secret if via is not None and via.auth else None
        if secret and kept:
            if self._rbd_virsh(hv, quiet, "secret-dumpxml", secret).returncode != 0:
                for ceph_pool in sorted(kept):
                    as_its_pool(
                        ceph_pool,
                        f"hypervisor '{hv.name}' has no libvirt secret {secret}, of "
                        f"the VM's Ceph client, and its pool for '{ceph_pool}' "
                        "names none that works",
                    )
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
        targets: dict[str, tuple[rbd.Image, list[pathlib.Path]]] = {}
        for dev in devs:
            if dev not in sources or not files.get(dev):
                raise ValueError(f"disk '{dev}' is not in this backup")
            ceph_pool = pools[into[dev]] if dev in into else None
            image = rbd.restore_target(sources[dev], stamp, ceph_pool)
            if image.pool in own:
                image = replace(image, auth=own[image.pool][1])
            # Fail closed: a host that does not have the pool is no target.
            if image.pool not in libvirt_pool:
                raise ValueError(
                    f"hypervisor '{hv.name}' has no active libvirt rbd pool for "
                    f"Ceph pool '{image.pool}'"
                )
            targets[dev] = (image, files[dev])
        plan = RbdRestore(hv, targets, xml, chain_dir, point)
        for dev, (image, _) in targets.items():
            # A data pool belongs to the pool the image was in.
            same_pool = image.pool == sources[dev].pool
            try:
                saved_info = json.loads(
                    (chain_dir / rbd.info_file(dev, point)).read_text("utf-8")
                )
                plan.options[dev] = rbd.create_options(saved_info, data_pool=same_pool)
            except FileNotFoundError:
                pass  # not saved with this backup: the pool's defaults
            except (OSError, ValueError) as exc:
                raise ValueError(
                    f"unusable image parameters saved for disk '{dev}': {exc}"
                ) from exc
        plan.libvirt_pools = tuple(
            sorted({libvirt_pool[image.pool] for image, _ in targets.values()})
        )
        if name:
            images = {dev: image for dev, (image, _) in targets.items()}
            plan.name = name if redefine else f"{name}{rbd.RESTORE_TAG}{stamp}"
            plan.domain_xml = restored_domain_xml(
                xml, images, plan.name, {pool: of[0] for pool, of in own.items()}
            )
            if nics is not None:
                saved_nics = host_nics.parse(xml)
                plan.domain_xml = host_nics.rewrite(plan.domain_xml, saved_nics, nics)
        return plan

    async def _rbd_restore(
        self, job: Job, plan: RbdRestore, log_file: TextIO | None
    ) -> tuple[int, bool]:
        """The phase of an RBD restore: create the new images, apply the chain's
        diffs to each in order, put back the boot files, then define the VM and
        give it its TPM state. Returns (rc, timed_out) like `_exec_phase`. A
        restore that does not get to a defined VM removes the images it created
        — and only those."""
        hv = plan.hv
        created: list[rbd.Image] = []
        done = False
        try:
            # Create fails when a name is taken: an existing image is never
            # written, and no data is copied before every name is known free.
            for dev, (image, _) in plan.disks.items():
                if dev not in plan.options:
                    self._say(
                        job,
                        log_file,
                        f"[nc-backup] {dev}: no image parameters in this backup; "
                        f"{image.spec} gets its pool's defaults",
                    )
                await self._rbd_thread(
                    job,
                    self._rbd_create,
                    hv,
                    image,
                    plan.options.get(dev, []),
                    phase="restore",
                )
                created.append(image)
            rc, timed_out = await self._rbd_import_disks(job, plan, log_file)
            if rc != 0 or timed_out or job.status == "cancelling":
                return rc, timed_out
            try:
                boot = vmstate.boot_files(plan.saved_xml)
            except vmstate.InvalidPath as exc:
                raise JobError(str(exc)) from exc
            await self._rbd_put_back(job, plan, boot, log_file)
            if plan.domain_xml is not None:
                name = await self._rbd_thread(
                    job, self._rbd_define, hv, plan.domain_xml, phase="restore"
                )
                self._say(job, log_file, f"[nc-backup] {name}")
            done = True  # from here on a failure leaves the images and the VM
            for pool in plan.libvirt_pools:  # so libvirt lists the new volumes
                await self._rbd_thread(
                    job,
                    lambda record, pool=pool: self._rbd_virsh(
                        hv, record, "pool-refresh", pool
                    ),
                    phase="restore",
                )
            if plan.name is not None:
                state, autostart = await self._rbd_thread(
                    job, self._rbd_defined_state, plan, phase="restore"
                )
                await self._rbd_put_back(job, plan, state, log_file)
                if autostart:
                    self._say(job, log_file, "[nc-backup] marked for autostart")
            return 0, False
        except _Cancelled:
            return -1, False
        finally:
            if not done:
                for failure in await self._rbd_thread(
                    job, self._rbd_discard, hv, created, phase="recovery", always=True
                ):
                    self._say(job, log_file, f"[nc-backup] {failure}")

    async def _rbd_import_disks(
        self, job: Job, plan: RbdRestore, log_file: TextIO | None
    ) -> tuple[int, bool]:
        """Apply each disk's diffs in order, the disks side by side. Returns
        the first import that timed out or failed as (rc, timed_out); an import
        that cannot finish stops the others."""
        gate, stop = asyncio.Semaphore(_PARALLEL_DISKS), asyncio.Event()

        async def restore(
            dev: str, image: rbd.Image, files: list[pathlib.Path]
        ) -> tuple[int, bool]:
            async with gate:
                for path in files:
                    if stop.is_set():  # another disk failed
                        return -1, False
                    argv = self._rbd_argv(
                        plan.hv, image, rbd.import_diff(image), stream=True
                    )
                    self._say(
                        job,
                        log_file,
                        f"[nc-backup] importing {path.name} into {image.spec}",
                    )
                    with path.open("rb") as data:
                        progress = asyncio.ensure_future(
                            self._rbd_import_progress(job, data, path.name)
                        )
                        try:
                            rc, timed_out = await self._rbd_import(
                                job, argv, data, log_file, dev
                            )
                        finally:
                            progress.cancel()
                    if timed_out or job.status == "cancelling":
                        return rc, timed_out
                    if rc != 0:
                        raise JobError(
                            f"rbd import-diff of {path.name} into {image.spec} "
                            f"failed (exit code {rc})"
                        )
                    self._publish(
                        job, "progress", f"Importing {path.name}: 100% complete...done."
                    )
                # The diffs brought the backup's snapshots along.
                await self._rbd_thread(
                    job,
                    self._rbd_clear_snapshots,
                    plan.hv,
                    {dev: image},
                    None,
                    phase="restore",
                )
                self._say(job, log_file, f"[nc-backup] restored {dev} to {image.spec}")
            return 0, False

        tasks = [
            asyncio.ensure_future(restore(dev, image, files))
            for dev, (image, files) in plan.disks.items()
        ]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            stop.set()
            for proc in self._live_procs(job):
                self._signal(proc, signal.SIGTERM)
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return next(((rc, t) for rc, t in results if t or rc != 0), (0, False))

    def _rbd_create(
        self, hv: Hypervisor, image: rbd.Image, options: list[str], record: Record
    ) -> None:
        result = self._rbd(hv, image, rbd.create(image, options), record)
        if result.returncode != 0:
            raise _failed(f"rbd create {image.spec}", result)

    async def _rbd_import(
        self,
        job: Job,
        argv: list[str],
        data: BinaryIO,
        log_file: TextIO | None,
        label: str,
    ) -> tuple[int, bool]:
        """Run one import fed with the stream of diff file `data`: the file
        itself, or what a compressed one unpacks to; its output lines carry
        `label`. Returns (rc, timed_out)."""
        if not rbddiff.is_compressed(data):
            result = await self._exec_phase(
                job, argv, "restore", log_file, stdin=data, label=label
            )
            job.streamed_bytes += data.tell()
            return result
        read_end, write_end = os.pipe()
        pump = asyncio.ensure_future(asyncio.to_thread(_unpack_into, data, write_end))
        rc = -1
        try:
            # Closed when the import is over, so a pump still writing stops.
            with open(read_end, "rb") as source:
                rc, timed_out = await self._exec_phase(
                    job, argv, "restore", log_file, stdin=source, label=label
                )
        finally:
            try:
                job.streamed_bytes += await pump
            except BrokenPipeError:  # the import ended first
                if rc == 0:
                    raise JobError("the import ended before its stream") from None
            except (OSError, rbddiff.DiffError) as exc:
                raise JobError(f"reading {data.name}: {exc}") from exc
        return rc, timed_out

    async def _rbd_import_progress(self, job: Job, data: BinaryIO, name: str) -> None:
        """Publish how far the import has read `data`, whose offset its reader
        shares: `rbd import-diff` reports none for a stream."""
        size = os.fstat(data.fileno()).st_size or 1
        while True:
            await asyncio.sleep(_PROGRESS_SECONDS)
            done = os.lseek(data.fileno(), 0, os.SEEK_CUR) * 100 // size
            self._publish(job, "progress", f"Importing {name}: {done}% complete...")

    def _rbd_define(self, hv: Hypervisor, xml: str, record: Record) -> str:
        uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
        virsh = shlex.split(self._config().config.runner.virsh_command)
        argv = [*virsh, "-c", uri, "define", "/dev/stdin"]
        result = self._rbd_exec(argv, record, stdin=xml)
        if result.returncode != 0:
            raise _failed("virsh define", result)
        return result.stdout.strip()

    async def _rbd_put_back(
        self,
        job: Job,
        plan: RbdRestore,
        files: dict[str, str],
        log_file: TextIO | None,
    ) -> None:
        """Write saved files (saved name → host path) back to the hypervisor,
        where they are missing: an existing file is never written."""
        for line in await self._rbd_thread(
            job, self._rbd_write_files, plan, files, phase="restore"
        ):
            self._say(job, log_file, f"[nc-backup] {line}")

    def _rbd_write_files(
        self, plan: RbdRestore, files: dict[str, str], record: Record
    ) -> list[str]:
        lines = []
        for name, path in files.items():
            saved = plan.chain / vmstate.saved_name(name, plan.point)
            if not saved.is_file():
                lines.append(f"{path} is not in this backup")
            elif not path.startswith(vmstate.RESTORE_ROOT):
                lines.append(f"{path} is outside {vmstate.RESTORE_ROOT}: not restored")
            else:
                with saved.open("rb") as data:
                    result = self._host_file(plan.hv, "write", path, record, stdin=data)
                if result.returncode not in (0, 17):
                    raise _failed(f"restoring {path}", result)
                kept = result.returncode == 17
                lines.append(f"{path} exists: kept" if kept else f"restored {path}")
        return lines

    def _rbd_defined_state(
        self, plan: RbdRestore, record: Record
    ) -> tuple[dict[str, str], bool]:
        """For the VM just defined: its TPM state files (saved name → host
        path, under its new uuid) and whether it was marked for autostart."""
        assert plan.name is not None
        result = self._rbd_virsh(plan.hv, record, "domuuid", plan.name)
        try:
            uuid = str(uuidlib.UUID(result.stdout.strip()))
            device = vmstate.tpm(plan.saved_xml, uuid)
            saved = vmstate.saved_tpm_files(
                [p.name for p in plan.chain.iterdir()], plan.point
            )
            state = (
                {f"{vmstate.TPM_PREFIX}{n}": device.host_path(n) for n in saved}
                if device
                else {}
            )
        except (ValueError, OSError) as exc:
            raise JobError(f"TPM state not restored: {exc}") from exc
        marker = plan.chain / vmstate.saved_name(vmstate.AUTOSTART, plan.point)
        if not marker.exists():
            return state, False
        result = self._rbd_virsh(plan.hv, record, "autostart", plan.name)
        if result.returncode != 0:
            raise _failed("virsh autostart", result)
        return state, True

    def _rbd_discard(
        self, hv: Hypervisor, images: list[rbd.Image], record: Record
    ) -> list[str]:
        """Remove the images a failed restore created; returns what could not
        be. An import that was just stopped may hold its image a moment longer."""
        failures = []
        for image in images:
            for attempt in range(_RETRY_ATTEMPTS):
                if attempt:
                    time.sleep(_RETRY_SECONDS)
                try:
                    self._rbd_clear_snapshots(hv, {"": image}, None, record)
                except JobError:
                    pass  # the removal below reports what is wrong
                result = self._rbd(hv, image, rbd.remove(image), record)
                if result.returncode == 0:
                    break
            else:
                failures.append(str(_failed(f"rbd rm {image.spec}", result)))
        return failures

    def drop_rbd_anchors(self, cluster: Cluster, *chain_dirs: pathlib.Path) -> None:
        """Best-effort, for chains nothing will continue from: remove the
        snapshots each left on the images it backed up. Asks the cluster's
        hypervisors in turn until one can be reached."""
        # Per image, the chains that backed it up. Newest first: an image is
        # reached with the authentication the newest of them has.
        found: dict[str, tuple[rbd.Image, list[str]]] = {}
        for chain_dir in sorted(chain_dirs, key=lambda d: d.name, reverse=True):
            meta = catalog.read_chain_meta(chain_dir) or {}
            backed_up = meta.get("disks")
            if meta.get("engine") != "rbd" or not isinstance(backed_up, dict):
                continue
            try:
                point = catalog.last_point(chain_dir)
                xml = (chain_dir / rbd.config_file(point or 0)).read_text("utf-8")
                disks = discovery.parse_disks(xml)
            except (OSError, ET.ParseError) as exc:
                logger.warning("no images known for chain %s: %s", chain_dir, exc)
                continue
            # The saved definition lists every disk; the chain's own record
            # says which it holds, and no other image is touched.
            for d in disks:
                if d.rbd is None or backed_up.get(d.dev) != d.rbd.spec:
                    continue
                own = found.setdefault(d.rbd.spec, (d.rbd, []))[1]
                own.append(f"{rbd.SNAP_PREFIX}{chain_dir.name}-")
        if not found:
            return
        for hv in cluster.hypervisors:
            try:
                listed = [
                    (
                        image,
                        own,
                        self._rbd(hv, image, rbd.snap_ls(image), lambda argv: None),
                    )
                    for image, own in found.values()
                ]
                if any(result.returncode == _SSH_FAILED for *_, result in listed):
                    continue  # this host can't be reached; the next may
                for image, own, result in listed:
                    names = rbd.parse_snap_names(result.stdout or "[]")
                    for name in (n for n in names if n.startswith(tuple(own))):
                        gone = self._rbd(
                            hv, image, rbd.snap_rm(image, name), lambda argv: None
                        )
                        if gone.returncode != 0:
                            logger.warning("%s", _failed(f"rbd snap rm {name}", gone))
            except (JobError, ValueError) as exc:
                logger.warning("snapshots of %s not removed: %s", cluster.name, exc)
            return

    # ---- verify --------------------------------------------------------------

    async def _rbd_verify(
        self,
        job: Job,
        groups: list[tuple[list[pathlib.Path], str | None]],
        log_file: TextIO | None,
    ) -> str | None:
        """Check chain files off the loop: per disk, its files in chain order
        and the snapshot the first one starts at (see `verify_files`). Returns
        the first problem, None when all is well."""
        loop = asyncio.get_running_loop()

        def say(line: str) -> None:  # from the thread, as each file is done
            loop.call_soon_threadsafe(self._say, job, log_file, line)

        last = 0.0

        def progress(name: str, done: int, size: int) -> None:  # from the thread
            nonlocal last
            now = time.monotonic()
            if done < size and now - last < _PROGRESS_SECONDS:
                return
            last = now
            frame = f"Verifying {name}: {done * 100 // (size or 1)}% complete..."
            loop.call_soon_threadsafe(self._publish, job, "progress", frame)

        def check() -> str | None:
            for files, after in groups:
                problem = verify_files(
                    files, after, lambda: job.status != "running", say, progress
                )
                if problem is not None:
                    return problem
            return None

        problem = await asyncio.to_thread(check)
        await asyncio.sleep(0)  # let the last lines through first
        if problem is not None:
            self._say(job, log_file, f"[nc-backup] verify failed: {problem}")
        return problem

    async def _rbd_verify_new(self, job: Job, log_file: TextIO | None) -> str | None:
        """Verify the files a backup just wrote against their stream checksums."""
        run, chain = job.rbd, job.output_dir
        assert run is not None and chain is not None
        parent = run.snapshots(chain.name)[1]
        groups = [
            ([chain / rbd.data_file(dev, job.level, run.ident)], parent)
            for dev in run.disks
        ]
        return await self._rbd_verify(job, groups, log_file)

    async def _rbd_verify_chain(
        self,
        job: Job,
        backup_dir: pathlib.Path,
        rotation: str,
        chain: str,
        log_file: TextIO | None,
    ) -> tuple[int, bool]:
        """The phase of an on-demand verify of an RBD chain: every disk's files,
        from the full on. Returns (rc, timed_out) like `_exec_phase`."""
        chain_dir = catalog.chain_path(backup_dir, job.uuid, rotation, chain)
        disks = catalog.chain_disks(p.name for p in chain_dir.iterdir())
        groups: list[tuple[list[pathlib.Path], str | None]] = [
            (catalog.chain_data_files(backup_dir, job.uuid, rotation, chain, d), None)
            for d in disks
        ]
        # Differentials an increment or a newer one replaced: each on its own.
        used = {path for files, _ in groups for path in files}
        for path in sorted(chain_dir.iterdir()):
            ident = rbd.diff_ident(path.name)
            if ident is not None and path not in used:
                after = rbd.snap_name(chain, int(ident.split("-")[0]))
                groups.append(([path], after))
        if not groups or not all(files for files, _ in groups):
            problem: str | None = "the chain has a disk without a full backup"
        elif not catalog.rbd_complete(chain_dir):
            problem = "incomplete restore point across RBD disks"
        else:
            problem = await self._rbd_verify(job, groups, log_file)
        if problem is not None:
            job.error = f"backup verification failed: {problem}"
        return (0 if problem is None else 1), False
