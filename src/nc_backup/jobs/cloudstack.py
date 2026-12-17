"""`JobManager`'s CloudStack work: a restore handed over to CloudStack once its
disks are written, and the VM's description saved with each backup."""

from __future__ import annotations

import asyncio
import datetime
import os
import pathlib
import posixpath
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TextIO

from ..config import AppConfig, CloudStackServer, Cluster, Hypervisor, Vm
from ..hypervisor import discovery
from ..repository import catalog
from ..virtual_infrastructure import restore
from ..virtual_infrastructure.cloudstack import Api, CloudStackError
from .errors import JobError
from .rbd import Record, _Cancelled, _failed

if TYPE_CHECKING:
    from .manager import Job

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
    configs = {p.name: p for p in chain_dir.glob("vmconfig.*.xml")}
    try:
        config = (
            configs[f"vmconfig.{until}.xml"]
            if until
            else max(configs.values(), key=lambda p: p.stat().st_mtime)
        )
        saved = {d.dev: d.path for d in discovery.parse_disks(config.read_text())}
    except (KeyError, ValueError, OSError, ET.ParseError) as exc:
        raise ValueError(f"no usable VM definition saved with this backup: {exc}")
    backed_up = catalog.chain_disks(p.name for p in chain_dir.iterdir())
    names: dict[str, str] = {}
    for dev in disks or backed_up:
        name = posixpath.basename(saved.get(dev) or "")
        if dev not in backed_up or not catalog._components_safe(name):
            raise ValueError(f"disk '{dev}' is not in this backup")
        names[dev] = name
    return names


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
    ) -> CloudStackRestore:
        """Check a hand-over before any disk is written. Raises ValueError."""
        devices = [restore.device_id(dev) for dev in disks]
        if mode == "new_vm" and 0 not in devices:
            raise ValueError("this backup has no first disk for a new VM to boot from")
        server = server_of(cluster, cfg)
        zone = cluster.cloudstack.zone
        try:
            async with Api(server, timeout=cfg.config.runner.discovery_timeout) as api:
                live = await api.vm(vm.uuid)
                pools = await api.list("listStoragePools", "storagepool")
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
        spec = restore.vm_spec(live) if live is not None else None
        if spec is None:
            spec = self._cloudstack_saved_spec(chain_dir)
        if mode == "replace":
            if live is None or live.get("zonename") != zone:
                raise ValueError(
                    f"zone '{zone}' has no VM {vm.uuid} to replace disks of"
                )
            if live.get("state") != "Stopped":
                raise ValueError(
                    f"the VM is {live.get('state')}: stop it in CloudStack first"
                )
        if mode == "new_vm" and (spec is None or spec.zone_name != zone):
            raise ValueError(
                f"neither CloudStack nor this backup describes the VM in zone '{zone}'"
            )
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
        base = spec.name if spec is not None else vm.name or vm.uuid
        return CloudStackRestore(
            server=server,
            mode=mode,
            uuid=vm.uuid,
            hv=hv,
            name=f"{base[:_NAME_ROOM]}-restored-{stamp}",
            owner=spec.owner if spec is not None else {},
            spec=spec,
            disks=disks,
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
            self._rbd_say(job, log_file, f"[nc-backup] CloudStack: {line}")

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
                    await restore.new_vm(api, plan.spec, plan.name, volumes, say)
        except CloudStackError as exc:
            kept = f"; imported volumes are kept: {', '.join(volumes.values())}"
            raise JobError(f"CloudStack: {exc}{kept if volumes else ''}") from None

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
            self._rbd_say(
                job,
                log_file,
                f"[nc-backup] CloudStack: VM description not saved: {exc}",
            )
