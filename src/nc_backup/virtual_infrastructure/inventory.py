"""What each virtual infrastructure last reported, and what is backed up.

`VirtualInfrastructureCache` holds each CloudStack server's last read.
`Inventory` joins it, and the domains of the KVM clusters that need them, with
the config: `effective()` is the config with every cluster's hosts and
protected VMs filled in, which is what jobs and schedules run on.

A backup never routes on what was seen here: it locates its VM live.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace

from pydantic import ValidationError

from .. import protection
from ..config import (
    AppConfig,
    Cluster,
    Hypervisor,
    VirtualInfrastructure,
    Vm,
    qemu_ssh_dir,
    qemu_tls_dir,
    state_dir,
)
from ..hypervisor import discovery, hostkeys
from ..protection import Candidate, Resolved
from ..util import utcnow_iso
from . import cloudstack

logger = logging.getLogger(__name__)

# A failed read is retried on the next read after this long.
_RETRY_SECONDS = 60


@dataclass(frozen=True)
class Snapshot:
    server: str
    vms: list[cloudstack.CloudStackVm] = field(default_factory=list)
    hosts: list[cloudstack.CloudStackHost] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    system: list[str] = field(default_factory=list)
    pools: list[cloudstack.CloudStackPool] = field(default_factory=list)
    as_of: str | None = None  # last successful read
    error: str | None = None  # why the last read failed
    config: VirtualInfrastructure | None = None  # what it was read with
    read_at: float = field(default_factory=time.monotonic)

    @property
    def domains(self) -> set[str]:
        """The libvirt domains it runs, by UUID."""
        return {vm.id for vm in self.vms} | set(self.system)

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
        def current() -> Snapshot | None:
            cached = self._entries.get(server.name)
            return cached if cached is not None and cached.current(server) else None

        # Not behind the lock: a read under way does not hold up the last one.
        if not refresh and (snap := current()) is not None:
            return snap
        lock = self._locks.setdefault(server.name, asyncio.Lock())
        async with lock:
            if not refresh and (snap := current()) is not None:
                return snap
            snap = await self._read(server, self._entries.get(server.name))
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
            found = await cloudstack.read(server, timeout=timeout)
        except cloudstack.CloudStackError as exc:
            logger.warning("cloudstack: reading '%s' failed: %s", server.name, exc)
            kept = cached if cached is not None and cached.config == server else None
            return replace(
                kept or Snapshot(server=server.name),
                error=str(exc),
                config=server,
                read_at=time.monotonic(),
            )
        return Snapshot(
            server=server.name,
            vms=found.vms,
            hosts=found.hosts,
            zones=found.zones,
            system=found.system,
            pools=found.pools,
            as_of=utcnow_iso(),
            config=server,
        )


# CloudStack's pool types of each kind, as the type of their libvirt pool.
_POOL_TYPES = {
    "rbd": {"RBD": "rbd"},
    "file": {
        "NetworkFilesystem": "netfs",
        "Filesystem": "dir",
        "SharedMountPoint": "dir",
    },
}


def host_pools(
    snap: Snapshot, zone: str, host: str, kind: str
) -> list[discovery.StoragePool]:
    """The storage pools of `kind` CloudStack gives a zone's host: its zone's,
    its cluster's and its own. `path` is as CloudStack lists it."""
    on = next((h for h in snap.hosts if h.zone == zone and h.name == host), None)

    def reaches(pool: cloudstack.CloudStackPool) -> bool:
        if on is None or pool.zone != zone:
            return False
        if pool.scope == "ZONE":
            return True
        if pool.scope == "CLUSTER":
            return pool.cluster is not None and pool.cluster == on.cluster
        return (
            pool.scope == "HOST" and pool.address is not None and pool.address == on.ip
        )

    return [
        discovery.StoragePool(
            name=pool.id,
            type=_POOL_TYPES[kind][pool.type],
            path=pool.path.lstrip("/") if kind == "rbd" else pool.path,
            active=pool.state == "Up",
            capacity_bytes=pool.total_bytes,
            available_bytes=max(pool.total_bytes - pool.used_bytes, 0),
            title=pool.name,
        )
        for pool in snap.pools
        if pool.type in _POOL_TYPES[kind] and pool.path and reaches(pool)
    ]


