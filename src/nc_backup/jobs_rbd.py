"""The Ceph RBD backup engine for `JobManager`, as a mixin.

A VM whose disks are all RBD images is backed up with image snapshots and
`rbd export-diff`: the commands run on the hypervisor (see `rbd.py`) and each
diff streams back into the chain folder. `JobManager` mixes this in, so `self`
is the same object.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import os
import pathlib
import shlex
import subprocess
import time
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TextIO

from . import catalog, discovery, rbd, rbddiff, remote
from .config import Hypervisor, Vm, qemu_ssh_dir, qemu_tls_dir, state_dir
from .engine import chain_dir_name
from .job_errors import JobError

if TYPE_CHECKING:
    from .jobs import Job

logger = logging.getLogger(__name__)

# One file per guest that is frozen or suspended for its snapshots, so a run
# that dies in between is undone at the next start (see release_frozen_guests).
_MARKER_DIR = "rbd-frozen"
_RELEASE_ATTEMPTS = 3
_RELEASE_RETRY_SECONDS = 2.0
_TIMED_OUT = 124
_HASH_CHUNK = 1 << 20

Record = Callable[[list[str]], None]


class _Cancelled(Exception):
    """The job was cancelled between two steps."""


@dataclass
class RbdRun:
    """What one RBD backup works on. Set at submit, in memory only."""

    hv: Hypervisor
    disks: dict[str, rbd.Image]  # target dev → image
    point: int  # restore point this run writes; 0 = the chain's full
    threshold: int | None = None  # skip an incremental below these changed bytes
    # The chain can be continued: the run completed, or was undone cleanly.
    intact: bool = False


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
            "one backup covers one kind — set the VM's `disks`"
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


def _sha256(path: pathlib.Path, stop: Callable[[], bool]) -> str | None:
    """Hex digest of a file; None when `stop` turns true on the way."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            if stop():
                return None
            digest.update(chunk)
    return digest.hexdigest()


def verify_files(
    files: list[pathlib.Path],
    after: str | None,
    write_missing: bool,
    stop: Callable[[], bool],
    lines: list[str],
) -> str | None:
    """Check one disk's files in chain order. Each must be a complete rbd diff
    that starts at the snapshot the previous one ends at (`after` for the
    first) and match its `.sha256` sidecar; a missing sidecar is written when
    `write_missing`. Returns the first problem, None when all is well."""
    for path in files:
        try:
            diff = rbddiff.read(path)
            digest = _sha256(path, stop)
            if digest is None:
                return "cancelled"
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
            elif write_missing:
                sidecar.write_text(f"{digest}  {path.name}\n", encoding="utf-8")
                note = "sha256 recorded"
            else:
                note = "no sha256 recorded"
        except (OSError, rbddiff.DiffError) as exc:
            return f"{path.name}: {exc}"
        lines.append(
            f"[nc-backup] {path.name}: {diff.data_bytes} bytes of data in "
            f"{len(diff.extents)} extents, {note}"
        )
    return None


