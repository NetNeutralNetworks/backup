"""Locate which hypervisor currently defines a VM, by UUID, via `virsh`.

A VM is defined on a cluster but not pinned to a host, so before backing it up
we ask each hypervisor in the cluster (`virsh -c <uri> domname <uuid>`) which
one currently has it — and get the domain's current name (to pass as
`--domain`) and state. `virsh` is invoked through the configurable
`runner.virsh_command` so it runs with the right privilege (e.g. `sudo virsh`).
"""

from __future__ import annotations

import logging
import pathlib
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from ..ceph import rbd
from ..config import Hypervisor
from ..util import Runner, make_runner, probe_map
from . import hostkeys

logger = logging.getLogger(__name__)


# ssh's stderr when the hypervisor's host key isn't trusted (or worse, has
# changed). Matched to turn a misleading "domain not found" into an
# actionable "scan and confirm the host key" error.
_HOSTKEY_ERRORS = (
    "Host key verification failed",
    "REMOTE HOST IDENTIFICATION HAS CHANGED",
    "No RSA host key is known",
    "No ECDSA host key is known",
    "No ED25519 host key is known",
)


def _is_hostkey_error(stderr: str) -> bool:
    return any(marker in stderr for marker in _HOSTKEY_ERRORS)


def _hostkey_hint(hv_names: Sequence[str]) -> str:
    return (
        f"SSH host key not trusted for hypervisor(s): {', '.join(hv_names)} — "
        "scan and confirm it first (CLI: 'hostkeys scan' then 'hostkeys "
        "confirm'; API: POST /api/v1/hostkeys/scan)"
    )


# Per-virsh-call timeout. One unreachable hypervisor should slow discovery by
# at most this much (probes run concurrently), not block a backup for long.
DEFAULT_TIMEOUT = 30.0


@dataclass
class DomainLocation:
    hypervisor: Hypervisor
    name: str  # current libvirt domain name on that host
    state: str  # e.g. "running", "shut off"


class DomainNotFound(Exception):
    def __init__(self, uuid: str) -> None:
        super().__init__(f"VM '{uuid}' is not defined on any hypervisor in its cluster")
        self.uuid = uuid


class DomainAmbiguous(Exception):
    def __init__(self, uuid: str, hosts: list[str]) -> None:
        super().__init__(f"VM '{uuid}' is defined on multiple hypervisors: {hosts}")
        self.uuid = uuid
        self.hosts = hosts


class HostKeyUnverified(Exception):
    """A probe failed because the hypervisor's SSH host key isn't trusted."""

    def __init__(self, hosts: list[str]) -> None:
        super().__init__(_hostkey_hint(hosts))
        self.hosts = hosts