@dataclass(frozen=True)
class Seen:
    """What the last read of a cluster found."""

    source: str  # what was read: `_source(cluster)`
    vms: tuple[Candidate, ...] = ()
    hosts: tuple[cloudstack.CloudStackHost, ...] = ()  # a CloudStack zone's
    as_of: str | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Host:
    """A CloudStack host and the hypervisor entry it is reached with."""

    host: cloudstack.CloudStackHost
    hypervisor: Hypervisor | None
    error: str | None = None  # why it can't be reached as CloudStack names it


def _source(cluster: Cluster) -> str:
    zone = cluster.cloudstack
    return "kvm" if zone is None else f"cloudstack/{zone.server}/{zone.zone}"


def zone_hosts(cluster: Cluster, seen: Seen | None) -> list[Host]:
    out = []
    for host in seen.hosts if seen and cluster.cloudstack else ():
        try:
            out.append(Host(host, cluster.cloudstack.hypervisor(host.name, host.ip)))
        except ValidationError as exc:  # not a name to hand to ssh or virsh
            out.append(Host(host, None, exc.errors()[0]["msg"]))
        except ValueError as exc:
            out.append(Host(host, None, str(exc)))
    return out


def _protected(
    cfg: AppConfig, seen: Callable[[Cluster], Seen | None]
) -> dict[str, list[Vm]]:
    """Each cluster's protected VMs with their effective settings, by name."""
    # A VM picked by hand in one cluster is not also a rule's in another.
    taken = {vm.uuid for c in cfg.clusters for vm in c.vms}
    out = {}
    for cluster in cfg.clusters:
        read = seen(cluster)
        vms = []
        for item in protection.resolve(cluster, read.vms if read else ()):
            if item.vm is None or (not item.listed and item.vm.uuid in taken):
                continue
            taken.add(item.vm.uuid)
            vms.append(item.vm)
        out[cluster.name] = vms
    return out