class RbdJobsMixin:
    """`JobManager`'s Ceph RBD backups. Not usable on its own."""

    # ---- short commands on the hypervisor (sync; run off the loop) ----------

    def _rbd_exec(
        self, argv: list[str], record: Record
    ) -> subprocess.CompletedProcess[str]:
        """Run one short command, bounded by `discovery_timeout`. Never raises."""
        record(argv)
        timeout = self._config().config.runner.discovery_timeout
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                argv, _TIMED_OUT, "", f"timed out after {timeout:g}s"
            )
        except OSError as exc:
            return subprocess.CompletedProcess(argv, 127, "", str(exc))

    def _rbd_argv(self, hv: Hypervisor, image: rbd.Image, args: list[str]) -> list[str]:
        prefix = remote.ssh_prefix(hv, qemu_ssh_dir())
        if prefix is None:
            raise JobError(f"no ssh key to run rbd on hypervisor '{hv.name}'")
        return remote.command(prefix, rbd.host_argv(image, args))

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
        result = self._rbd_virsh(hv, record, "dumpxml", uuid)
        if result.returncode != 0:
            raise _failed("virsh dumpxml", result)
        return result.stdout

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
        if (level or vm.type.value) == "diff":
            raise ValueError(
                "differential backups are not supported for Ceph RBD disks; use inc"
            )
        chain, eff_level = self._resolve_chain(
            vm, level, now, last_broken, backup_dir, "rbd"
        )
        point: int | None = 0
        if eff_level == "inc":
            point = self._rbd_next_point(hv, chain, disks, record)
            if point is None:
                chain, eff_level, point = chain.parent / chain_dir_name(now), "full", 0
        reserved = 0
        if self._config().config.backup.min_free_percent > 0:
            parent = rbd.snap_name(chain.name, point - 1) if point else None
            try:
                reserved = self._rbd_size(hv, disks, parent, record)
            except JobError as exc:  # best-effort, like the virtnbd estimate
                logger.warning("size estimate for %s failed: %s", vm.uuid, exc)
        return chain, eff_level, RbdRun(hv, disks, point, vm.threshold), reserved

    def _rbd_next_point(
        self,
        hv: Hypervisor,
        chain: pathlib.Path,
        disks: dict[str, rbd.Image],
        record: Record,
    ) -> int | None:
        """The restore point an incremental on `chain` writes, or None when the
        chain can't be continued: its disks changed, or an image lost the
        snapshot of the chain's newest point."""
        meta = catalog.read_chain_meta(chain) or {}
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
        except (JobError, rbd.InvalidName):
            return None
        return last + 1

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

    def _rbd_say(self, job: Job, log_file: TextIO | None, line: str) -> None:
        if log_file is not None:
            log_file.write(line + "\n")
        self._publish(job, "line", line)

    async def _rbd_backup(self, job: Job, log_file: TextIO | None) -> tuple[int, bool]:
        """The backup phase of an RBD job: snapshot every disk under one freeze,
        export each diff into the chain, then move the anchor snapshot. Returns
        (rc, timed_out) like `_exec_phase`; a run that does not complete takes
        its snapshots and partial files back."""
        run, chain = job.rbd, job.output_dir
        assert run is not None and chain is not None
        hv, disks = run.hv, run.disks
        snap = rbd.snap_name(chain.name, run.point)
        parent = rbd.snap_name(chain.name, run.point - 1) if run.point else None
        created: list[rbd.Image] = []
        partials: dict[pathlib.Path, pathlib.Path] = {}  # partial → final name
        try:
            await self._rbd_thread(job, self.release_frozen_guests, job.uuid)
            if parent and await self._rbd_below_threshold(job, parent, log_file):
                job.threshold_skipped = run.intact = True
                return 0, False
            await self._rbd_thread(job, self._rbd_clear_snapshots, hv, disks, parent)
            if parent is None:
                await asyncio.to_thread(
                    catalog.write_chain_meta,
                    chain,
                    False,
                    None,
                    engine="rbd",
                    disks={dev: image.spec for dev, image in disks.items()},
                )
            xml = await self._rbd_thread(job, self._rbd_domain_xml, hv, job.uuid)
            notes: list[str] = []
            try:
                await self._rbd_thread(
                    job, self._rbd_freeze_and_snapshot, job, snap, created, notes
                )
            finally:
                for note in notes:
                    self._rbd_say(job, log_file, note)
            for dev, image in disks.items():
                final = chain / rbd.data_file(dev, job.level, run.point)
                partial = final.with_name(final.name + ".partial")
                partials[partial] = final
                argv = self._rbd_argv(hv, image, rbd.export_diff(image, snap, parent))
                with partial.open("wb") as out:
                    rc, timed_out = await self._exec_phase(
                        job, argv, "backup", log_file, stdout=out
                    )
                    await asyncio.to_thread(os.fsync, out.fileno())
                if timed_out or job.status == "cancelling":
                    return rc, timed_out
                if rc != 0:
                    raise JobError(
                        f"rbd export-diff of {image.spec} failed (exit code {rc})"
                    )
            for partial, final in partials.items():
                partial.rename(final)
            (chain / rbd.config_file(run.point)).write_text(xml, encoding="utf-8")
            run.intact = True
        except _Cancelled:
            return -1, False
        finally:
            if not run.intact:
                run.intact = await self._rbd_undo(job, snap, created, partials)
        # The new snapshot is the anchor of the next incremental; a copy keeps none.
        for name in filter(None, [parent, snap if job.level == "copy" else None]):
            for failure in await self._rbd_thread(
                job, self._rbd_remove_snapshots, hv, created, name, always=True
            ):
                self._rbd_say(job, log_file, f"[nc-backup] {failure}")
        return 0, False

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
            self._rbd_say(job, log_file, f"[nc-backup] {exc}; threshold not applied")
            return False
        if changed >= run.threshold:
            return False
        self._rbd_say(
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
        partials: dict[pathlib.Path, pathlib.Path],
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
            for image in run.disks.values():
                result = self._rbd(run.hv, image, rbd.snap_create(image, snap), record)
                if result.returncode != 0:
                    raise _failed(f"rbd snap create {image.spec}@{snap}", result)
                created.append(image)
        finally:
            if release is not None:
                for attempt in range(_RELEASE_ATTEMPTS):
                    if attempt:
                        time.sleep(_RELEASE_RETRY_SECONDS)
                    if self._rbd_release(run.hv, job.uuid, release, record):
                        break
                else:
                    state = "suspended" if release == "resume" else "frozen"
                    raise JobError(
                        f"the guest is still {state}: `virsh {release}` keeps "
                        f"failing on {run.hv.name}; run it by hand"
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

    # ---- verify --------------------------------------------------------------

    async def _rbd_verify(
        self,
        job: Job,
        groups: list[tuple[list[pathlib.Path], str | None]],
        write_missing: bool,
        log_file: TextIO | None,
    ) -> str | None:
        """Check chain files off the loop: per disk, its files in chain order
        and the snapshot the first one starts at (see `verify_files`). Returns
        the first problem, None when all is well."""
        lines: list[str] = []

        def check() -> str | None:
            for files, after in groups:
                problem = verify_files(
                    files, after, write_missing, lambda: job.status != "running", lines
                )
                if problem is not None:
                    return problem
            return None

        try:
            problem = await asyncio.to_thread(check)
        finally:
            for line in lines:
                self._rbd_say(job, log_file, line)
        if problem is not None:
            self._rbd_say(job, log_file, f"[nc-backup] verify failed: {problem}")
        return problem

    async def _rbd_verify_new(self, job: Job, log_file: TextIO | None) -> str | None:
        """Verify the files a backup just wrote, and record their checksums."""
        run, chain = job.rbd, job.output_dir
        assert run is not None and chain is not None
        parent = rbd.snap_name(chain.name, run.point - 1) if run.point else None
        groups = [
            ([chain / rbd.data_file(dev, job.level, run.point)], parent)
            for dev in run.disks
        ]
        return await self._rbd_verify(job, groups, True, log_file)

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
        if not groups or not all(files for files, _ in groups):
            problem: str | None = "the chain has a disk without a full backup"
        else:
            problem = await self._rbd_verify(job, groups, False, log_file)
        if problem is not None:
            job.error = f"backup verification failed: {problem}"
        return (0 if problem is None else 1), False