def _augment_tls_uri(uri: str, tls_dir: pathlib.Path | None) -> str:
    """Pin a `*+tls` libvirt URI to the client-cert dir via `?pkipath=`.

    libvirt (and virtnbdbackup, which connects through it) reads the client
    key/cert + CA from `pkipath` for TLS transports. We always point it at
    `tls_dir` (the fixed qemu-tls dir), preserving any other query params already
    present — an explicit operator `pkipath` wins. A caller-supplied `no_verify`
    is stripped, never honored, so TLS peer verification is always on. Non-tls
    URIs pass through untouched.
    """
    if tls_dir is None:
        return uri
    parts = urlsplit(uri)
    if not parts.scheme.endswith("+tls"):
        return uri
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    changed = params.pop("no_verify", None) is not None
    if "pkipath" not in params:
        params["pkipath"] = str(tls_dir)
        changed = True
    if not changed:
        return uri  # operator supplied pkipath and no no_verify — leave it
    query = urlencode(params, safe="/", quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def resolve_uri(
    hv: Hypervisor,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> str:
    """The hypervisor's connection URI: `*+ssh` gets the managed key and
    known_hosts (see `hostkeys.augment_uri`), `*+tls` the client certs in
    `{tls_dir}` via `?pkipath=` (see `_augment_tls_uri`)."""
    uri = hv.uri.format(fqdn=hv.fqdn or "")
    uri = hostkeys.augment_uri(uri, ssh_dir)
    return _augment_tls_uri(uri, tls_dir)


_default_runner = make_runner(DEFAULT_TIMEOUT)


def _resolve_runner(runner: Runner | None, timeout: float | None) -> Runner:
    if runner is not None:
        return runner
    return make_runner(timeout) if timeout is not None else _default_runner


Recorder = Callable[[list[str]], None]


def _virsh(
    virsh_command: str,
    uri: str,
    subcommand: str,
    uuid: str,
    runner: Runner,
    record: Recorder | None = None,
) -> subprocess.CompletedProcess[str]:
    argv = shlex.split(virsh_command) + ["-c", uri, subcommand, uuid]
    if record is not None:
        record(argv)
    return runner(argv)


def _safe_field(
    virsh_command: str,
    uri: str,
    subcommand: str,
    uuid: str,
    runner: Runner,
    record: Recorder | None = None,
) -> str:
    """A single-value virsh query (domname/domstate), 'unknown' on any error.

    Per-domain queries run inside a concurrent sweep; a launch error or timeout
    on one must not propagate out of the probe and abort the whole listing, so
    it degrades to 'unknown' (matching a nonzero exit) instead of raising.
    """
    try:
        result = _virsh(virsh_command, uri, subcommand, uuid, runner, record)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "discovery: virsh %s for %s on '%s' failed: %s",
            subcommand,
            uuid,
            uri,
            exc,
        )
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def locate(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
    first: str | None = None,
) -> DomainLocation:
    """Return where `uuid` is defined, or raise DomainNotFound / DomainAmbiguous.

    `first` names the hypervisor it was last seen on, which is asked alone:
    a VM running there runs nowhere else, so no other host is asked. In any
    other state, or not found there, every host is.

    A probe that failed because the host's SSH key isn't trusted is tracked
    separately: if the VM is found nowhere and at least one host was
    unverifiable, that (actionable) problem is raised as `HostKeyUnverified`
    instead of a misleading `DomainNotFound`.
    """
    run = _resolve_runner(runner, timeout)
    hostkey_failures: list[str] = []

    def probe(hv: Hypervisor) -> DomainLocation | None:
        uri = resolve_uri(hv, ssh_dir, tls_dir)
        try:
            result = _virsh(virsh_command, uri, "domname", uuid, run, record)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "discovery: virsh on '%s' (%s) failed: %s", hv.name, uri, exc
            )
            return None
        if result.returncode != 0 and _is_hostkey_error(result.stderr):
            logger.warning("discovery: SSH host key for '%s' is not trusted", hv.name)
            hostkey_failures.append(hv.name)
            return None
        if result.returncode != 0 or not result.stdout.strip():
            return None
        name = result.stdout.strip()
        return DomainLocation(
            hypervisor=hv,
            name=name,
            state=_safe_field(virsh_command, uri, "domstate", uuid, run, record),
        )

    hinted = next((hv for hv in hypervisors if hv.name == first), None)
    found = probe(hinted) if hinted is not None else None
    if found is not None and found.state == "running":
        return found
    rest = [hv for hv in hypervisors if hv is not hinted]
    matches = [m for m in (found, *probe_map(rest, probe)) if m is not None]
    if not matches:
        if hostkey_failures:
            raise HostKeyUnverified(sorted(hostkey_failures))
        raise DomainNotFound(uuid)
    if len(matches) > 1:
        raise DomainAmbiguous(uuid, [m.hypervisor.name for m in matches])
    return matches[0]


