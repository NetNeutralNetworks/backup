"""What `JobManager` hands out one at a time, as a mixin: the per-VM lock, NBD
ports, and the slots per hypervisor and per repository."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from typing import Any, TextIO

from .engine import (
    with_nbd_port,
)
from .errors import JobConflict, JobError, VmReservation
from .job import Job
from .slots import Slots

logger = logging.getLogger(__name__)

# How long to wait for the connect probe that tests whether a candidate NBD port
# already has a listener on the hypervisor. Short: it's a LAN round-trip, and a
# port that neither accepts nor refuses is treated as free (see _nbd_port_free).
_NBD_PROBE_TIMEOUT = 2.0


class JobGatesMixin:
    """`JobManager`'s locks, ports and slots. Not usable on its own."""

    def is_active(self, uuid: str) -> bool:
        """Whether a job (backup or restore) is currently running for the VM."""
        return uuid in self._active

    def _claim_vm(self, uuid: str, owner: str | VmReservation) -> None:
        with self._active_lock:
            if self.is_active(uuid):
                raise JobConflict(uuid, self._active.get(uuid, VmReservation.PENDING))
            self._active[uuid] = owner

    def _release_vm(self, uuid: str) -> str | None:
        with self._active_lock:
            owner = self._active.pop(uuid, None)
            return owner if isinstance(owner, str) else None

    @contextlib.contextmanager
    def catalog_write(self, uuid: str):
        self._claim_vm(uuid, VmReservation.CATALOG)
        try:
            yield
        finally:
            self._release_vm(uuid)

    def _nbd_port_range(self) -> range:
        system = self._config().config.system
        return range(system.nbd_port_first, system.nbd_port_last + 1)

    def _alloc_port(self) -> int:
        """Reserve a port from the configured range, avoiding this process's own.

        Cheap and synchronous — used at submit time, where a port is only a
        reservation. Whether anything else already listens on it is settled just
        before launch (`_rebind_nbd_port`), because a job can sit queued for
        hours between the two.
        """
        ports = self._nbd_port_range()
        for port in ports:
            if port not in self._used_ports:
                self._used_ports.add(port)
                return port
        raise JobError(
            f"no free NBD port in {ports.start}-{ports.stop - 1}: all are in use by "
            "running jobs; widen system.nbd_port_first/nbd_port_last"
        )

    @staticmethod
    async def _nbd_port_free(host: str, port: int) -> bool:
        """True if nothing accepts a connection on the hypervisor's `host:port`.

        The NBD data channel is opened by qemu ON THE HYPERVISOR, so a local bind
        test would prove nothing — a connect probe is the only real check.
        Anything other than a completed connect counts as free: a refused connect
        genuinely is, and a filtered port is indistinguishable from a free one, so
        assuming "busy" would walk the whole range and fail with a misleading
        reason instead of letting the run report the actual problem.
        """
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), _NBD_PROBE_TIMEOUT
            )
        except OSError, asyncio.TimeoutError:
            return True
        writer.close()
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), _NBD_PROBE_TIMEOUT)
        return False

    async def _reserve_free_port(self, host: str) -> int:
        """Reserve a port that neither this process nor the hypervisor is using."""
        ports = self._nbd_port_range()
        for port in ports:
            if port in self._used_ports:
                continue
            # Claim before awaiting the probe: two allocators running
            # concurrently must never settle on the same candidate.
            self._used_ports.add(port)
            reserved = False
            try:
                reserved = await self._nbd_port_free(host, port)
                if reserved:
                    return port
            finally:
                if not reserved:
                    self._used_ports.discard(port)
        raise JobError(
            f"no free NBD port in {ports.start}-{ports.stop - 1}: every port is "
            f"either held by a running job or already listening on {host} (look for "
            "a stranded qemu-nbd), or widen system.nbd_port_first/nbd_port_last"
        )

    async def _rebind_nbd_port(
        self,
        job: Job,
        argvs: list[list[str]],
        nbd_host: str | None,
        log_file: TextIO | None,
    ) -> list[list[str]]:
        """Move the job to a free NBD port if its own is taken on the hypervisor.

        Called with the worker slot held, immediately before launch — the port was
        reserved at submit time and a queued job's reservation says nothing about
        what the hypervisor is doing now (a stranded export, an unrelated
        listener, or a port this process handed out before a restart).
        """
        if not nbd_host or job.nbd_port is None:
            return argvs  # local (unix-socket) phase: no TCP port to contend for
        if await self._nbd_port_free(nbd_host, job.nbd_port):
            return argvs
        stale = job.nbd_port
        port = await self._reserve_free_port(nbd_host)
        self._used_ports.discard(stale)
        job.nbd_port = port
        logger.info(
            "job %s: nbd port %d busy on %s; using %d", job.id, stale, nbd_host, port
        )
        self._say(
            job,
            log_file,
            f"[nc-backup] NBD port {stale} in use on {nbd_host}; using {port}",
        )
        return [with_nbd_port(argv, port) for argv in argvs]

    def _max_per_hypervisor(self, hv_name: str) -> int:
        """Effective concurrent-backup cap for a hypervisor (per-hv override wins)."""
        cfg = self._config()
        for cluster in cfg.clusters:
            for hv in cluster.hypervisors:
                if hv.name == hv_name and hv.max_concurrent_backups is not None:
                    return hv.max_concurrent_backups
        return cfg.config.system.max_concurrent_backups_per_hypervisor

    def _max_per_repository(self, name: str) -> int:
        repo = self._config().repositories.repository_by_name(name)
        return repo.max_concurrent if repo is not None else 4

    def _hv_gate(self, job: Job) -> "contextlib.AbstractAsyncContextManager[Any]":
        """Per-hypervisor concurrent-backup gate (a no-op for non-backups).

        Acquired *outside* the global worker gate so a backup queued on a full
        hypervisor waits without holding a worker slot (which would starve
        other hypervisors). Excess backups queue (status stays `queued`).
        """
        if job.kind != "backup" or job.hypervisor is None:
            return contextlib.nullcontext()
        return self._hv_sems.setdefault(
            job.hypervisor,
            Slots(functools.partial(self._max_per_hypervisor, job.hypervisor)),
        )

    def _repo_gate(self, job: Job) -> "contextlib.AbstractAsyncContextManager[Any]":
        """Per-repository concurrent-backup gate (a no-op for non-backups).

        Caps simultaneous backups WRITING to one repository at its
        `max_concurrent` (default 4); excess queue. Acquired before the global
        worker gate (same rationale as `_hv_gate`).
        """
        if job.kind != "backup" or job.repository is None:
            return contextlib.nullcontext()
        return self._repo_sems.setdefault(
            job.repository,
            Slots(functools.partial(self._max_per_repository, job.repository)),
        )

    def limits_changed(self) -> None:
        """Let waiting jobs in under limits that were raised. From any thread."""

        def wake() -> None:
            for gate in (self._sem, *self._hv_sems.values(), *self._repo_sems.values()):
                gate.wake()

        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(wake)
