"""Locate which hypervisor currently defines a VM, by UUID, via `virsh`.

A VM is defined on a cluster but not pinned to a host, so before backing it up
we ask each hypervisor in the cluster (`virsh -c <uri> domname <uuid>`) which
one currently has it — and get the domain's current name (to pass as
`--domain`) and state. `virsh` is invoked through the configurable
`runner.virsh_command` so it runs with the right privilege (e.g. `sudo virsh`).
"""

from __future__ import annotations

import logging
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .config import Hypervisor

logger = logging.getLogger(__name__)

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# Per-virsh-call timeout. One unreachable hypervisor should slow discovery by
# at most this much (probes run concurrently), not block a backup for long.
DEFAULT_TIMEOUT = 30.0
# Concurrent hypervisor probes per locate/list_domains call.
_MAX_PROBES = 8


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


def resolve_uri(hv: Hypervisor) -> str:
    return hv.uri.format(fqdn=hv.fqdn)


def _make_runner(timeout: float) -> Runner:
    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )

    return run


_default_runner = _make_runner(DEFAULT_TIMEOUT)


def _resolve_runner(runner: Runner | None, timeout: float | None) -> Runner:
    if runner is not None:
        return runner
    return _make_runner(timeout) if timeout is not None else _default_runner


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


def _probe_map(
    hypervisors: Sequence[Hypervisor], probe: Callable[[Hypervisor], Any]
) -> list[Any]:
    """Run `probe` for every hypervisor concurrently, results in input order.

    Each probe spawns (slow, possibly timing-out) virsh subprocesses, so one
    unreachable host costs one timeout for the whole sweep instead of
    serializing behind every reachable one.
    """
    if len(hypervisors) <= 1:
        return [probe(hv) for hv in hypervisors]
    with ThreadPoolExecutor(max_workers=min(_MAX_PROBES, len(hypervisors))) as pool:
        return list(pool.map(probe, hypervisors))


def locate(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
) -> DomainLocation:
    """Return where `uuid` is defined, or raise DomainNotFound / DomainAmbiguous."""
    run = _resolve_runner(runner, timeout)

    def probe(hv: Hypervisor) -> DomainLocation | None:
        uri = resolve_uri(hv)
        try:
            result = _virsh(virsh_command, uri, "domname", uuid, run, record)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("discovery: virsh on '%s' (%s) failed: %s", hv.name, uri, exc)
            return None
        if result.returncode != 0 or not result.stdout.strip():
            return None
        name = result.stdout.strip()
        state = _virsh(virsh_command, uri, "domstate", uuid, run, record)
        return DomainLocation(
            hypervisor=hv,
            name=name,
            state=state.stdout.strip() if state.returncode == 0 else "unknown",
        )

    matches = [m for m in _probe_map(hypervisors, probe) if m is not None]
    if not matches:
        raise DomainNotFound(uuid)
    if len(matches) > 1:
        raise DomainAmbiguous(uuid, [m.hypervisor.name for m in matches])
    return matches[0]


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
) -> tuple[list[DomainInfo], list[str]]:
    """All domains defined across the given hypervisors (config-time discovery).

    Returns `(domains, errors)` — an unreachable hypervisor contributes an
    error string instead of failing the whole listing. A domain defined on
    several hypervisors is reported once (first hypervisor wins). Hypervisors
    are probed concurrently.
    """
    run = _resolve_runner(runner, timeout)

    def probe(hv: Hypervisor) -> tuple[list[DomainInfo], str | None]:
        uri = resolve_uri(hv)
        argv = shlex.split(virsh_command) + ["-c", uri, "list", "--all", "--uuid"]
        if record is not None:
            record(argv)
        try:
            result = run(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("discovery: virsh list on '%s' (%s) failed: %s", hv.name, uri, exc)
            return [], f"{hv.name}: {exc}"
        if result.returncode != 0:
            reason = result.stderr.strip() or f"virsh exited {result.returncode}"
            logger.warning("discovery: virsh list on '%s' failed: %s", hv.name, reason)
            return [], f"{hv.name}: {reason}"
        found: list[DomainInfo] = []
        for uuid in result.stdout.split():
            name = _virsh(virsh_command, uri, "domname", uuid, run, record)
            state = _virsh(virsh_command, uri, "domstate", uuid, run, record)
            found.append(
                DomainInfo(
                    hypervisor=hv.name,
                    uuid=uuid,
                    name=name.stdout.strip() if name.returncode == 0 else "unknown",
                    state=state.stdout.strip() if state.returncode == 0 else "unknown",
                )
            )
        return found, None

    # Merge in hypervisor order so a duplicate uuid keeps the first host's entry.
    seen: dict[str, DomainInfo] = {}
    errors: list[str] = []
    for found, error in _probe_map(hypervisors, probe):
        if error is not None:
            errors.append(error)
        for info in found:
            seen.setdefault(info.uuid, info)
    return list(seen.values()), errors


def list_disks(
    hv: Hypervisor,
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
) -> list[str]:
    """Target dev names of a domain's `device='disk'` disks (via dumpxml)."""
    run = _resolve_runner(runner, timeout)
    result = _virsh(virsh_command, resolve_uri(hv), "dumpxml", uuid, run, record)
    if result.returncode != 0:
        raise DomainNotFound(uuid)
    root = ET.fromstring(result.stdout)
    disks: list[str] = []
    for disk in root.findall("./devices/disk"):
        if disk.get("device") != "disk":
            continue  # skip cdrom/floppy
        target = disk.find("target")
        dev = target.get("dev") if target is not None else None
        if dev:
            disks.append(dev)
    return disks