def probe_reachability(
    hypervisors: Sequence[Hypervisor],
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-hypervisor libvirt reachability, keyed by hypervisor name.

    Each value is ``{"status", "error"}`` where status is:
    - ``up`` — `virsh -c <uri> hostname` succeeded,
    - ``unverified`` — an ssh host key not yet trusted; **not probed** (no
      unsolicited connection to an untrusted host),
    - ``down`` — reachable attempt failed (timeout, auth, libvirt error).

    Probes run concurrently, so one unreachable host costs one timeout.
    """
    run = _resolve_runner(runner, timeout)

    def probe(hv: Hypervisor) -> tuple[str, dict[str, Any]]:
        if ssh_dir is not None and not hostkeys.is_trusted(hv, ssh_dir):
            return hv.name, {
                "status": "unverified",
                "error": "SSH host key not trusted",
            }
        uri = resolve_uri(hv, ssh_dir, tls_dir)
        argv = shlex.split(virsh_command) + ["-c", uri, "hostname"]
        try:
            result = run(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            return hv.name, {"status": "down", "error": str(exc)}
        if result.returncode == 0:
            return hv.name, {"status": "up", "error": None}
        if _is_hostkey_error(result.stderr):
            return hv.name, {
                "status": "unverified",
                "error": "SSH host key not trusted",
            }
        return hv.name, {
            "status": "down",
            "error": (result.stderr or "").strip()[:200] or "unreachable",
        }

    return dict(probe_map(hypervisors, probe))


@dataclass
class DomainInfo:
    hypervisor: str  # hypervisor name it was found on
    uuid: str
    name: str
    state: str  # e.g. "running", "shut off"


def list_domains(
    hypervisors: Sequence[Hypervisor],
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> tuple[list[DomainInfo], list[str]]:
    """All domains defined across the given hypervisors (config-time discovery).

    Returns `(domains, errors)` — an unreachable hypervisor contributes an
    error string instead of failing the whole listing. A domain defined on
    several hypervisors is reported once (first hypervisor wins). Hypervisors
    are probed concurrently.
    """
    run = _resolve_runner(runner, timeout)

    def probe(hv: Hypervisor) -> tuple[list[DomainInfo], str | None]:
        uri = resolve_uri(hv, ssh_dir, tls_dir)
        argv = shlex.split(virsh_command) + [
            "-c",
            uri,
            "list",
            "--all",
            "--uuid",
        ]
        if record is not None:
            record(argv)
        try:
            result = run(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "discovery: virsh list on '%s' (%s) failed: %s", hv.name, uri, exc
            )
            return [], f"{hv.name}: {exc}"
        if result.returncode != 0:
            if _is_hostkey_error(result.stderr):
                reason = _hostkey_hint([hv.name])
            else:
                reason = result.stderr.strip() or f"virsh exited {result.returncode}"
            logger.warning("discovery: virsh list on '%s' failed: %s", hv.name, reason)
            return [], f"{hv.name}: {reason}"
        found: list[DomainInfo] = []
        for uuid in result.stdout.split():
            found.append(
                DomainInfo(
                    hypervisor=hv.name,
                    uuid=uuid,
                    name=_safe_field(virsh_command, uri, "domname", uuid, run, record),
                    state=_safe_field(
                        virsh_command, uri, "domstate", uuid, run, record
                    ),
                )
            )
        return found, None

    # Merge in hypervisor order so a duplicate uuid keeps the first host's entry.
    seen: dict[str, DomainInfo] = {}
    errors: list[str] = []
    for found, error in probe_map(hypervisors, probe):
        if error is not None:
            errors.append(error)
        for info in found:
            seen.setdefault(info.uuid, info)
    return list(seen.values()), errors


@dataclass(frozen=True)
class Disk:
    dev: str  # target dev name
    type: str  # libvirt disk type: file | block | network | volume
    rbd: rbd.Image | None = None  # set for a usable Ceph RBD disk
    # Why an rbd disk can't be backed up (unsafe name, no secret uuid). Kept on
    # the disk instead of raised, so listing never fails for the other disks.
    problem: str | None = None
    format: str = ""  # the driver's type: qcow2 | raw | …
    path: str = ""  # a file or block disk's source


def ceph_auth(source: ET.Element, auth: ET.Element) -> rbd.CephAuth:
    """A disk's or an rbd pool's way to Ceph: the monitors of its `source`,
    the user and secret of `auth`. Raises `rbd.InvalidName`."""
    secret = auth.find("secret")
    secret_uuid = secret.get("uuid") if secret is not None else None
    if not secret_uuid:
        raise rbd.InvalidName("rbd disk auth has no secret uuid")
    mons = []
    for host in source.findall("host"):
        name = host.get("name") or ""
        name = f"[{name}]" if ":" in name else name  # IPv6 literal
        port = host.get("port")
        mons.append(f"{name}:{port}" if port else name)
    return rbd.CephAuth(tuple(mons), auth.get("username") or "", secret_uuid)


def _rbd_image(disk: ET.Element) -> rbd.Image | None:
    """The Ceph image behind a `type='network'` rbd disk, else None. Raises
    `rbd.InvalidName` on a name or address unsafe to use in a command."""
    source = disk.find("source")
    if (
        disk.get("type") != "network"
        or source is None
        or source.get("protocol") != "rbd"
    ):
        return None
    # libvirt accepts <auth> under <disk> or under <source>.
    auth_el = disk.find("auth")
    if auth_el is None:
        auth_el = source.find("auth")
    auth = ceph_auth(source, auth_el) if auth_el is not None else None
    return rbd.Image.parse(source.get("name") or "", auth)


def list_disks(
    hv: Hypervisor,
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> list[Disk]:
    """A domain's `device='disk'` disks (via dumpxml)."""
    run = _resolve_runner(runner, timeout)
    result = _virsh(
        virsh_command, resolve_uri(hv, ssh_dir, tls_dir), "dumpxml", uuid, run, record
    )
    if result.returncode != 0:
        raise DomainNotFound(uuid)
    return parse_disks(result.stdout)


def parse_disks(xml: str) -> list[Disk]:
    """The `device='disk'` disks of a domain XML."""
    root = ET.fromstring(xml)
    disks: list[Disk] = []
    for disk in root.findall("./devices/disk"):
        if disk.get("device") != "disk":
            continue  # skip cdrom/floppy
        target = disk.find("target")
        dev = target.get("dev") if target is not None else None
        if not dev:
            continue
        image, problem = None, None
        try:
            image = _rbd_image(disk)
        except rbd.InvalidName as exc:
            problem = str(exc)
        driver = disk.find("driver")
        fmt = (driver.get("type") if driver is not None else None) or ""
        source = disk.find("source")
        path = source.get("file") or source.get("dev") if source is not None else ""
        disks.append(Disk(dev, disk.get("type") or "", image, problem, fmt, path or ""))
    return disks


def raw_disks(disks: list[Disk]) -> list[str]:
    """The devs of the raw file/block disks: no dirty bitmap, so no incremental
    can cover them."""
    return [d.dev for d in disks if d.format == "raw" and d.type != "network"]


def _parse_domblkinfo(text: str) -> int:
    """Bytes from `virsh domblkinfo --bytes`: Allocation (on-disk), else Capacity."""
    capacity = allocation = 0
    for line in text.splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if not value.isdigit():
            continue
        field = key.strip().lower()
        if field == "capacity":
            capacity = int(value)
        elif field == "allocation":
            allocation = int(value)
    return allocation or capacity


def disk_sizes(
    hv: Hypervisor,
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> dict[str, int]:
    """Per-disk on-disk size in bytes (via `virsh domblkinfo`), keyed by dev.

    Uses Allocation (actual bytes written), falling back to Capacity — a
    conservative footprint estimate for a full/copy backup's free-space guard.
    """
    run = _resolve_runner(runner, timeout)
    uri = resolve_uri(hv, ssh_dir, tls_dir)
    devs = list_disks(
        hv,
        uuid,
        virsh_command,
        runner=run,
        record=record,
        ssh_dir=ssh_dir,
        tls_dir=tls_dir,
    )
    prefix = shlex.split(virsh_command)
    sizes: dict[str, int] = {}
    for dev in (d.dev for d in devs):
        argv = prefix + ["-c", uri, "domblkinfo", "--bytes", uuid, dev]
        if record is not None:
            record(argv)
        try:
            result = run(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "disk_sizes: domblkinfo %s on '%s' failed: %s", dev, hv.name, exc
            )
            continue
        if result.returncode == 0:
            sizes[dev] = _parse_domblkinfo(result.stdout)
    return sizes


# Pool types a restore can target, by kind: "file" pools have a directory
# virtnbdrestore writes qcow2 images to, "rbd" pools a Ceph pool for images.
_POOL_TYPES = {"file": {"dir", "fs", "netfs"}, "rbd": {"rbd"}}


@dataclass
class StoragePool:
    name: str
    type: str  # dir | fs | netfs | rbd
    path: str  # where a restore lands: the target directory, or the Ceph pool
    active: bool
    capacity_bytes: int
    available_bytes: int
    title: str | None = None  # a CloudStack pool's name there


class PoolNotFound(Exception):
    def __init__(self, name: str, kind: str = "file") -> None:
        what = "Ceph RBD" if kind == "rbd" else "filesystem"
        super().__init__(
            f"no active {what} storage pool '{name}' on the target hypervisor"
        )
        self.name = name


class PoolQueryError(Exception):
    """The hypervisor could not be queried for its storage pools."""


def list_pools(
    hv: Hypervisor,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
    kind: str = "file",
) -> list[StoragePool]:
    """Storage pools on `hv` a restore can target.

    Of `kind` "file": the dir/fs/netfs pools (a writable directory, for qcow2
    images). Of `kind` "rbd": the Ceph RBD pools. `active` reflects whether
    the pool is started. Raises the underlying virsh error if the
    hypervisor can't be reached; a single unreadable pool is skipped, not fatal.
    """
    run = _resolve_runner(runner, timeout)
    uri = resolve_uri(hv, ssh_dir, tls_dir)
    prefix = shlex.split(virsh_command)

    def pool_list(*flags: str) -> list[str]:
        argv = prefix + ["-c", uri, "pool-list", *flags, "--name"]
        if record is not None:
            record(argv)
        result = run(argv)
        if result.returncode != 0:
            reason = result.stderr.strip() or f"virsh exited {result.returncode}"
            raise PoolQueryError(f"{hv.name}: pool-list failed: {reason}")
        return result.stdout.split()

    all_names = pool_list("--all")
    active_names = set(pool_list())  # no --all → active pools only

    pools: list[StoragePool] = []
    for name in all_names:
        try:
            dx = _virsh(virsh_command, uri, "pool-dumpxml", name, run, record)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "list_pools: pool-dumpxml %s on '%s' failed: %s", name, hv.name, exc
            )
            continue
        if dx.returncode != 0:
            continue
        try:
            root = ET.fromstring(dx.stdout)
        except ET.ParseError:
            continue
        ptype = root.get("type") or ""
        path = root.findtext("./source/name" if kind == "rbd" else "./target/path")
        if ptype not in _POOL_TYPES[kind] or not path:
            continue  # not a pool of this kind
        pools.append(
            StoragePool(
                name=name,
                type=ptype,
                path=path,
                active=name in active_names,
                capacity_bytes=_pool_int(root, "capacity"),
                available_bytes=_pool_int(root, "available"),
            )
        )
    pools.sort(key=lambda p: p.name)
    return pools


def _pool_int(root: "ET.Element", tag: str) -> int:
    """A pool-dumpxml byte count (`<capacity>`/`<available>`), 0 if absent."""
    text = root.findtext(tag)
    try:
        return int(text) if text and text.isdigit() else 0
    except ValueError:
        return 0


def resolve_pool_path(
    hv: Hypervisor,
    pool: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
    kind: str = "file",
) -> pathlib.Path:
    """Where the named, active pool of `kind` on `hv` puts a restore: its
    target directory, or (rbd) its Ceph pool.

    Raises PoolNotFound if the pool is absent, of another kind, or not active.
    """
    for candidate in list_pools(
        hv,
        virsh_command,
        runner=runner,
        record=record,
        timeout=timeout,
        ssh_dir=ssh_dir,
        tls_dir=tls_dir,
        kind=kind,
    ):
        if candidate.name == pool and candidate.active:
            return pathlib.Path(candidate.path)
    raise PoolNotFound(pool, kind)
