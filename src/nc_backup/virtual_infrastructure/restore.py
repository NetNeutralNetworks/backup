"""The CloudStack side of a restore: restored disks become volumes, and those
the disks of the VM itself or of a new VM like it. Nothing is deleted but the
unwritten disks a new VM is deployed with."""

from __future__ import annotations

import re
from collections.abc import Callable

from pydantic import BaseModel

from .cloudstack import Api, CloudStackError

SPEC_FILE = "cloudstack.json"  # a chain's VmSpec, as of its last backup
_DEV = re.compile(r"^(?:vd|sd|hd)([a-z])$")
# Of a custom offering: what the VM got in its place.
_CUSTOM = ("cpuNumber", "cpuSpeed", "memory")

Say = Callable[[str], None]


def device_id(dev: str) -> int:
    """A disk's CloudStack device id: the place of its letter (vda: 0)."""
    match = _DEV.match(dev)
    if match is None:
        raise ValueError(f"disk '{dev}' has no CloudStack device id")
    return ord(match.group(1)) - ord("a")


class VmSpec(BaseModel):
    """What it takes to deploy a VM like this one, by CloudStack's ids."""

    name: str
    display_name: str | None = None
    zone: str
    zone_name: str | None = None
    offering: str
    template: str
    networks: list[str] = []  # the default NIC's first
    security_groups: list[str] = []
    account: str | None = None
    domain: str | None = None
    project: str | None = None
    boot_type: str | None = None
    boot_mode: str | None = None
    custom: dict[str, str] = {}
    keypairs: str | None = None

    @property
    def owner(self) -> dict[str, str]:
        if self.project:
            return {"projectid": self.project}
        if self.account and self.domain:
            return {"account": self.account, "domainid": self.domain}
        return {}  # the API key's own account


def vm_spec(item: dict) -> VmSpec | None:
    """From a `listVirtualMachines` entry; None when it lacks an id needed."""

    def text(source: dict, key: str) -> str | None:
        value = source.get(key)
        return value if isinstance(value, str) and value else None

    def ids(key: str, field: str) -> list[dict]:
        entries = item.get(key)
        entries = entries if isinstance(entries, list) else []
        return [e for e in entries if isinstance(e, dict) and text(e, field)]

    name, zone = text(item, "name"), text(item, "zoneid")
    offering, template = text(item, "serviceofferingid"), text(item, "templateid")
    if not (name and zone and offering and template):
        return None
    nics = sorted(ids("nic", "networkid"), key=lambda n: n.get("isdefault") is not True)
    details = item.get("details")
    details = details if isinstance(details, dict) else {}
    return VmSpec(
        name=name,
        display_name=text(item, "displayname"),
        zone=zone,
        zone_name=text(item, "zonename"),
        offering=offering,
        template=template,
        networks=[n["networkid"] for n in nics],
        security_groups=[g["id"] for g in ids("securitygroup", "id")],
        account=text(item, "account"),
        domain=text(item, "domainid"),
        project=text(item, "projectid"),
        boot_type=text(item, "boottype"),
        boot_mode=text(item, "bootmode"),
        custom={k: details[k] for k in _CUSTOM if text(details, k)},
        keypairs=text(item, "keypairs"),
    )


def _volume_id(result: dict, command: str) -> str:
    volume = result.get("volume")
    volume_id = volume.get("id") if isinstance(volume, dict) else None
    if not isinstance(volume_id, str):
        raise CloudStackError(f"{command}: reply names no volume")
    return volume_id


async def import_volume(
    api: Api, *, storage: str, path: str, name: str, owner: dict[str, str]
) -> str:
    """Take the image or file `path` of a storage pool up as a volume."""
    result = await api.job(
        "importVolume", storageid=storage, path=path, name=name, **owner
    )
    return _volume_id(result, "importVolume")


async def _volumes(api: Api, vm: dict) -> list[dict]:
    project = vm.get("projectid")
    scope = {"projectid": project} if isinstance(project, str) else {}
    return await api.list("listVolumes", "volume", virtualmachineid=vm["id"], **scope)


async def replace_disks(api: Api, uuid: str, volumes: dict[int, str], say: Say) -> None:
    """Attach `volumes` (device id → volume) to the stopped VM, in place of
    the volume each device has, which stays as a detached volume. A swap that
    fails puts the VM's own volumes back."""
    vm = await api.vm(uuid)
    if vm is None:
        raise CloudStackError("CloudStack has no such VM")
    if vm.get("state") != "Stopped":
        raise CloudStackError(
            f"the VM is {vm.get('state')}: its disks are replaced only while "
            "it is Stopped"
        )
    current = {v.get("deviceid"): v for v in await _volumes(api, vm)}
    undo: list[tuple[str, dict[str, str]]] = []
    try:
        for device, new in sorted(volumes.items()):
            place = {"virtualmachineid": uuid, "deviceid": str(device)}
            old = current.get(device)
            if old is not None:
                await api.job("detachVolume", id=old["id"])
                undo.append(("attachVolume", {"id": old["id"], **place}))
                say(f"device {device}: detached {old.get('name')} ({old['id']})")
            await api.job("attachVolume", id=new, **place)
            undo.append(("detachVolume", {"id": new}))
            say(f"device {device}: attached {new}")
    except CloudStackError:
        for command, params in reversed(undo):
            try:
                await api.job(command, **params)
                say(f"undone: {command} {params['id']}")
            except CloudStackError as exc:
                say(f"not undone: {exc}")
        raise


async def new_vm(
    api: Api, spec: VmSpec, name: str, volumes: dict[int, str], say: Say
) -> str:
    """Deploy a stopped VM like `spec` under `name`, with `volumes` (device id
    → volume) in place of the empty disks it is deployed with. Returns its id.
    A VM that does not get its disks is left as it is."""
    params = {
        "zoneid": spec.zone,
        "serviceofferingid": spec.offering,
        "templateid": spec.template,
        "name": name,
        "displayname": name,
        "startvm": "false",
        **spec.owner,
    }
    if spec.networks:
        params["networkids"] = ",".join(spec.networks)
    if spec.security_groups:
        params["securitygroupids"] = ",".join(spec.security_groups)
    if spec.boot_type and spec.boot_mode:
        params |= {"boottype": spec.boot_type, "bootmode": spec.boot_mode}
    if spec.keypairs:
        params["keypairs"] = spec.keypairs
    params |= {f"details[0].{k}": v for k, v in spec.custom.items()}
    result = await api.job("deployVirtualMachine", **params)
    vm = result.get("virtualmachine")
    if not isinstance(vm, dict) or not isinstance(vm.get("id"), str):
        raise CloudStackError("deployVirtualMachine: reply names no VM")
    say(f"deployed {name} ({vm['id']}), not started")
    for own in await _volumes(api, vm):
        await api.job("detachVolume", id=own["id"])
        left = f"left detached: {own.get('name')} ({own['id']})"
        # Allocated: never written, as the VM has not run. Any other stays.
        if own.get("state") != "Allocated":
            say(left)
            continue
        try:
            await api.job("deleteVolume", id=own["id"])
        except CloudStackError as exc:
            say(f"{left}: {exc}")
    for device, volume in sorted(volumes.items()):
        await api.job(
            "attachVolume",
            id=volume,
            virtualmachineid=vm["id"],
            deviceid=str(device),
        )
        say(f"device {device}: attached {volume}")
    return vm["id"]