class Inventory:
    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        infrastructure: VirtualInfrastructureCache,
    ) -> None:
        self._config = config_getter
        self._infrastructure = infrastructure
        self._seen: dict[str, Seen] | None = None  # by cluster; None: not loaded
        self._lock = threading.Lock()
        self._built: tuple[AppConfig, AppConfig] | None = None  # (from, effective)
        self._refreshing = asyncio.Lock()
        self._on_change: Callable[[], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None

    # -- what was seen ------------------------------------------------------

    def _load(self) -> dict[str, Seen]:
        """The last reads, kept across a restart so schedules resume at once."""
        if self._seen is None:
            self._seen = {}
            try:
                stored = json.loads((state_dir() / "inventory.json").read_text())
                for name, item in stored.items():
                    self._seen[name] = Seen(
                        source=item["source"],
                        vms=tuple(Candidate(**vm) for vm in item["vms"]),
                        hosts=tuple(
                            cloudstack.CloudStackHost.model_validate(h)
                            for h in item["hosts"]
                        ),
                        as_of=item["as_of"],
                    )
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.warning("inventory: ignoring the saved inventory: %s", exc)
                self._seen = {}
        return self._seen

    def _save(self) -> None:
        data = {
            name: {
                "source": seen.source,
                "vms": [asdict(vm) for vm in seen.vms],
                "hosts": [h.model_dump() for h in seen.hosts],
                "as_of": seen.as_of,
            }
            for name, seen in self._load().items()
        }
        path = state_dir() / "inventory.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(path)
        except OSError as exc:
            logger.warning("inventory: could not save to %s: %s", path, exc)

    def seen(self, cluster: Cluster) -> Seen | None:
        """The cluster's last read, unless it was of something else."""
        with self._lock:
            seen = self._load().get(cluster.name)
        return seen if seen is not None and seen.source == _source(cluster) else None

    def stopped(self, cluster: Cluster, uuid: str) -> bool:
        """Whether CloudStack last reported the VM stopped."""
        seen = self.seen(cluster) if cluster.cloudstack is not None else None
        return any(
            vm.uuid == uuid and vm.state == "Stopped"
            for vm in (seen.vms if seen else ())
        )

    # -- what is backed up --------------------------------------------------

    def resolved(self, cluster: Cluster) -> list[Resolved]:
        seen = self.seen(cluster)
        return protection.resolve(cluster, seen.vms if seen else ())

    def effective(self) -> AppConfig:
        """The config as it is backed up: each cluster with the hypervisors it
        is reached on and every protected VM with its effective settings."""
        cfg = self._config()
        built = self._built
        if built is not None and built[0] is cfg:
            return built[1]
        protected = _protected(cfg, self.seen)
        clusters = []
        for cluster in cfg.clusters:
            update: dict[str, object] = {"vms": protected[cluster.name]}
            if cluster.cloudstack is not None:
                hosts = zone_hosts(cluster, self.seen(cluster))
                update["hypervisors"] = [h.hypervisor for h in hosts if h.hypervisor]
            clusters.append(cluster.model_copy(update=update))
        effective = cfg.model_copy(update={"clusters": clusters})
        self._built = (cfg, effective)
        return effective

    def unprotected_by(self, new: AppConfig) -> list[tuple[Cluster, Vm]]:
        """The VMs backed up now and not under `new`, each with its cluster as
        it is reached now. Both configs are read against the same last reads,
        `new` whatever their source: a zone that changed, or was never read,
        takes no VM's protection by itself."""
        with self._lock:
            reads = dict(self._load())

        def as_read(cluster: Cluster) -> Seen | None:
            seen = reads.get(cluster.name)
            return seen if seen and seen.source == _source(cluster) else None

        now = self._config()
        before = _protected(now, as_read)
        after = _protected(new, lambda cluster: reads.get(cluster.name))
        kept = {vm.uuid for vms in after.values() for vm in vms}
        reached = {c.name: c for c in self.effective().clusters}
        return [
            (reached[cluster.name], vm)
            for cluster in now.clusters
            for vm in before[cluster.name]
            if vm.uuid not in kept
        ]

    # -- reading ------------------------------------------------------------

    async def refresh(self, only: str | None = None, *, missing: bool = False) -> None:
        """Read CloudStack and every cluster's hypervisors; `only` reads that
        one cluster. `missing` reads only what was never read and takes the
        rest from the last read: enough after a config change."""
        async with self._refreshing:
            cfg = self._config()
            clusters = [c for c in cfg.clusters if only in (None, c.name)]
            linked = {c.cloudstack.server for c in clusters if c.cloudstack}
            # A KVM cluster needs every server's domains, as last read.
            kvm = any(c.cloudstack is None for c in clusters)
            snaps = {
                s.name: await self._infrastructure.get(
                    s, refresh=not missing and (only is None or s.name in linked)
                )
                for s in sorted(cfg.virtual_infrastructure, key=lambda s: s.name)
                if kvm or s.name in linked
            }
            cloud = {uuid for snap in snaps.values() for uuid in snap.domains}
            unread = [name for name, snap in snaps.items() if snap.as_of is None]
            before = self.effective()
            changed = False
            for cluster in clusters:
                old = self.seen(cluster)
                if cluster.cloudstack is not None:
                    new = self._zone(cluster, snaps.get(cluster.cloudstack.server), old)
                elif missing and old is not None:
                    continue
                else:
                    new = await asyncio.to_thread(
                        self._domains, cluster, old, cloud, unread
                    )
                with self._lock:
                    self._load()[cluster.name] = new
                changed = (
                    changed
                    or old is None
                    or (old.vms, old.hosts)
                    != (
                        new.vms,
                        new.hosts,
                    )
                )
                await self._scan_new_hosts(cluster, old, new)
            with self._lock:
                gone = self._load().keys() - {c.name for c in cfg.clusters}
                for name in gone:
                    del self._load()[name]
            if not changed and not gone:
                return
            self._built = None
            await asyncio.to_thread(self._save)
        if self._on_change is not None and self.effective() != before:
            self._on_change()

    @staticmethod
    def _zone(cluster: Cluster, snap: Snapshot | None, old: Seen | None) -> Seen:
        zone = cluster.cloudstack
        assert zone is not None
        if snap is None or snap.as_of is None:  # never read: keep what was seen
            error = snap.error if snap else f"unknown server '{zone.server}'"
            return replace(old or Seen(source=_source(cluster)), errors=(error or "",))
        errors = [snap.error] if snap.error else []
        if zone.zone not in snap.zones:
            errors.append(f"'{zone.server}' has no zone '{zone.zone}'")
        return Seen(
            source=_source(cluster),
            vms=tuple(
                Candidate(
                    uuid=vm.id,
                    name=vm.name,
                    state=vm.state,
                    hypervisor=vm.host,
                    account=vm.account,
                    project=vm.project,
                )
                for vm in snap.vms
                if vm.zone == zone.zone
            ),
            hosts=tuple(h for h in snap.hosts if h.zone == zone.zone),
            as_of=snap.as_of,
            errors=tuple(errors),
        )

    def _domains(
        self, cluster: Cluster, old: Seen | None, cloud: set[str], unread: list[str]
    ) -> Seen:
        """The domains on a KVM cluster's hypervisors. `cloud` are CloudStack's:
        its zone's, unless picked by hand here. While a server is `unread` its
        domains can't be told apart, so no new one is taken up."""
        runner = self._config().config.runner
        domains, errors = discovery.list_domains(
            cluster.hypervisors,
            runner.virsh_command,
            timeout=runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
        )
        picked = {vm.uuid for vm in cluster.vms}
        known = picked | ({vm.uuid for vm in old.vms} if old else set())

        def ours(uuid: str) -> bool:
            if uuid in picked:
                return True
            return uuid not in cloud and (not unread or uuid in known)

        vms = {
            d.uuid: Candidate(
                uuid=d.uuid, name=d.name, state=d.state, hypervisor=d.hypervisor
            )
            for d in domains
            if ours(d.uuid)
        }
        if errors and old is not None:
            # A host that could not be read still runs its VMs.
            for vm in old.vms:
                if ours(vm.uuid):
                    vms.setdefault(vm.uuid, vm)
        errors = errors + [
            f"CloudStack server '{name}' is not read yet: new VMs are not listed"
            for name in unread
        ]
        return Seen(
            source=_source(cluster),
            vms=tuple(vms.values()),
            as_of=utcnow_iso(),
            errors=tuple(errors),
        )

    async def _scan_new_hosts(
        self, cluster: Cluster, old: Seen | None, new: Seen
    ) -> None:
        """Collect the SSH host keys of hosts CloudStack newly reports. Nothing
        is trusted: the keys wait for an admin's confirmation."""
        known = {h.name for h in old.hosts} if old else set()
        hvs = [
            h.hypervisor
            for h in zone_hosts(cluster, new)
            if h.hypervisor is not None and h.host.name not in known
        ]
        hvs = [hv for hv in hvs if hostkeys.ssh_hosts(hv)]
        if not hvs:
            return
        runner = self._config().config.runner
        try:
            await asyncio.to_thread(
                hostkeys.scan,
                hvs,
                qemu_ssh_dir(),
                keyscan_command=runner.keyscan_command,
                timeout=runner.discovery_timeout,
                now=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            )
        except Exception as exc:  # a failed scan is retried by hand
            logger.warning("hostkeys: scan of new hosts in '%s': %s", cluster.name, exc)

    # -- background ---------------------------------------------------------

    def start(self, on_change: Callable[[], None]) -> None:
        """Refresh now and then every `system.inventory_refresh_seconds`;
        `on_change` runs when what is backed up changed."""
        self._on_change = on_change
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="inventory-refresh")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._loop = None

    def poke(self) -> None:
        """Refresh soon: the config changed. Safe from any thread."""
        if self._loop is not None and self._wake is not None:
            self._loop.call_soon_threadsafe(self._wake.set)

    async def _run(self) -> None:
        assert self._wake is not None
        poked = False
        while True:
            try:
                await self.refresh(missing=poked)
            except Exception:  # a failed read must never take the loop down
                logger.exception("inventory refresh failed")
            interval = self._config().config.system.inventory_refresh_seconds
            try:
                await asyncio.wait_for(self._wake.wait(), interval)
                poked = True
            except TimeoutError:
                poked = False
            self._wake.clear()
