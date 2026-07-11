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
from dataclasses import dataclass

from .config import Hypervisor

logger = logging.getLogger(__name__)

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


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


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)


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


def locate(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner = _default_runner,
    record: Recorder | None = None,
) -> DomainLocation:
    """Return where `uuid` is defined, or raise DomainNotFound / DomainAmbiguous."""
    matches: list[DomainLocation] = []
    for hv in hypervisors:
        uri = resolve_uri(hv)
        try:
            result = _virsh(virsh_command, uri, "domname", uuid, runner, record)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("discovery: virsh on '%s' (%s) failed: %s", hv.name, uri, exc)
            continue
        if result.returncode != 0 or not result.stdout.strip():
            continue
        name = result.stdout.strip()
        state = _virsh(virsh_command, uri, "domstate", uuid, runner, record)
        matches.append(
            DomainLocation(
                hypervisor=hv,
                name=name,
                state=state.stdout.strip() if state.returncode == 0 else "unknown",
            )
        )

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
    runner: Runner = _default_runner,
    record: Recorder | None = None,
) -> tuple[list[DomainInfo], list[str]]:
    """All domains defined across the given hypervisors (config-time discovery).

    Returns `(domains, errors)` — an unreachable hypervisor contributes an
    error string instead of failing the whole listing. A domain defined on
    several hypervisors is reported once (first hypervisor wins).
    """
    seen: dict[str, DomainInfo] = {}
    errors: list[str] = []
    for hv in hypervisors:
        uri = resolve_uri(hv)
        argv = shlex.split(virsh_command) + ["-c", uri, "list", "--all", "--uuid"]
        if record is not None:
            record(argv)
        try:
            result = runner(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("discovery: virsh list on '%s' (%s) failed: %s", hv.name, uri, exc)
            errors.append(f"{hv.name}: {exc}")
            continue
        if result.returncode != 0:
            reason = result.stderr.strip() or f"virsh exited {result.returncode}"
            logger.warning("discovery: virsh list on '%s' failed: %s", hv.name, reason)
            errors.append(f"{hv.name}: {reason}")
            continue
        for uuid in result.stdout.split():
            if uuid in seen:
                continue
            name = _virsh(virsh_command, uri, "domname", uuid, runner, record)
            state = _virsh(virsh_command, uri, "domstate", uuid, runner, record)
            seen[uuid] = DomainInfo(
                hypervisor=hv.name,
                uuid=uuid,
                name=name.stdout.strip() if name.returncode == 0 else "unknown",
                state=state.stdout.strip() if state.returncode == 0 else "unknown",
            )
    return list(seen.values()), errors


def list_disks(
    hv: Hypervisor,
    uuid: str,
    virsh_command: str = "virsh",
    *,
    runner: Runner = _default_runner,
    record: Recorder | None = None,
) -> list[str]:
    """Target dev names of a domain's `device='disk'` disks (via dumpxml)."""
    result = _virsh(virsh_command, resolve_uri(hv), "dumpxml", uuid, runner, record)
    if result.returncode != 0:
        raise DomainNotFound(uuid)
    root = ET.fromstring(result.stdout)
    disks: list[str] = []
    for disk in root.findall("./devices/disk"):
        if disk.get("device") != "disk":
            continue  # skip cdrom/floppy
        target = disk.find("target")
        if target is not None and target.get("dev"):
            disks.append(target.get("dev"))
    return disks
