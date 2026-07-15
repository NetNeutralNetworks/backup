"""Read-only file-restore mounts: map a backup chain to an NBD block device,
mount its filesystems read-only, and expose a browse/download surface.

A mount is a short-lived *session*: `open` maps a chain (via `virtnbdmap`, which
starts an nbdkit COW overlay so the backup files are never modified) to a free
`/dev/nbdN`, then mounts each recognizable partition read-only under
`{system.mount_dir}/{mount_id}/`. `ls`/`read_file`/`download_path` browse the
mounted tree behind a strict path-containment guard. `close` unmounts, tears down
the mapper, and frees the device — best-effort and idempotent, so a partial open
never leaks a device or mountpoint.

Everything runs as local subprocesses on the backup server (no hypervisor). This
needs the `nbd` kernel module loaded on the host with partition support
(`modprobe nbd max_part=16`), `/dev/nbd*` exposed to the container, `nbdkit`
installed (virtnbdmap's backend), and CAP_SYS_ADMIN to mount — see the deploy docs.

Modeled on `StorageCache` (background task lifecycle) and the `RecoveryResult`
best-effort-teardown idiom in `recovery.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import pathlib
import shutil
import time
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import catalog, engine
from .config import AppConfig

logger = logging.getLogger(__name__)

# How long to wait for the mapped device to present a non-zero size after the
# mapper starts before giving up (nbdkit + kernel setup is usually sub-second).
_DEVICE_READY_TIMEOUT = 15.0
_DEVICE_POLL_INTERVAL = 0.25
# Filesystems we never try to mount: no data to browse, or need extra tooling
# (LVM/LUKS) that the plan explicitly scopes out for now.
_UNMOUNTABLE_FSTYPES = frozenset(
    {"", "swap", "LVM2_member", "crypto_LUKS", "linux_raid_member"}
)


class MountError(Exception):
    """A mount operation failed (maps to 400/500 at the API)."""


class MountNotFound(MountError):
    """No such mount session, chain, or disk (maps to 404)."""


class MountConflict(MountError):
    """Cannot open: the VM has a running job, or the device pool is exhausted (409)."""


@dataclass
class _Filesystem:
    """A single mounted partition within a session."""

    device: str  # e.g. /dev/nbd8p1
    fstype: str
    mountpoint: pathlib.Path  # {mount_root}/{name}
    name: str  # the leaf under mount_root (e.g. "nbd8p1")


@dataclass
class MountSession:
    id: str
    uuid: str
    rotation: str
    chain: str
    disk: str  # the target dev whose chain was mapped (e.g. "vda")
    point: str | None  # restore-point checkpoint, or None = whole chain (latest)
    device_index: int  # N in /dev/nbdN
    mount_root: pathlib.Path
    created_at: str
    filesystems: list[_Filesystem] = field(default_factory=list)
    proc: asyncio.subprocess.Process | None = None  # the live virtnbdmap process
    last_used: float = field(default_factory=time.monotonic)

    @property
    def device(self) -> str:
        return f"/dev/nbd{self.device_index}"

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "uuid": self.uuid,
            "rotation": self.rotation,
            "chain": self.chain,
            "disk": self.disk,
            "point": self.point,
            "device": self.device,
            "created_at": self.created_at,
            "roots": [
                {"name": fs.name, "fstype": fs.fstype} for fs in self.filesystems
            ],
        }


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


async def _run(argv: list[str]) -> tuple[int, str]:
    """Run a command to completion, returning (returncode, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace")


class MountManager:
    """Opens, tracks, browses and closes read-only backup mounts."""

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        jobs: Any,
    ) -> None:
        self._config = config_getter
        self._jobs = jobs  # JobManager — consulted so we never map a chain mid-write
        self._sessions: dict[str, MountSession] = {}
        self._lock = asyncio.Lock()  # serializes open/close (device pool + teardown)
        self._reaper: asyncio.Task[None] | None = None

    # ---- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._reaper = asyncio.create_task(self._reap_loop(), name="mount-reaper")

    async def stop(self) -> None:
        """Cancel the reaper and tear down every live mount (called on shutdown)."""
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
            self._reaper = None
        async with self._lock:
            for session in list(self._sessions.values()):
                await self._teardown(session)
            self._sessions.clear()

    # ---- reads -------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        return [s.summary() for s in self._sessions.values()]

    def _session_or_404(self, mount_id: str) -> MountSession:
        session = self._sessions.get(mount_id)
        if session is None:
            raise MountNotFound(f"no such mount '{mount_id}'")
        return session

    @staticmethod
    def _contains(root: pathlib.Path, target: pathlib.Path) -> bool:
        """True iff `target` is `root` or lies beneath it (both already resolved)."""
        return target == root or root in target.parents

    def _resolve_within(self, session: MountSession, rel: str) -> pathlib.Path:
        """Resolve a user-supplied path against the mount root, refusing escapes.

        `resolve()` collapses `..` and follows every symlink, so a guest symlink
        pointing outside the mount (including an absolute one, which resolves
        against the host root) lands outside `mount_root` and is rejected. This is
        the only traversal guard in the codebase — build all file access on it.
        Matching on resolved-path ancestry (not a string prefix) also means a
        sibling like `/mnt/abc-evil` can't masquerade as being under `/mnt/abc`.
        """
        root = session.mount_root.resolve()
        target = (root / rel.lstrip("/")).resolve()
        if not self._contains(root, target):
            raise MountError(f"path escapes the mount: {rel!r}")
        return target

    def ls(self, mount_id: str, rel: str) -> dict[str, Any]:
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        root = session.mount_root.resolve()
        target = self._resolve_within(session, rel)
        if not target.is_dir():
            raise MountNotFound(f"not a directory: {rel!r}")
        entries: list[dict[str, Any]] = []
        with contextlib.suppress(OSError):
            for entry in sorted(target.iterdir(), key=lambda p: p.name):
                # A guest symlink that resolves outside the mount is shown by name
                # only — never followed for metadata, so no host file's size/mtime
                # can leak, and it's neither navigable nor downloadable (both re-run
                # the guard). Broken links land here too.
                if entry.is_symlink() and not self._contains(root, entry.resolve()):
                    entries.append({"name": entry.name, "type": "other", "size": None})
                    continue
                try:
                    st = entry.stat()
                    is_dir = entry.is_dir()
                    entries.append(
                        {
                            "name": entry.name,
                            "type": "dir" if is_dir else "file",
                            "size": None if is_dir else st.st_size,
                            "modified": datetime.datetime.fromtimestamp(
                                st.st_mtime, datetime.UTC
                            ).isoformat(),
                        }
                    )
                except OSError:
                    entries.append({"name": entry.name, "type": "other", "size": None})
        return {"path": rel.strip("/"), "entries": entries}

    def file_for_download(self, mount_id: str, rel: str) -> pathlib.Path:
        """The absolute, contained path of a regular file to stream, or raise."""
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        target = self._resolve_within(session, rel)
        if not target.is_file():
            raise MountNotFound(f"not a file: {rel!r}")
        return target

    # ---- open --------------------------------------------------------------

    async def open(
        self,
        backup_dir: pathlib.Path,
        uuid: str,
        rotation: str,
        chain: str,
        *,
        point: str | None = None,
        disk: str | None = None,
    ) -> dict[str, Any]:
        """Map a chain read-only and mount its filesystems; returns the summary."""
        if self._jobs.is_active(uuid):
            # The newest increment of this chain may be mid-write — mapping it now
            # would read a torn file. Refuse until the job settles.
            raise MountConflict(f"a job is running for VM '{uuid}'; try again later")

        chain_dir = catalog.chain_path(backup_dir, uuid, rotation, chain)
        if not chain_dir.is_dir():
            raise MountNotFound(f"no such chain {rotation}/{chain} for VM '{uuid}'")

        disks = catalog._chain_disks(p.name for p in chain_dir.iterdir())
        if not disks:
            raise MountNotFound(f"chain {rotation}/{chain} contains no disks")
        disk = disk or disks[0]
        if disk not in disks:
            raise MountNotFound(f"no disk '{disk}' in chain (have: {', '.join(disks)})")
        full_data = chain_dir / f"{disk}.full.data"
        if not full_data.is_file():
            # A `copy` chain names its base <disk>.copy.data, not .full.data.
            copy_data = chain_dir / f"{disk}.copy.data"
            if not copy_data.is_file():
                raise MountNotFound(f"no base image for disk '{disk}' in chain")
            full_data = copy_data

        if point is not None:
            points = catalog.restore_points(backup_dir, uuid, rotation, chain)
            if point not in points:
                raise MountError(f"unknown restore point {point!r} for this chain")

        async with self._lock:
            index = self._alloc_device()
            mount_id = uuidlib.uuid4().hex[:12]
            session = MountSession(
                id=mount_id,
                uuid=uuid,
                rotation=rotation,
                chain=chain,
                disk=disk,
                point=point,
                device_index=index,
                mount_root=self._config().system.mount_dir / mount_id,
                created_at=_now(),
            )
            try:
                await self._map_and_mount(session, backup_dir, full_data)
            except Exception:
                await self._teardown(session)  # never leak a half-open mount
                raise
            self._sessions[session.id] = session
            logger.info(
                "mount %s: opened %s %s/%s disk=%s point=%s on %s (%d fs)",
                session.id, uuid, rotation, chain, disk, point or "latest",
                session.device, len(session.filesystems),
            )
            return session.summary()

    async def _map_and_mount(
        self,
        session: MountSession,
        backup_dir: pathlib.Path,
        full_data: pathlib.Path,
    ) -> None:
        device_node = pathlib.Path(session.device)
        if not device_node.exists():
            raise MountError(
                f"{session.device} is missing — is the nbd kernel module loaded "
                "(modprobe nbd max_part=16) and /dev/nbd* exposed to the container?"
            )
        argv = engine.build_map_argv(
            self._config().runner.map_command,
            full_data,
            session.device,
            until=session.point,
            backup_dir=backup_dir,
            uuid=session.uuid,
        )
        # virtnbdmap stays running for the mount's lifetime (it holds the nbdkit
        # server backing the device); we keep the handle and kill it on close.
        session.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self._await_device_ready(session)
        session.mount_root.mkdir(parents=True, exist_ok=True)
        for dev, fstype in await self._scan_partitions(session.device):
            name = pathlib.Path(dev).name
            mp = session.mount_root / name
            mp.mkdir(exist_ok=True)
            rc, out = await _run(["mount", "-o", "ro", dev, str(mp)])
            if rc != 0:
                logger.warning("mount %s: %s (%s) not mounted: %s",
                               session.id, dev, fstype, out.strip())
                mp.rmdir()
                continue
            session.filesystems.append(
                _Filesystem(device=dev, fstype=fstype, mountpoint=mp, name=name)
            )
        if not session.filesystems:
            raise MountError("no browsable filesystem found in the backup image")

    async def _await_device_ready(self, session: MountSession) -> None:
        """Wait until the mapped device reports a non-zero size (or the mapper dies)."""
        size_file = pathlib.Path(f"/sys/block/nbd{session.device_index}/size")
        deadline = time.monotonic() + _DEVICE_READY_TIMEOUT
        while time.monotonic() < deadline:
            if session.proc is not None and session.proc.returncode is not None:
                out = b""
                if session.proc.stdout is not None:
                    with contextlib.suppress(Exception):
                        out = await session.proc.stdout.read()
                raise MountError(
                    f"virtnbdmap exited early (rc={session.proc.returncode}): "
                    f"{out.decode(errors='replace').strip()}"
                )
            with contextlib.suppress(OSError, ValueError):
                if int(size_file.read_text().strip()) > 0:
                    return
            await asyncio.sleep(_DEVICE_POLL_INTERVAL)
        raise MountError(f"{session.device} did not become ready in time")

    async def _scan_partitions(self, device: str) -> list[tuple[str, str]]:
        """(devpath, fstype) for each mountable partition (or the whole disk)."""
        rc, out = await _run(["lsblk", "-J", "-o", "NAME,FSTYPE,TYPE", device])
        if rc != 0:
            raise MountError(f"could not read partitions of {device}: {out.strip()}")
        try:
            tree = json.loads(out)
        except json.JSONDecodeError as exc:
            raise MountError(f"unparsable lsblk output for {device}: {exc}")
        found: list[tuple[str, str]] = []

        def walk(node: dict[str, Any]) -> None:
            children = node.get("children") or []
            for child in children:
                walk(child)
            fstype = node.get("fstype") or ""
            # A disk with a partition table contributes only its partitions; a
            # whole-disk filesystem (no children) contributes itself.
            if not children and fstype not in _UNMOUNTABLE_FSTYPES:
                found.append((f"/dev/{node['name']}", fstype))

        for dev in tree.get("blockdevices", []):
            walk(dev)
        return found

    # ---- close / teardown --------------------------------------------------

    async def close(self, mount_id: str) -> None:
        async with self._lock:
            session = self._sessions.pop(mount_id, None)
            if session is None:
                raise MountNotFound(f"no such mount '{mount_id}'")
            await self._teardown(session)
            logger.info("mount %s: closed", mount_id)

    async def _teardown(self, session: MountSession) -> None:
        """Best-effort, idempotent reverse of open. Never raises."""
        for fs in session.filesystems:
            rc, out = await _run(["umount", "-l", str(fs.mountpoint)])
            if rc != 0:
                logger.warning("mount %s: umount %s failed: %s",
                               session.id, fs.mountpoint, out.strip())
        # Killing virtnbdmap releases its nbdkit server and the /dev/nbdN binding.
        if session.proc is not None and session.proc.returncode is None:
            session.proc.terminate()
            try:
                await asyncio.wait_for(session.proc.wait(), timeout=10)
            except (asyncio.TimeoutError, ProcessLookupError):
                with contextlib.suppress(ProcessLookupError):
                    session.proc.kill()
        # Belt-and-suspenders: ensure the device is disconnected even if the
        # mapper left it bound (qemu-nbd ships in the image and knows /dev/nbd*).
        if shutil.which("qemu-nbd"):
            await _run(["qemu-nbd", "-d", session.device])
        if session.mount_root.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(session.mount_root)

    # ---- device pool -------------------------------------------------------

    def _alloc_device(self) -> int:
        cfg = self._config().system
        used = {s.device_index for s in self._sessions.values()}
        for n in range(cfg.mount_nbd_first, cfg.mount_nbd_last + 1):
            if n not in used:
                return n
        raise MountConflict(
            "no free NBD device for a new mount; close an existing one first"
        )

    # ---- reaper ------------------------------------------------------------

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            timeout = self._config().system.mount_idle_timeout_seconds
            if timeout <= 0:
                continue
            now = time.monotonic()
            stale = [
                s for s in self._sessions.values() if now - s.last_used > timeout
            ]
            for session in stale:
                logger.info("mount %s: reaping idle session", session.id)
                with contextlib.suppress(Exception):
                    await self.close(session.id)
