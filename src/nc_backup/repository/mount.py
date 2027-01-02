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
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import os
import pathlib
import shutil
import signal
import stat
import time
import uuid as uuidlib
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from ..ceph import rbdmap
from ..config import AppConfig
from ..jobs import engine
from ..jobs.engine import ANSI_RE, PROGRESS_RE, iter_output, parse_log_record
from ..util import offer_drop_oldest, replay_then_follow
from ..util import utcnow_iso as _now
from . import catalog

logger = logging.getLogger(__name__)

# How often we poll for virtnbdmap's "Done mapping" signal / process exit while
# waiting for the device. The overall wait is bounded by the configurable
# system.mount_ready_timeout_seconds (0 = wait while the mapper stays alive).
_DEVICE_POLL_INTERVAL = 0.25
# virtnbdmap's log message once the device is usable ("Done mapping backup
# image to [/dev/nbdN]"). We wait for this record rather than guessing.
_MAP_DONE = "Done mapping backup image"
# Cap the retained per-session log so a chatty/looping mapper can't grow it unbounded.
_LOG_MAX = 1000
# nbdkit's TCP port base. Each mount uses _MAP_PORT_BASE + its device index, so
# concurrent mounts never collide on a port — and we skip the standard NBD port
# 10809 that virtnbdmap defaults to (a stray nbdkit there won't block new mounts).
_MAP_PORT_BASE = 10900
# After "Done mapping" the kernel/udev may not have published the partition table
# yet, so the first lsblk can come back empty. Retry briefly (nudging a re-read)
# before concluding there's nothing to mount.
_PARTITION_RETRIES = 12
_PARTITION_POLL = 0.5
# Bounded per-subscriber event buffer for the SSE stream (drop-oldest on overflow).
_SUBSCRIBER_BUFFER = 2048
# Terminal mount states: the map is over (nothing more streams).
_TERMINAL = ("ready", "failed", "closed")
# How many finished mounts to retain (in memory) so completed/failed/closed ones
# stay listed alongside active ones. Not persisted across a service restart.
_HISTORY_MAX = 100
# Filesystem types never worth mounting: no data to browse, or needing LVM/LUKS
# tooling that is out of scope. A BLANK fstype is deliberately absent — in a
# container lsblk's FSTYPE column is often empty (it reads an unpopulated udev db),
# so such a partition is still tried and mount(8) probes the superblock itself.
_UNMOUNTABLE_FSTYPES = frozenset(
    {"swap", "LVM2_member", "crypto_LUKS", "linux_raid_member"}
)


class MountError(Exception):
    """A mount operation failed (maps to 400/500 at the API)."""


class _StuckCommand(MountError):
    def __init__(self, command: str, proc: asyncio.subprocess.Process):
        self.proc = proc
        super().__init__(f"{command} did not exit after SIGKILL")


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
    device_index: int  # N in the /dev/nbdN we asked virtnbdmap for (-d)
    mount_root: pathlib.Path
    created_at: str
    status: str = "mapping"  # mapping | ready | failed
    error: str | None = None  # set when status == failed
    commands: list[dict[str, Any]] = field(
        default_factory=list
    )  # {phase, argv, started_at}
    log: list[str] = field(default_factory=list)  # captured virtnbdmap/mount output
    filesystems: list[_Filesystem] = field(default_factory=list)
    stuck_helper: asyncio.subprocess.Process | None = None
    released: bool = False  # resources freed → excluded from the device pool
    proc: asyncio.subprocess.Process | None = None  # the live virtnbdmap process
    drain_task: asyncio.Task[None] | None = None  # streams proc output into `log`
    open_task: asyncio.Task[None] | None = None  # the background map+mount task
    close_task: asyncio.Task[None] | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    progress: str | None = None  # latest tqdm redraw frame (overwritten, not kept)
    subscribers: set[asyncio.Queue[tuple[str, Any]]] = field(default_factory=set)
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
            "status": self.status,
            "error": self.error,
            "created_at": self.created_at,
            "roots": [
                {"name": fs.name, "fstype": fs.fstype} for fs in self.filesystems
            ],
        }

    def detail(self) -> dict[str, Any]:
        """Summary plus the executed commands and captured output (mount page)."""
        return {
            **self.summary(),
            "commands": list(self.commands),
            "log": list(self.log),
        }

    def job_row(self) -> dict[str, Any]:
        """A JobStore row for this mount (kind='mount') so it IS a first-class job:
        persisted from `open` through mapping → ready → closed/failed, listed in
        `/jobs`, and served by the generic job detail/log endpoints. `ended_at` is
        set only once terminal, so a live mount reads as ongoing like any job."""
        terminal = self.status in ("failed", "closed")
        return {
            "id": self.id,
            "uuid": self.uuid,
            "cluster": "",
            "hypervisor": None,
            "kind": "mount",
            "level": f"{self.disk} · {self.point or 'latest'}",
            "status": self.status,  # mapping | ready | failed | closed
            "created_at": self.created_at,
            "started_at": self.created_at,
            "ended_at": _now() if terminal else None,
            "exit_code": None,
            "error": self.error,
            "commands": list(self.commands),
        }


