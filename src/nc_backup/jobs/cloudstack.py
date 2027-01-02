"""`JobManager`'s CloudStack work: a restore handed over to CloudStack once its
disks are written, and the VM's description saved with each backup."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import os
import pathlib
import posixpath
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TextIO

from ..config import AppConfig, CloudStackServer, Cluster, Hypervisor, Vm
from ..hypervisor import discovery, nics
from ..repository import catalog
from ..virtual_infrastructure import lookup, restore
from ..virtual_infrastructure.cloudstack import Api, CloudStackError
from .changes import HOST_NAME, Changes, NicChoice
from .errors import JobError
from .rbd import Record, _Cancelled, _failed

if TYPE_CHECKING:
    from .job import Job

# Restore modes that end in CloudStack: the disks as volumes, those in place
# of the VM's own disks, or as the disks of a new VM.
MODES = ("volumes", "replace", "new_vm")
_NAME_ROOM = 38  # of a VM name's 63 characters, before `-restored-<stamp>`


@dataclass
class CloudStackRestore:
    """What a restore hands over to CloudStack. Set at submit, in memory only."""

    server: CloudStackServer
    mode: str
    uuid: str
    hv: Hypervisor
    name: str  # of the new VM; with its dev, of a disk's volume
    owner: dict[str, str]  # of the volumes
    spec: restore.VmSpec | None
    # target dev → its storage pool and the image or file name in it
    disks: dict[str, tuple[str, str]]
    # restored file → the name its pool lists it under
    staged: dict[pathlib.Path, pathlib.Path] = field(default_factory=dict)
    changes: restore.Changes | None = None  # where a new VM differs from `spec`
    start: bool = False  # the new VM, once it has its disks


def server_of(cluster: Cluster, cfg: AppConfig) -> CloudStackServer:
    zone = cluster.cloudstack
    for server in cfg.virtual_infrastructure:
        if zone is not None and server.name == zone.server:
            return server
    raise ValueError(f"cluster '{cluster.name}' is not a CloudStack zone")


def restored_files(
    chain_dir: pathlib.Path, until: str | None, disks: list[str]
) -> dict[str, str]:
    """Target dev → the file name virtnbdrestore gives its disk: that of its
    source in the definition saved with the restore point."""
    try:
        xml = catalog.saved_definition(chain_dir, until)
        saved = {d.dev: d.path for d in discovery.parse_disks(xml)}
    except ET.ParseError as exc:
        raise ValueError(f"no usable VM definition saved with this backup: {exc}")
    backed_up = catalog.chain_disks(p.name for p in chain_dir.iterdir())
    names: dict[str, str] = {}
    for dev in disks or backed_up:
        name = posixpath.basename(saved.get(dev) or "")
        if dev not in backed_up or not catalog._components_safe(name):
            raise ValueError(f"disk '{dev}' is not in this backup")
        names[dev] = name
    return names


async def vm_description(
    cluster: Cluster, cfg: AppConfig, uuid: str, chain_dir: pathlib.Path
) -> restore.VmSpec | None:
    """A zone's VM as a restore takes it: from CloudStack while it has the VM,
    else as saved with the chain."""
    timeout = cfg.config.runner.discovery_timeout
    try:
        async with Api(server_of(cluster, cfg), timeout=timeout) as api:
            live = await api.vm(uuid)
    except CloudStackError:
        live = None
    spec = restore.vm_spec(live) if live is not None else None
    return spec or CloudStackJobsMixin._cloudstack_saved_spec(chain_dir)


async def _check_owner(api: Api, owner: dict[str, str]) -> None:
    """Raises ValueError for an account or project CloudStack does not list."""
    if "projectid" in owner:
        found = await api.list("listProjects", "project", id=owner["projectid"])
        what = f"project {owner['projectid']}"
    else:
        found = await api.list(
            "listAccounts", "account", name=owner["account"], domainid=owner["domainid"]
        )
        found = [a for a in found if a.get("name") == owner["account"]]
        what = f"account '{owner['account']}' in domain {owner['domainid']}"
    if not found:
        raise ValueError(f"CloudStack has no {what}")


async def _never_had(
    api: Api,
    zone: str,
    vm: Vm,
    chain_dir: pathlib.Path,
    until: str | None,
    changes: Changes,
) -> restore.VmSpec:
    """A VM CloudStack does not describe, as a new VM in zone `zone` takes it:
    its NICs and firmware from the definition saved with the restore point,
    the rest from `changes`. Raises ValueError."""
    if not (changes.owner and changes.offering and changes.template):
        raise ValueError(
            "CloudStack does not describe this VM: a new VM takes 'owner', "
            "'offering' and 'template'"
        )
    xml = catalog.saved_definition(chain_dir, until)
    try:
        root, saved = ET.fromstring(xml), nics.parse(xml)
    except ET.ParseError as exc:
        raise ValueError(f"no usable VM definition saved with this backup: {exc}")
    zones = {z.get("name"): z.get("id") for z in await api.list("listZones", "zone")}
    if not isinstance(zones.get(zone), str):
        raise ValueError(f"CloudStack has no zone '{zone}'")
    loader = root.find("os/loader")
    secure = root.find("os/firmware/feature[@name='secure-boot']")
    uefi = root.find("os[@firmware='efi']") is not None or (
        loader is not None and loader.get("type") == "pflash"
    )
    secure_boot = (loader is not None and loader.get("secure") == "yes") or (
        secure is not None and secure.get("enabled") == "yes"
    )
    return restore.VmSpec(
        name=vm.name or vm.uuid,
        zone=zones[zone],
        zone_name=zone,
        offering=changes.offering,
        template=changes.template,
        nics=[restore.Nic(network="", mac=n.mac) for n in saved],
        boot_type="UEFI" if uefi else None,
        boot_mode=("SECURE" if secure_boot else "LEGACY") if uefi else None,
    )


async def _new_vm_changes(
    api: Api, zone: str, spec: restore.VmSpec, changes: Changes, exists: bool
) -> restore.Changes | None:
    """Where the new VM in zone `zone` differs from `spec`, checked against
    CloudStack; None when it does not. `exists`: CloudStack still has the VM,
    which holds its addresses. Raises ValueError."""
    moved = spec.zone_name != zone
    asked = changes.owner or changes.offering or changes.template
    if not (moved or asked or changes.nics is not None):
        return None
    made = restore.Changes(
        owner=changes.owner, offering=changes.offering, template=changes.template
    )
    owner = changes.owner or spec.owner
    if moved:
        zones = {
            z.get("name"): z.get("id") for z in await api.list("listZones", "zone")
        }
        if spec.zone_name not in zones or not isinstance(zones.get(zone), str):
            # Its template and offering are another server's.
            raise ValueError(
                f"this server has no zone '{spec.zone_name}', which the VM was in"
            )
        made.zone = zones[zone]
    if changes.offering:
        offering = next(
            (o for o in await lookup.offerings(api) if o.id == changes.offering), None
        )
        if offering is None:
            raise ValueError(f"CloudStack has no compute offering {changes.offering}")
        if offering.custom and not (offering.id == spec.offering and spec.custom):
            raise ValueError(
                f"compute offering '{offering.name}' takes a CPU and memory size: "
                "a restore gives those of the VM's own offering only"
            )
    if changes.template:
        listed = await lookup.templates(api, zone, owner)
        if all(t.id != changes.template for t in listed):
            raise ValueError(
                f"template {changes.template} is not one its owner can deploy in "
                f"zone '{zone}'"
            )
    if not (moved or changes.owner or changes.nics is not None):
        return made
    usable = {n.id: n for n in await lookup.networks(api, zone, owner)}
    saved = spec.saved_nics
    chosen = changes.nics
    if chosen is None:
        chosen = tuple(NicChoice(i) for i in range(len(saved)))
    made.nics = []
    for choice in chosen:
        label = f"NIC {choice.nic + 1}"
        if choice.nic >= len(saved):
            raise ValueError(f"the VM has no {label}")
        was = saved[choice.nic]
        if not (choice.network or was.network):
            raise ValueError(f"{label}: choose a network")
        network = usable.get(choice.network or was.network)
        if network is None:
            raise ValueError(
                f"{label}: network {choice.network or was.network} is not one its "
                f"owner can use in zone '{zone}'"
            )
        if choice.ip and network.cidr:
            if ipaddress.ip_address(choice.ip) not in ipaddress.ip_network(
                network.cidr, strict=False
            ):
                raise ValueError(
                    f"{label}: {choice.ip} is not in {network.cidr} of network "
                    f"'{network.name}'"
                )
        if choice.keep_mac and not was.mac:
            raise ValueError(f"no MAC address is saved for {label}")
        # CloudStack refuses these only once the disks are imported.
        if exists and network.id == was.network:
            for held in (choice.keep_mac and was.mac, choice.ip == was.ip and was.ip):
                if held:
                    raise ValueError(
                        f"{label}: the VM still has {held} on network '{network.name}'"
                    )
        made.nics.append(
            restore.Nic(
                network=network.id,
                ip=choice.ip,
                mac=was.mac if choice.keep_mac else None,
            )
        )
    return made


class CloudStackJobsMixin:
    """`JobManager`'s CloudStack work. Not usable on its own."""

    async def _cloudstack_restore_plan(
        self,
        cluster: Cluster,
        vm: Vm,
        hv: Hypervisor,
        mode: str,
        chain_dir: pathlib.Path,
        cfg: AppConfig,
        disks: dict[str, tuple[str, str]],
        changes: Changes,
        until: str | None,
    ) -> CloudStackRestore:
        """Check a hand-over before any disk is written. Raises ValueError."""
        devices = [restore.device_id(dev) for dev in disks]
        if mode == "new_vm" and 0 not in devices:
            raise ValueError("this backup has no first disk for a new VM to boot from")
        if mode != "volumes" and len(set(devices)) != len(devices):
            raise ValueError("two disks of this backup take one CloudStack device id")
        server = server_of(cluster, cfg)
        zone = cluster.cloudstack.zone
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
        deploy: restore.Changes | None = None
        try:
            async with Api(server, timeout=cfg.config.runner.discovery_timeout) as api:
                live = await api.vm(vm.uuid)
                pools = await api.list("listStoragePools", "storagepool")
                spec = restore.vm_spec(live) if live is not None else None
                exists = spec is not None
                if spec is None:
                    spec = self._cloudstack_saved_spec(chain_dir)
                base = spec.name if spec is not None else vm.name or vm.uuid
                name = changes.name or f"{base[:_NAME_ROOM]}-restored-{stamp}"
                owner = changes.owner or (spec.owner if spec is not None else {})
                if changes.owner:
                    await _check_owner(api, changes.owner)
                if mode == "new_vm":
                    if not HOST_NAME.match(name):
                        raise ValueError(
                            f"'{name}' is no CloudStack name: give a 'name'"
                        )
                    if spec is None:
                        spec = await _never_had(
                            api, zone, vm, chain_dir, until, changes
                        )
                    deploy = await _new_vm_changes(api, zone, spec, changes, exists)
                    if (spec.boot_type or "").upper() == "UEFI" and not any(
                        h.get("zonename") == zone and h.get("ueficapability") is True
                        for h in await api.list("listHosts", "host", type="Routing")
                    ):
                        raise ValueError(
                            f"the VM boots with UEFI, and zone '{zone}' has no host "
                            "CloudStack starts a UEFI VM on"
                        )
                    if changes.name and any(
                        v.get("name") == name
                        for v in await api.list(
                            "listVirtualMachines", "virtualmachine", name=name, **owner
                        )
                    ):
                        raise ValueError(f"its owner already has a VM named '{name}'")
        except CloudStackError as exc:
            raise ValueError(f"CloudStack server '{server.name}': {exc}") from None
        usable = {
            p.get("id")
            for p in pools
            if p.get("zonename") == zone and p.get("state") == "Up"
        }
        for storage, _ in disks.values():
            if storage not in usable:
                raise ValueError(
                    f"storage pool '{storage}' is not an Up pool of zone '{zone}'"
                )
        if mode == "replace":
            if live is None or live.get("zonename") != zone:
                raise ValueError(
                    f"zone '{zone}' has no VM {vm.uuid} to replace disks of"
                )
            if live.get("state") != "Stopped":
                raise ValueError(
                    f"the VM is {live.get('state')}: stop it in CloudStack first"
                )
        return CloudStackRestore(
            server=server,
            mode=mode,
            uuid=vm.uuid,
            hv=hv,
            name=name,
            owner=owner,
            spec=spec,
            disks=disks,
            changes=deploy,
            start=changes.start,
        )

    @staticmethod
    def _cloudstack_saved_spec(chain_dir: pathlib.Path) -> restore.VmSpec | None:
        try:
            text = (chain_dir / restore.SPEC_FILE).read_text(encoding="utf-8")
            return restore.VmSpec.model_validate_json(text)
        except OSError, ValueError:
            return None

    def _cloudstack_place(
        self, hv: Hypervisor, src: pathlib.Path, dst: pathlib.Path, record: Record
    ) -> None:
        """Move a restored file to the name its pool lists. `ln` takes no name
        in use, so no file is written over."""
        for argv in (["ln", "--", str(src), str(dst)], ["rm", "--", str(src)]):
            result = self._rbd_exec(self._on_host(hv, argv), record)
            if result.returncode != 0:
                raise _failed(f"{argv[0]} {src.name}", result)

    async def _cloudstack_handover(
        self, job: Job, plan: CloudStackRestore, log_file: TextIO | None
    ) -> None:
        """After the disks are written: import each as a volume, then attach
        them as the mode asks. A failure leaves what exists and fails the job."""

        def say(line: str) -> None:
            self._say(job, log_file, f"[nc-backup] CloudStack: {line}")

        if job.status == "cancelling":
            return
        try:
            for src, dst in plan.staged.items():
                await self._rbd_thread(
                    job, self._cloudstack_place, plan.hv, src, dst, phase="restore"
                )
        except _Cancelled:
            return
        timeout = self._config().config.runner.discovery_timeout
        volumes: dict[int, str] = {}
        try:
            async with Api(plan.server, timeout=timeout) as api:
                for dev, (storage, path) in plan.disks.items():
                    name = f"{plan.name}-{dev}"
                    volume = await restore.import_volume(
                        api, storage=storage, path=path, name=name, owner=plan.owner
                    )
                    volumes[restore.device_id(dev)] = volume
                    say(f"{dev}: {path} is volume {name} ({volume})")
                if plan.mode == "replace":
                    await restore.replace_disks(api, plan.uuid, volumes, say)
                elif plan.mode == "new_vm" and plan.spec is not None:
                    deployed = await restore.new_vm(
                        api, plan.spec, plan.name, volumes, say, plan.changes
                    )
                    # A restore cancelled meanwhile leaves its VM as deployed.
                    if plan.start and job.status == "running":
                        await self._cloudstack_start(api, job, plan.name, deployed)
                        say(f"started {plan.name}")
        except CloudStackError as exc:
            kept = f"; imported volumes are kept: {', '.join(volumes.values())}"
            raise JobError(f"CloudStack: {exc}{kept if volumes else ''}") from None

    @staticmethod
    async def _cloudstack_start(api: Api, job: Job, name: str, vm: str) -> None:
        """As `_start_defined`, for a VM CloudStack deployed."""
        if job.logged_error is not None:
            raise JobError(
                f"CloudStack: {name} ({vm}) is deployed, not started: the "
                f"restore reported an error: {job.logged_error}"
            )
        try:
            await api.job("startVirtualMachine", id=vm)
        except CloudStackError as exc:
            raise JobError(
                f"CloudStack: {name} ({vm}) is deployed, but did not start: {exc}"
            ) from None

    async def _cloudstack_save_spec(self, job: Job, log_file: TextIO | None) -> None:
        """Save a zone VM's description with its chain, for a new VM when
        CloudStack no longer has this one. A backup does not fail on it."""
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == job.cluster), None)
        if cluster is None or cluster.cloudstack is None or job.output_dir is None:
            return
        timeout = cfg.config.runner.discovery_timeout
        try:
            async with Api(server_of(cluster, cfg), timeout=timeout) as api:
                item = await api.vm(job.uuid)
            spec = restore.vm_spec(item) if item is not None else None
            if spec is None:
                raise ValueError("CloudStack does not describe this VM")
            path = job.output_dir / restore.SPEC_FILE
            tmp = path.with_name(f"{path.name}.tmp")
            await asyncio.to_thread(tmp.write_text, spec.model_dump_json(), "utf-8")
            os.replace(tmp, path)
        except (CloudStackError, ValueError, OSError) as exc:
            self._say(
                job,
                log_file,
                f"[nc-backup] CloudStack: VM description not saved: {exc}",
            )
