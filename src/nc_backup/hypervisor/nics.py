"""A libvirt domain's NICs: read from a definition, re-pointed in one, and
what a host can connect them to."""

from __future__ import annotations

import json
import pathlib
import shlex
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace

from ..config import Hypervisor
from . import remote
from .discovery import Recorder, Runner, _resolve_runner, resolve_uri

_SOURCE = {"bridge": "bridge", "network": "network"}  # interface type → attribute


@dataclass(frozen=True)
class Nic:
    kind: str  # the interface type: bridge, network, direct, …
    source: str | None  # the bridge or libvirt network it is on
    mac: str | None
    model: str | None


@dataclass(frozen=True)
class Choice:
    """What becomes of the NIC at position `nic` of a definition."""

    nic: int
    bridge: str | None = None  # connect to this host bridge
    network: str | None = None  # or to this libvirt network
    keep_mac: bool = False
    ovs: bool = False  # `bridge` is an Open vSwitch bridge


@dataclass(frozen=True)
class HostNetwork:
    kind: str  # network (libvirt's) | bridge (Linux) | ovs (Open vSwitch bridge)
    name: str


def _interfaces(root: ET.Element) -> tuple[ET.Element | None, list[ET.Element]]:
    devices = root.find("devices")
    return devices, [] if devices is None else devices.findall("interface")


def parse(xml: str) -> list[Nic]:
    """The NICs of a domain definition, in its order. Raises ET.ParseError."""
    found = []
    for el in _interfaces(ET.fromstring(xml))[1]:
        kind = el.get("type") or ""
        source, mac, model = el.find("source"), el.find("mac"), el.find("model")
        attr = _SOURCE.get(kind, "dev")
        found.append(
            Nic(
                kind=kind,
                source=source.get(attr) if source is not None else None,
                mac=mac.get("address") if mac is not None else None,
                model=model.get("type") if model is not None else None,
            )
        )
    return found


def rewrite(xml: str, saved: list[Nic], choices: list[Choice]) -> str:
    """`xml` with only the NICs `choices` names, each on its bridge or network
    and, with `keep_mac`, with the address `saved` has for it. Raises
    ValueError for a NIC the definition or `saved` does not have."""
    root = ET.fromstring(xml)
    devices, interfaces = _interfaces(root)
    wanted = {c.nic: c for c in choices}
    if len(wanted) != len(choices):
        raise ValueError("a NIC is named twice")
    for missing in sorted(set(wanted) - set(range(len(interfaces)))):
        raise ValueError(f"the VM has no NIC {missing + 1}")
    for i, el in enumerate(interfaces):
        choice = wanted.get(i)
        if choice is None:
            devices.remove(el)  # type: ignore[union-attr]
            continue
        target = choice.bridge or choice.network
        if target:
            kind = "bridge" if choice.bridge else "network"
            el.set("type", kind)
            # A port's settings belong to what it was on.
            for old in el.findall("source") + el.findall("virtualport"):
                el.remove(old)
            ET.SubElement(el, "source", {kind: target})
            if choice.ovs:
                ET.SubElement(el, "virtualport", {"type": "openvswitch"})
        if choice.keep_mac:
            mac = saved[i].mac if i < len(saved) else None
            if mac is None:
                raise ValueError(f"no MAC address is saved for NIC {i + 1}")
            for old in el.findall("mac"):
                el.remove(old)
            ET.SubElement(el, "mac", {"address": mac})
    return ET.tostring(root, encoding="unicode")


def on_host(choices: list[Choice], found: list[HostNetwork], host: str) -> list[Choice]:
    """`choices` as `host` takes them, of whose networks and bridges `found`
    is the list. Raises ValueError for one it does not have."""
    have = {(n.kind, n.name) for n in found}
    checked = []
    for choice in choices:
        if choice.network and ("network", choice.network) not in have:
            raise ValueError(
                f"hypervisor '{host}' has no libvirt network '{choice.network}'"
            )
        ovs = ("ovs", choice.bridge) in have
        if choice.bridge and not ovs and ("bridge", choice.bridge) not in have:
            raise ValueError(f"hypervisor '{host}' has no bridge '{choice.bridge}'")
        checked.append(replace(choice, ovs=ovs))
    return checked


def host_networks(
    hv: Hypervisor,
    virsh_command: str = "virsh",
    *,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> list[HostNetwork]:
    """What a NIC can connect to on `hv`: its libvirt networks, and its Linux
    and Open vSwitch bridges where commands can be run on it. Raises when
    libvirt can't be asked; bridges that can't be listed are left out."""
    run = _resolve_runner(runner, timeout)

    def ask(argv: list[str]) -> str:
        """What `argv` prints; nothing when it fails."""
        if record is not None:
            record(argv)
        try:
            result = run(argv)
        except OSError, subprocess.SubprocessError:
            return ""
        return result.stdout if result.returncode == 0 else ""

    uri = resolve_uri(hv, ssh_dir, tls_dir)
    argv = [*shlex.split(virsh_command), "-c", uri, "net-list", "--name"]
    if record is not None:
        record(argv)
    listed = run(argv)
    if listed.returncode != 0:
        reason = listed.stderr.strip() or f"virsh exited {listed.returncode}"
        raise RuntimeError(f"{hv.name}: net-list failed: {reason}")
    found = {HostNetwork("network", name) for name in listed.stdout.split()}
    prefix = remote.ssh_prefix(hv, ssh_dir)
    if prefix is not None:
        links = ask(
            remote.command(prefix, ["ip", "-j", "link", "show", "type", "bridge"])
        )
        try:
            entries = json.loads(links) if links.strip() else []
        except ValueError:
            entries = []
        for link in entries if isinstance(entries, list) else []:
            name = link.get("ifname") if isinstance(link, dict) else None
            if isinstance(name, str) and name:
                found.add(HostNetwork("bridge", name))
        switches = ask(remote.command(prefix, ["ovs-vsctl", "--timeout=5", "list-br"]))
        found |= {HostNetwork("ovs", name) for name in switches.split()}
    return sorted(found, key=lambda n: (n.kind, n.name))