_TEARDOWN_TIMEOUT = 60.0
_KILL_WAIT_SECONDS = 10.0


async def _run(argv: list[str]) -> tuple[int, str]:
    """Run a command to completion, returning (returncode, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = await proc.communicate()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            await asyncio.wait_for(proc.communicate(), _KILL_WAIT_SECONDS)
        except TimeoutError:
            logger.error("%s pid %d still active after SIGKILL", argv[0], proc.pid)
            raise _StuckCommand(argv[0], proc) from None
        raise
    return proc.returncode or 0, out.decode(errors="replace")


async def tar_gz_stream(root: pathlib.Path, names: list[str]) -> AsyncIterator[bytes]:
    """Stream a gzip'd tar of `names` (each relative to `root`) for folder /
    multi-selection downloads. Uses `tar` so it streams without buffering the
    whole archive, and stores symlinks as links (never follows them out of the
    read-only mount). `names` are already resolved-and-contained by the caller;
    `--` guards against any leading-dash name being read as a flag."""
    proc = await asyncio.create_subprocess_exec(
        "tar",
        "-czf",
        "-",
        "-C",
        str(root),
        "--",
        *names,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        with contextlib.suppress(Exception):
            await proc.wait()


class MountManager:
    """Opens, tracks, browses and closes read-only backup mounts."""

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        jobs: Any,
        *,
        metrics: Callable[[], Any] | None = None,
        bus: Any = None,
    ) -> None:
        self._config = config_getter
        self._jobs = jobs  # JobManager — consulted so we never map a chain mid-write
        self._metrics = metrics  # () -> MetricsStore | None (lazy, may be disabled)
        self._bus = bus  # MetricsBus for live SSE, or None
        self._sessions: dict[str, MountSession] = {}
        # Finished mounts (closed/failed-then-reaped) kept so they stay listed;
        # bounded + in-memory (dropped on restart). Newest first (appendleft).
        self._history: deque[MountSession] = deque(maxlen=_HISTORY_MAX)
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
        results = await asyncio.gather(
            *(self.close(mid) for mid in list(self._sessions)), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.error("failed to close mount during shutdown: %s", result)

    # ---- reads -------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        """Active mounts plus recent finished ones (completed/failed/closed),
        newest first — so the Jobs page shows mount history, not just live ones."""
        everything = [*self._sessions.values(), *self._history]
        everything.sort(key=lambda s: s.created_at, reverse=True)
        return [s.summary() for s in everything]

    def detail(self, mount_id: str) -> dict[str, Any]:
        """Full record for the mount page: status/error + commands + output log."""
        return self._session_or_404(mount_id).detail()

    def _session_or_404(self, mount_id: str) -> MountSession:
        session = self._sessions.get(mount_id)
        if session is None:  # fall back to the finished-mount history
            session = next((h for h in self._history if h.id == mount_id), None)
        if session is None:
            raise MountNotFound(f"no such mount '{mount_id}'")
        return session

    def _log(self, session: MountSession, line: str) -> None:
        session.log.append(line)
        if len(session.log) > _LOG_MAX:
            del session.log[: len(session.log) - _LOG_MAX]

    async def _persist(self, session: MountSession) -> None:
        """Record a finished mount in the JobStore + write its captured output to
        the on-disk job log (best-effort). This is what makes a mount's log
        survive alongside backup/restore logs: the store row is served by
        `/jobs/{id}` and the log file by `/jobs/{id}/log` + the replay stream,
        so a closed/failed mount stays inspectable after it leaves memory or a
        restart. Kept off the mount's critical path — a persistence hiccup must
        never fail a mount."""
        with contextlib.suppress(Exception):
            await self._jobs.persist_row(session.job_row)
            await self._jobs.persist_log(
                session.uuid, session.id, "\n".join(session.log)
            )

    async def _record_metrics(self, session: MountSession) -> None:
        """Best-effort mount metrics on a state transition: per-VM last-mount
        read-model, plus a coarse open-duration summary (kind='mount') once ready.
        DB writes run off the loop; the SSE publish stays on it."""
        if self._metrics is None:
            return
        row = await asyncio.to_thread(self._write_mount_metrics, session)
        if row is not None and self._bus is not None:
            self._bus.publish("summary", row)

    def _write_mount_metrics(self, session: MountSession) -> dict[str, Any] | None:
        """Sync DB writes for `_record_metrics` (runs in a thread). Returns the
        summary row to publish on the `ready` transition, else None."""
        store = self._metrics() if self._metrics else None
        if store is None:
            return None
        try:
            now = _now()
            store.upsert_last_mount(
                {
                    "uuid": session.uuid,
                    "last_mount_at": now,
                    "last_mount_status": session.status,
                    "last_mount_job_id": session.id,
                }
            )
            if session.status != "ready":
                return None
            try:
                duration = (
                    datetime.datetime.fromisoformat(now)
                    - datetime.datetime.fromisoformat(session.created_at)
                ).total_seconds()
            except ValueError:
                duration = None
            row = {
                "job_id": session.id,
                "uuid": session.uuid,
                "ts": now,
                "kind": "mount",
                "duration_seconds": duration,
            }
            store.record_summary(row)
            return row
        except Exception:  # metrics must never affect a mount
            logger.exception("mount %s: metrics record failed", session.id)
            return None

    # ---- live event pub/sub (mirrors JobManager's output stream) ------------

    def _add_command(self, session: MountSession, argv: list[str]) -> None:
        """Record + broadcast a command, shaped like a job's."""
        entry = {
            "phase": "mount",
            "argv": engine.redact_argv(argv),
            "started_at": _now(),
        }
        self._publish(session, "command", entry)

    def _publish(self, session: MountSession, kind: str, data: Any) -> None:
        """Record + fan out a mount event: 'command' | 'line' | 'progress' | 'status'."""
        if kind == "line":
            self._log(session, data)
        elif kind == "command":
            session.commands.append(data)
        elif kind == "progress":
            session.progress = data  # overwrite — it's an in-place tqdm redraw
        for queue in list(session.subscribers):
            offer_drop_oldest(queue, (kind, data))

    async def stream(self, mount_id: str) -> AsyncIterator[tuple[str, Any]]:
        """Replay a mount's buffered commands/log/progress, then follow live.

        Mirrors JobManager.event_stream so the mount page streams exactly like a
        backup/restore job: 'command'/'line'/'progress' events, ending on the
        terminal 'status' (ready|failed).
        """
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        backlog: list[tuple[str, Any]] = [("command", c) for c in session.commands]
        backlog += [("line", line) for line in session.log]
        if session.progress is not None:
            backlog.append(("progress", session.progress))
        # aclosing: unsubscribe when the consumer stops, not at generator GC.
        async with contextlib.aclosing(
            replay_then_follow(
                backlog=backlog,
                status=session.status,
                terminal=_TERMINAL,
                subscribers=session.subscribers,
                maxsize=_SUBSCRIBER_BUFFER,
            )
        ) as events:
            async for event in events:
                yield event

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
        if not target.is_relative_to(root):
            raise MountError(f"path escapes the mount: {rel!r}")
        return target

    def ls(self, mount_id: str, rel: str) -> dict[str, Any]:
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        rel = rel.strip("/")
        root = session.mount_root.resolve()
        if not rel:
            # The mount root's entries ARE the mounted filesystems (one dir per
            # partition). List them from the session so browsing starts from a
            # known-good set of roots rather than a stat of the mount root.
            return {
                "path": "",
                "entries": [
                    {
                        "name": fs.name,
                        "type": "dir",
                        "size": None,
                        "modified": None,
                        "fstype": fs.fstype,
                    }
                    for fs in session.filesystems
                ],
            }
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
                if entry.is_symlink() and not entry.resolve().is_relative_to(root):
                    entries.append({"name": entry.name, "type": "other", "size": None})
                    continue
                try:
                    st = (
                        entry.stat()
                    )  # follows symlinks; out-of-root ones handled above
                    is_dir = stat.S_ISDIR(st.st_mode)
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

    def path_for_download(self, mount_id: str, rel: str) -> pathlib.Path:
        """The contained path to download — a file (streamed as-is) or a directory
        (streamed as a .tar.gz, see `tar_gz_stream`). Raises if it escapes/absent."""
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        target = self._resolve_within(session, rel)
        if not target.exists():
            raise MountNotFound(f"no such path: {rel!r}")
        return target

    def archive_targets(
        self, mount_id: str, rels: list[str]
    ) -> tuple[pathlib.Path, list[str]]:
        """Resolve each `rels` entry within the mount and return
        `(mount_root, [name relative to root])` for a combined .tar.gz download.

        Every path runs through the same containment guard as browsing, so a
        selection can never reach outside the read-only mount. Names are returned
        relative to the resolved root (no `..`), safe to hand to `tar -C root`.
        A duplicate or nested selection is fine — tar just archives each once.
        Raises if the list is empty or any path is absent/escapes.
        """
        if not rels:
            raise MountError("no path selected")
        session = self._session_or_404(mount_id)
        session.last_used = time.monotonic()
        root = session.mount_root.resolve()
        names: list[str] = []
        for rel in rels:
            target = self._resolve_within(session, rel)
            if not target.exists():
                raise MountNotFound(f"no such path: {rel!r}")
            names.append(str(target.relative_to(root)))
        return root, names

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

        disks = catalog.chain_disks(p.name for p in chain_dir.iterdir())
        if not disks:
            raise MountNotFound(f"chain {rotation}/{chain} contains no disks")
        disk = disk or disks[0]
        if disk not in disks:
            raise MountNotFound(f"no disk '{disk}' in chain (have: {', '.join(disks)})")

        if point is not None and not catalog.is_restore_point(
            backup_dir, uuid, rotation, chain, point
        ):
            raise MountError(f"unknown restore point {point!r} for this chain")

        files = catalog.chain_data_files(backup_dir, uuid, rotation, chain, disk)
        if not files:
            raise MountNotFound(f"no base image for disk '{disk}' in chain")
        base = files[0]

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
                mount_root=self._config().config.system.mount_dir / mount_id,
                created_at=_now(),
            )
            self._sessions[session.id] = session

        # Record it as a job row straight away (status "mapping"), so a mount is a
        # first-class job in `/jobs` from the moment it starts — not only once it
        # finishes. Re-persisted on each transition below.
        try:
            await self._persist(session)
        except asyncio.CancelledError:
            await self.close(session.id)
            raise
        if session.close_task is not None:
            return session.summary()

        # Map + mount runs in the background since replaying increments takes a
        # while; the caller gets the mount id immediately and follows the live
        # stream, the same shape as submitting a job. The terminal state is
        # published on that stream when it finishes.
        session.open_task = asyncio.create_task(
            self._run_open(session, backup_dir, base),
            name=f"mount-open-{mount_id}",
        )
        return session.summary()

    async def _run_open(
        self,
        session: MountSession,
        backup_dir: pathlib.Path,
        base: pathlib.Path,
    ) -> None:
        try:
            await self._map_and_mount(session, backup_dir, base)
            session.status = "ready"
            logger.info(
                "mount %s: opened %s %s/%s disk=%s point=%s on %s (%d fs)",
                session.id,
                session.uuid,
                session.rotation,
                session.chain,
                session.disk,
                session.point or "latest",
                session.device,
                len(session.filesystems),
            )
            self._publish(session, "status", "ready")
            await self._persist(session)  # refresh the job row: mapping → ready
            await self._record_metrics(session)
        except asyncio.CancelledError:
            raise  # closed mid-map; close() handles teardown
        except Exception as exc:
            session.status = "failed"
            session.error = str(exc)
            if isinstance(exc, _StuckCommand):
                session.stuck_helper = exc.proc
            try:
                await self._teardown(session)
            except (MountError, OSError) as cleanup:
                if isinstance(cleanup, _StuckCommand):
                    session.stuck_helper = cleanup.proc
                session.error = f"{exc} (teardown failed: {cleanup})"
            logger.warning("mount %s: open failed: %s", session.id, exc)
            self._publish(session, "status", "failed")
            await self._persist(session)  # durable history in /jobs
            await self._record_metrics(session)

    async def _map_and_mount(
        self,
        session: MountSession,
        backup_dir: pathlib.Path,
        base: pathlib.Path,
    ) -> None:
        requested = pathlib.Path(f"/dev/nbd{session.device_index}")
        if not requested.exists():
            raise MountError(
                f"{requested} is missing — is the nbd kernel module loaded "
                "(modprobe nbd max_part=16) and /dev/nbd* exposed to the container?"
            )
        port = _MAP_PORT_BASE + session.device_index
        # Both mappers find the disk's files themselves, up to the point. The
        # base is mapped by its file alone: nothing of a later backup is read.
        source, found = base.parent, {"disk": session.disk, "until": session.point}
        if session.point is not None and session.point.endswith(".0"):
            source, found = base, {}
        if catalog.chain_engine(base.parent) == "rbd":
            argv = rbdmap.argv(source, str(requested), port, **found)
        else:
            argv = engine.build_map_argv(
                self._config().config.runner.map_command,
                source,
                str(requested),
                **found,
                listen_port=port,
                backup_dir=backup_dir,
                uuid=session.uuid,
            )
        self._add_command(session, argv)
        # virtnbdmap runs for the mount's lifetime (it holds the nbdkit server
        # backing the device), so keep the handle and kill it on close while a drain
        # task streams its output. start_new_session puts virtnbdmap AND its nbdkit
        # child in their own process group, so teardown kills the group and never
        # orphans nbdkit — an orphan would keep its port and /dev/nbd binding.
        session.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        session.drain_task = asyncio.create_task(
            self._drain(session), name=f"mount-drain-{session.id}"
        )
        await self._await_ready(session)
        session.mount_root.mkdir(parents=True, exist_ok=True)
        for dev, fstype in await self._scan_partitions_settled(session):
            name = pathlib.Path(dev).name
            mp = session.mount_root / name
            mp.mkdir(exist_ok=True)
            mounted = False
            # Plain read-only first; then ro,norecovery for a journaled fs that was
            # left dirty (mount -o ro alone refuses to replay the journal). mount(8)
            # auto-detects the type, so a blank lsblk fstype is fine.
            for opts in ("ro", "ro,norecovery"):
                argv = ["mount", "-o", opts, dev, str(mp)]
                self._add_command(session, argv)
                try:
                    rc, out = await _run(argv)
                except asyncio.CancelledError, MountError:
                    # The kernel may have attached it before the helper stopped.
                    session.filesystems.append(_Filesystem(dev, fstype, mp, name))
                    raise
                if rc == 0:
                    mounted = True
                    break
                self._publish(
                    session,
                    "line",
                    f"mount {dev} ({fstype or 'auto'}) -o {opts} failed: {out.strip()}",
                )
            if not mounted:
                mp.rmdir()
                continue
            session.filesystems.append(
                _Filesystem(device=dev, fstype=fstype, mountpoint=mp, name=name)
            )
        if not session.filesystems:
            raise MountError("no browsable filesystem found in the backup image")

    async def _drain(self, session: MountSession) -> None:
        """Stream the mapper's output live: commit its log records (and any plain
        text) to the log, forward tqdm redraws as 'progress', and note when it
        reports the device mapped — reusing the job output parser so a mount's
        progress bar streams exactly like a backup's."""
        stream = session.proc.stdout if session.proc is not None else None
        if stream is None:
            return
        with contextlib.suppress(Exception):  # ends when the process stdout closes
            async for text, term in iter_output(stream):
                clean = ANSI_RE.sub("", text)
                record = parse_log_record(clean)
                if record is None:
                    kind = (
                        "progress"
                        if term == "\r" or PROGRESS_RE.search(clean)
                        else "line"
                    )
                    self._publish(session, kind, clean)
                    continue
                for line in record.text.splitlines():
                    self._publish(session, "line", line)
                if record.message.startswith(_MAP_DONE):
                    session.ready_event.set()

    async def _await_ready(self, session: MountSession) -> None:
        """Wait for virtnbdmap to report the mapped device (or die / time out).

        Bounded by system.mount_ready_timeout_seconds; 0 waits indefinitely, so a
        large VM whose mapper takes minutes to write its block map isn't cut off
        (a dead mapper still fails immediately — we check its exit each poll).
        On failure the raised message carries the tail of the captured output so
        the cause (nbdkit error, wrong/absent device, bad flag) is visible without
        digging — and the full log is kept on the session for the mount page.
        """
        timeout = self._config().config.system.mount_ready_timeout_seconds
        deadline = time.monotonic() + timeout if timeout > 0 else None
        while deadline is None or time.monotonic() < deadline:
            if session.ready_event.is_set():
                return
            if session.proc is not None and session.proc.returncode is not None:
                raise MountError(
                    self._fail(
                        session, f"the mapper exited (rc={session.proc.returncode})"
                    )
                )
            await asyncio.sleep(_DEVICE_POLL_INTERVAL)
        raise MountError(
            self._fail(
                session,
                f"/dev/nbd{session.device_index} did not become ready within "
                f"{timeout:g}s (raise system.mount_ready_timeout_seconds for very "
                "large disks)",
            )
        )

    @staticmethod
    def _fail(session: MountSession, headline: str) -> str:
        tail = "\n".join(session.log[-20:]).strip()
        return f"{headline}\n{tail}" if tail else headline

    async def _scan_partitions_settled(
        self, session: MountSession
    ) -> list[tuple[str, str]]:
        """Scan for mountable filesystems, retrying while the partition table
        settles. Right after "Done mapping" the kernel/udev may not have published
        the partitions yet, so the first lsblk can be empty; we retry (nudging a
        partition re-read once) instead of wrongly reporting nothing to mount.
        The whole disk with no known filesystem is such an early view too, so it
        is tried only once the wait is over."""
        device = session.device
        self._add_command(session, ["lsblk", "-J", "-o", "NAME,FSTYPE,TYPE", device])
        last_seen = "none"
        candidates: list[tuple[str, str]] = []
        for attempt in range(_PARTITION_RETRIES):
            if attempt == 1 and shutil.which("blockdev"):
                # Nudge the kernel to (re)read the partition table on the mapped dev.
                await _run(["blockdev", "--rereadpt", device])
            candidates, seen = await self._scan_partitions(device)
            last_seen = ", ".join(seen) or "none"
            if candidates and candidates != [(device, "")]:
                self._publish(session, "line", f"partitions: {last_seen}")
                return candidates
            if attempt == 0:
                self._publish(
                    session, "line", f"waiting for partitions on {device} to appear…"
                )
            await asyncio.sleep(_PARTITION_POLL)
        if candidates:  # the bare disk: mount(8) probes it for a filesystem
            self._publish(session, "line", f"partitions: {last_seen}")
            return candidates
        # Nothing mountable — surface exactly what lsblk saw so the cause is clear
        # (e.g. only the whole disk with no partitions → the nbd module was loaded
        # without `max_part`; or partitions present but only swap/LVM).
        self._publish(session, "line", f"lsblk saw: {last_seen}")
        return []

    async def _scan_partitions(
        self, device: str
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Return (mountable candidates, human description of every leaf lsblk saw).

        Candidates are leaf block devices (partitions, or the whole disk when it
        has no partition table) whose fstype isn't a known-unmountable one; a blank
        fstype still counts (see `_UNMOUNTABLE_FSTYPES`). mount(8) probes the actual
        type at mount time, so we don't depend on lsblk knowing it.
        """
        rc, out = await _run(["lsblk", "-J", "-o", "NAME,FSTYPE,TYPE", device])
        if rc != 0:
            raise MountError(f"could not read partitions of {device}: {out.strip()}")
        try:
            tree = json.loads(out)
        except json.JSONDecodeError as exc:
            raise MountError(f"unparsable lsblk output for {device}: {exc}")
        candidates: list[tuple[str, str]] = []
        seen: list[str] = []

        def walk(node: dict[str, Any]) -> None:
            children = node.get("children") or []
            for child in children:
                walk(child)
            if children:  # a disk/holder with children contributes its leaves only
                return
            name = node["name"]
            fstype = node.get("fstype") or ""
            ntype = node.get("type") or "?"
            seen.append(f"/dev/{name}[{fstype or 'no-fs'},{ntype}]")
            if fstype not in _UNMOUNTABLE_FSTYPES:
                candidates.append((f"/dev/{name}", fstype))

        for dev in tree.get("blockdevices", []):
            walk(dev)
        return candidates, seen

    # ---- close / teardown --------------------------------------------------

    async def close(self, mount_id: str) -> None:
        async with self._lock:
            session = self._session_or_404(mount_id)
            if session.close_task is None:
                session.close_task = asyncio.create_task(self._close(session))
        await asyncio.shield(session.close_task)

    async def _close(self, session: MountSession) -> None:
        mount_id = session.id
        # Cancel an in-flight open (mapping/mounting) before tearing down, so its
        # background task can't keep touching the session we're freeing.
        if session.open_task is not None and not session.open_task.done():
            if session.status != "failed":  # failure already owns teardown
                session.open_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await session.open_task
        try:
            await self._teardown(session)
        except (MountError, OSError) as exc:
            if isinstance(exc, _StuckCommand):
                session.stuck_helper = exc.proc
            session.error = str(exc) or "mount teardown timed out"
            session.status = "failed"
            self._publish(session, "status", session.status)
            await self._persist(session)
            session.close_task = None  # retryable, still owns the device
            raise MountError(session.error) from exc
        async with self._lock:
            self._sessions.pop(mount_id)
            self._history.appendleft(session)
        # Finalize the retired session's status now that its device is freed.
        session.status = "failed" if session.error else "closed"
        self._publish(session, "status", session.status)  # end any live stream
        await self._persist(session)  # durable history in /jobs
        await self._record_metrics(session)
        logger.info("mount %s: %s", mount_id, session.status)

    @staticmethod
    def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
        """Signal the process's whole group (virtnbdmap + nbdkit); best-effort."""
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)

    async def _teardown(self, session: MountSession) -> None:
        """Release resources once. A stuck mapper keeps its device reserved.

        Frees the mounts, mapper and device but leaves the record in `_sessions`
        (so a failed session's log stays viewable); `close`/`stop`/the reaper drop
        the record. Marks the session `released` so its device leaves the pool.
        """
        if session.released:
            return
        if session.stuck_helper is not None and session.stuck_helper.returncode is None:
            raise MountError(f"helper for {session.device} is still running")
        for fs in session.filesystems:
            rc, out = await asyncio.wait_for(
                _run(["umount", "-l", str(fs.mountpoint)]), _TEARDOWN_TIMEOUT
            )
            if rc != 0:
                logger.warning(
                    "mount %s: umount %s failed: %s",
                    session.id,
                    fs.mountpoint,
                    out.strip(),
                )
        # Kill virtnbdmap AND its nbdkit child (same process group, see open) so no
        # nbdkit is orphaned holding a port or the /dev/nbdN binding.
        if session.proc is not None and session.proc.returncode is None:
            self._signal_group(session.proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(session.proc.wait(), timeout=_KILL_WAIT_SECONDS)
            except asyncio.TimeoutError:
                self._signal_group(session.proc, signal.SIGKILL)
                try:
                    await asyncio.wait_for(session.proc.wait(), _KILL_WAIT_SECONDS)
                except TimeoutError:
                    raise MountError(
                        f"mapper for {session.device} did not exit after SIGKILL"
                    ) from None
        if session.drain_task is not None:
            session.drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await session.drain_task
        # Belt-and-suspenders: ensure the device is disconnected even if the
        # mapper left it bound (qemu-nbd ships in the image and knows /dev/nbd*).
        if session.proc is not None and shutil.which("qemu-nbd"):
            await asyncio.wait_for(
                _run(["qemu-nbd", "-d", session.device]), _TEARDOWN_TIMEOUT
            )
        if session.mount_root.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(session.mount_root)
        session.filesystems = []
        session.released = True

    # ---- device pool -------------------------------------------------------

    def _alloc_device(self) -> int:
        cfg = self._config().config.system
        # A released (torn-down) session no longer holds its device, so exclude it.
        used = {s.device_index for s in self._sessions.values() if not s.released}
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
            timeout = self._config().config.system.mount_idle_timeout_seconds
            if timeout <= 0:
                continue
            now = time.monotonic()
            stale = [s for s in self._sessions.values() if now - s.last_used > timeout]
            for session in stale:
                logger.info("mount %s: reaping idle session", session.id)
                with contextlib.suppress(Exception):
                    await self.close(session.id)
