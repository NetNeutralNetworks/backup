"""Where a restored VM is to differ from the one backed up, and which of that
a restore mode can take."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..hypervisor import nics

# What CloudStack takes as a VM's name: a host name.
HOST_NAME = re.compile(r"^[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


@dataclass(frozen=True)
class NicChoice:
    """What becomes of the NIC at position `nic` of the VM backed up."""

    nic: int
    network: str | None = None  # a CloudStack network's id, or a libvirt network
    bridge: str | None = None  # a host bridge (KVM)
    ip: str | None = None  # CloudStack
    keep_mac: bool = False


@dataclass(frozen=True)
class Changes:
    name: str | None = None  # of the VM defined or deployed, or its volumes
    owner: dict[str, str] | None = None  # CloudStack: account+domainid, or projectid
    offering: str | None = None  # CloudStack compute offering id
    template: str | None = None  # CloudStack template id
    pools: dict[str, str] = field(default_factory=dict)  # target dev → pool
    nics: tuple[NicChoice, ...] | None = None  # None: every NIC as it was
    start: bool = False  # the new VM, once it has its disks

    def libvirt_nics(self) -> list[nics.Choice] | None:
        if self.nics is None:
            return None
        return [nics.Choice(n.nic, n.bridge, n.network, n.keep_mac) for n in self.nics]


def check(changes: Changes, mode: str, *, zone: bool, redefine: bool) -> None:
    """Refuse a change `mode` can't make. Raises ValueError."""

    def only(what: str, given: object, *modes: str) -> None:
        if given and mode not in modes:
            raise ValueError(f"{what} is for mode {' or '.join(modes)}, not '{mode}'")

    only("'name'", changes.name, "define", "new_vm", "volumes")
    only("'owner'", changes.owner, "new_vm", "volumes")
    only("'offering'", changes.offering, "new_vm")
    only("'template'", changes.template, "new_vm")
    only("'nics'", changes.nics is not None, "define", "new_vm")
    only("'start'", changes.start, "define", "new_vm")
    if changes.name and redefine:
        raise ValueError("'redefine' keeps the original name: leave 'name' out")
    if changes.start and redefine:
        raise ValueError("'start' is for a new VM: leave it out with 'redefine'")
    if changes.name and zone and not HOST_NAME.match(changes.name):
        raise ValueError(
            "a CloudStack name is letters, digits and hyphens, at most 63, "
            "and starts with a letter"
        )
    chosen = [n.nic for n in changes.nics or ()]
    if len(set(chosen)) != len(chosen):
        raise ValueError("a NIC is named twice in 'nics'")
    for nic in changes.nics or ():
        if zone and nic.bridge:
            raise ValueError("a CloudStack NIC takes a 'network', not a 'bridge'")
        if not zone and nic.ip:
            raise ValueError("an IP address is CloudStack's to give: leave 'ip' out")
        if nic.bridge and nic.network:
            raise ValueError("a NIC takes a 'bridge' or a 'network', not both")
