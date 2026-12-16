"""The VMs each virtual infrastructure last reported, held in memory.

Read only on demand (a cold read or a refresh), like hypervisor discovery, and
display-only: a backup never routes on it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import AppConfig, VirtualInfrastructure
from ..util import utcnow_iso
from . import cloudstack

logger = logging.getLogger(__name__)

# A failed read is retried on the next read after this long.
_RETRY_SECONDS = 60


@dataclass(frozen=True)
class Snapshot:
    server: str
    vms: list[cloudstack.CloudStackVm] = field(default_factory=list)
    as_of: str | None = None  # last successful read
    error: str | None = None  # why the last read failed
    config: VirtualInfrastructure | None = None  # what it was read with
    read_at: float = field(default_factory=time.monotonic)

    def current(self, server: VirtualInfrastructure) -> bool:
        if self.config != server:  # settings changed: read afresh
            return False
        return self.error is None or time.monotonic() - self.read_at < _RETRY_SECONDS


class VirtualInfrastructureCache:
    def __init__(self, config_getter: Callable[[], AppConfig]) -> None:
        self._config = config_getter
        self._entries: dict[str, Snapshot] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(
        self, server: VirtualInfrastructure, *, refresh: bool = False
    ) -> Snapshot:
        lock = self._locks.setdefault(server.name, asyncio.Lock())
        async with lock:
            cached = self._entries.get(server.name)
            if cached is not None and cached.current(server) and not refresh:
                return cached
            snap = await self._read(server, cached)
            self._entries[server.name] = snap
            return snap

    async def all(self, *, refresh: bool = False) -> list[Snapshot]:
        servers = self._config().virtual_infrastructure
        names = {s.name for s in servers}
        for gone in self._entries.keys() - names:
            self._entries.pop(gone, None)
        return list(
            await asyncio.gather(*(self.get(s, refresh=refresh) for s in servers))
        )

    async def _read(
        self, server: VirtualInfrastructure, cached: Snapshot | None
    ) -> Snapshot:
        timeout = self._config().config.runner.discovery_timeout
        try:
            vms = await cloudstack.list_vms(server, timeout=timeout)
        except cloudstack.CloudStackError as exc:
            logger.warning("cloudstack: reading '%s' failed: %s", server.name, exc)
            kept = cached if cached is not None and cached.config == server else None
            return Snapshot(
                server=server.name,
                vms=kept.vms if kept else [],
                as_of=kept.as_of if kept else None,
                error=str(exc),
                config=server,
            )
        return Snapshot(server=server.name, vms=vms, as_of=utcnow_iso(), config=server)
