"""A domain's console (`<graphics>`), where it listens on an address that is
one host's own: CloudStack gives each VM its host's."""

from __future__ import annotations

import ipaddress
import xml.etree.ElementTree as ET


def _of_one_host(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True  # a name
    return not (ip.is_unspecified or ip.is_loopback)


def on_host_default(xml: str) -> str | None:
    """`xml` with each console that listens on one host's address listening
    on libvirt's default instead, as another host can't bind it. None when
    it has no such console. Raises ET.ParseError."""
    root = ET.fromstring(xml)
    changed = False
    for graphics in root.iterfind("devices/graphics"):
        listens = [e for e in graphics.findall("listen") if e.get("type") == "address"]
        addresses = [graphics.get("listen"), *(e.get("address") for e in listens)]
        if not any(a and _of_one_host(a) for a in addresses):
            continue
        graphics.attrib.pop("listen", None)
        for listen in listens:
            graphics.remove(listen)
        changed = True
    return ET.tostring(root, encoding="unicode") if changed else None
