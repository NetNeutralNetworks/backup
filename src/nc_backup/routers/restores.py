"""Restores: one VM, a check without queuing, a batch, and what a restore
point holds.
"""

from __future__ import annotations

import enum
import uuid as uuidlib
import xml.etree.ElementTree as ET
from http import HTTPStatus
from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, Field, IPvAnyAddress, model_validator

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Cluster, Vm
from ..hypervisor import discovery, nics
from ..jobs import cloudstack as cs_jobs
from ..jobs.changes import Changes, NicChoice
from ..jobs.errors import JobError, RestoreRefused
from ..jobs.job import Job
from ..repository import catalog
from ..virtual_infrastructure.restore import VmSpec
from .errors import errors
from .common import (
    RequestModel,
    ChainComponent,
    VmUuid,
    VmUuidField,
    audit,
    effective,
    find_vm,
    index_by,
    orphan_vm,
    resolve_chain_repo,
    strip_commands_unless_exposed,
)
from .jobs import JobRecord

router = APIRouter(
    prefix="/api/v1",
    tags=["restores"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


class RestoreMode(str, enum.Enum):
    FILES_ONLY = "files_only"
    DEFINE = "define"
    # A CloudStack zone's: the disks as volumes, those in place of the VM's
    # own disks, or as the disks of a new VM.
    VOLUMES = "volumes"
    REPLACE = "replace"
    NEW_VM = "new_vm"


# A CloudStack id, as the canonical string.
CsId = Annotated[uuidlib.UUID, AfterValidator(str)]
# A libvirt domain, network or bridge name: never read as an option or a path.
_NAME = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class RestoreOwner(RequestModel):
    """Who a restored VM or volume belongs to in CloudStack: an account of a
    domain, or a project."""

    domain: CsId | None = None
    account: str | None = Field(None, min_length=1, max_length=255)
    project: CsId | None = None

    @model_validator(mode="after")
    def _one_owner(self) -> Self:
        account = self.account is not None and self.domain is not None
        if account == (self.project is not None) or (
            not account and (self.account or self.domain)
        ):
            raise ValueError("give 'domain' and 'account', or 'project'")
        return self

    def params(self) -> dict[str, str]:
        if self.project is not None:
            return {"projectid": self.project}
        return {"account": self.account or "", "domainid": self.domain or ""}


class RestoreNic(RequestModel):
    """What becomes of one NIC of the VM backed up. A NIC not listed is left
    out of the restored VM."""

    nic: int = Field(ge=0, le=63, description="Its position, from 0.")
    network: str | None = Field(
        None,
        max_length=255,
        pattern=_NAME,
        description="A CloudStack network's id, or on a KVM cluster a libvirt "
        "network's name. Default: as it was.",
    )
    bridge: str | None = Field(
        None, max_length=15, pattern=_NAME, description="KVM cluster: a host bridge."
    )
    ip: IPvAnyAddress | None = Field(
        None, description="CloudStack: its address. Default: a new one."
    )
    keep_mac: bool = Field(False, description="Default: a new MAC address.")


class RestoreRequest(RequestModel):
    """What to restore, where, and how the result differs from the VM backed
    up. `mode` follows the target: `files_only` and `define` for a KVM
    cluster, `volumes`, `replace` and `new_vm` for a CloudStack zone. An
    option the mode can't apply is refused."""

    pool: str | None = Field(
        None,
        description="A listed libvirt storage pool; images land in "
        "`<pool>/<uuid>`. For a Ceph RBD chain: a libvirt rbd pool for the new "
        "images (default: the one for each disk's own Ceph pool). A zone's "
        "pools are those CloudStack lists for the host.",
    )
    pools: dict[Annotated[str, Field(pattern=r"^[a-z]{2,4}[a-z0-9]{0,6}$")], str] = (
        Field(
            {},
            description="The same for single disks, by target dev; `pool` "
            "takes the others.",
        )
    )
    rotation: ChainComponent | None = Field(
        None,
        description="The chain to restore from, with `chain`. Default: the latest.",
    )
    chain: ChainComponent | None = None
    repository: str | None = Field(
        None, description="Which repository, for a chain present in several."
    )
    until: str | None = Field(
        None, description="Point in time: restore up to this restore point."
    )
    target_cluster: str | None = Field(
        None, description="A KVM cluster or a zone. Default: the VM's own cluster."
    )
    target_hypervisor: str | None = Field(
        None, description="Default: the host running the VM, else the cluster's first."
    )
    mode: RestoreMode = Field(
        RestoreMode.DEFINE,
        description="KVM cluster: `files_only` writes the images, `define` also "
        "defines the VM. CloudStack: `volumes` imports the disks as volumes, "
        "`replace` puts them in place of the VM's own, `new_vm` deploys a VM "
        "from them.",
    )
    redefine: bool = Field(
        False,
        description="KVM cluster: define over the original domain name. "
        "Default: an isolated copy.",
    )
    disks: list[str] = Field(
        [],
        description="Only these target devs; empty is all. Not for `define` "
        "or `new_vm`.",
    )
    name: str | None = Field(
        None,
        max_length=128,
        pattern=_NAME,
        description="Of the VM defined or deployed, or its volumes: `define`, "
        "`new_vm`, `volumes`. Default: `<name>-restored-<timestamp>`.",
    )
    owner: RestoreOwner | None = Field(
        None,
        description="CloudStack, `new_vm` and `volumes`. Default: the original owner.",
    )
    offering: CsId | None = Field(
        None,
        description="CloudStack, `new_vm`: the compute offering. Default: as it was.",
    )
    template: CsId | None = Field(
        None,
        description="CloudStack, `new_vm`: the template the VM gets its OS type "
        "from. Default: as it was.",
    )
    nics: list[RestoreNic] | None = Field(
        None,
        max_length=64,
        description="`define` and `new_vm`. Default: every NIC as it was, with "
        "new addresses.",
    )
    start: bool = Field(
        False,
        description="Start the new VM once it has its disks: `define` without "
        "`redefine`, and `new_vm`.",
    )

    def changes(self) -> Changes:
        return Changes(
            name=self.name,
            owner=self.owner.params() if self.owner else None,
            offering=self.offering,
            template=self.template,
            pools=self.pools,
            nics=None
            if self.nics is None
            else tuple(
                NicChoice(n.nic, n.network, n.bridge, n.ip and str(n.ip), n.keep_mac)
                for n in self.nics
            ),
            start=self.start,
        )

    def submit(self) -> dict[str, Any]:
        """As `JobManager.submit_restore` takes it."""
        return {
            "pool": self.pool,
            "rotation": self.rotation,
            "chain": self.chain,
            "repository": self.repository,
            "until": self.until,
            "target_hypervisor": self.target_hypervisor,
            "mode": self.mode.value,
            "redefine": self.redefine,
            "disks": self.disks,
            "changes": self.changes(),
        }


class RestoreCheck(BaseModel):
    ok: bool
    error: str | None = None  # why the restore would be refused
    hypervisor: str | None = None  # the host it would run on


class BatchRestore(RestoreRequest):
    uuid: VmUuidField


class BatchRestoreRequest(RequestModel):
    restores: list[BatchRestore] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _no_overwrite(self) -> Self:
        uuids = [r.uuid for r in self.restores]
        if len(set(uuids)) != len(uuids):
            raise ValueError("a VM is listed twice")
        for r in self.restores:
            if r.redefine or r.mode is RestoreMode.REPLACE:
                raise ValueError("a batch restore never replaces a VM or its disks")
        return self


class BatchRestoreResult(BaseModel):
    jobs: list[JobRecord]


class SourceDisk(BaseModel):
    dev: str
    format: str  # qcow2 | raw | …
    path: str | None  # of a file or block disk
    ceph_pool: str | None  # of a Ceph RBD disk
    image: str | None


class RestoreSource(BaseModel):
    """What a restore point holds, for choosing where it goes."""

    name: str | None
    engine: str  # virtnbd | rbd
    disks: list[SourceDisk]
    nics: list[nics.Nic]  # as libvirt had them, in the definition's order
    # A zone's VM as a restore into `target_cluster` takes it: from CloudStack
    # while it has the VM, else as saved with the chain.
    cloudstack: VmSpec | None


def _restore_target_vm(
    state: Any,
    uuid: str,
    target_cluster: str | None,
    target_hypervisor: str | None,
) -> tuple[Cluster, Vm]:
    """Resolve (target cluster, vm) for a restore or pool listing of `uuid`.

    An explicit `target_cluster` picks where the restore lands, so a VM can be
    restored onto a cluster other than its own; the vm's identity (name/raw)
    still comes from its config entry or, for an orphan, its backup metadata.

    Without `target_cluster`: a configured VM uses its own cluster; an orphan
    (gone from config) borrows one via an unambiguous `target_hypervisor`.
    Raises HTTPException per the API contract.
    """
    clusters = effective(state).clusters
    found = find_vm(effective(state), uuid)
    home, vm = found if found is not None else (None, orphan_vm(state, uuid))

    if target_cluster is not None:
        idx = index_by(clusters, "name", target_cluster)
        if idx < 0:
            raise HTTPException(
                HTTPStatus.BAD_REQUEST, f"unknown cluster '{target_cluster}'"
            )
        return clusters[idx], vm
    if home is not None:
        return home, vm

    # Orphan without an explicit cluster: borrow one via the target hypervisor.
    if not target_hypervisor:
        raise HTTPException(
            400,
            "restoring an orphaned VM requires 'target_cluster' or 'target_hypervisor'",
        )
    matches = [
        (c, h) for c in clusters for h in c.hypervisors if h.name == target_hypervisor
    ]
    if not matches:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"unknown hypervisor '{target_hypervisor}'"
        )
    if len(matches) > 1:
        raise HTTPException(
            409,
            f"hypervisor name '{target_hypervisor}' exists in multiple clusters: "
            f"{', '.join(c.name for c, _ in matches)}",
        )
    return matches[0][0], vm


@router.post(
    "/vms/{uuid}/restore",
    response_model=JobRecord,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(400, 409),
)
async def trigger_restore(
    request: Request,
    uuid: VmUuid,
    body: RestoreRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.RESTORE_RUN)),
) -> Any:
    """Restore a VM's backup chain onto a hypervisor; 409 if busy.

    Images are reconstructed under `<pool target path>/<uuid>` on the target
    hypervisor — never an arbitrary caller-supplied path. `pool` must be one of
    `GET /clusters/{cluster}/hypervisors/{hypervisor}/pools`. `target_cluster`
    restores onto a cluster other than the VM's own (default: its own). Also
    restores *orphans* (backups on disk whose VM was deleted from config),
    which require an explicit
    `target_cluster` or `target_hypervisor`. The restored domain is isolated by
    default: it is defined under a unique `<name>-restored-<timestamp>` name so
    repeated restores don't clash. `redefine` overwrites the original name.
    A domain is defined, not started, unless `start` asks for a new one to be.

    A Ceph RBD chain is restored into new images, `<image>-restored-<timestamp>`,
    in each disk's original Ceph pool or in that of `pool`, a libvirt rbd pool
    from `…/pools?kind=rbd`; an existing image is never written to. `pool` is
    required for any other chain. Either way the target hypervisor must have
    an active libvirt storage pool for where the images go, or the job fails
    before anything is written.

    Returns once the restore is queued: the hypervisor and CloudStack are asked
    in the job, which fails with the reason when they refuse it.

    A CloudStack zone defines no domain. There `mode` is `files_only`, or the
    disks are handed to CloudStack: `volumes` imports each as a volume of the
    VM's owner, `replace` attaches those in place of the stopped VM's own
    volumes, which stay detached, and `new_vm` deploys a VM like the original
    on them, started only with `start`.
    """
    state = request.app.state
    cluster, vm = _restore_target_vm(
        state, uuid, body.target_cluster, body.target_hypervisor
    )
    try:
        job = await state.jobs.submit_restore(
            cluster,
            vm,
            requested_by=ident.subject,
            accepted=lambda job: audit(
                state,
                ident,
                "job.restore.start",
                target=uuid,
                detail=(
                    f"job={job.id} mode={body.mode.value} pool={body.pool} "
                    f"target={cluster.name}/{body.target_hypervisor or '-'}"
                    f"{' start' if body.start else ''}"
                ),
            ),
            **body.submit(),
        )
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, str(exc))
    return strip_commands_unless_exposed(state, job.summary())


@router.post(
    "/vms/{uuid}/restore/check",
    response_model=RestoreCheck,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
    responses=errors(400, 409),
)
async def check_restore(request: Request, uuid: VmUuid, body: RestoreRequest) -> Any:
    """Whether `POST /vms/{uuid}/restore` with this body would start: the
    request, the chain, the target hypervisor with its pools and networks and,
    for a hand-over, CloudStack are checked as the job checks them. Nothing is
    queued or written. A VM that is busy is not refused here."""
    state = request.app.state
    cluster, vm = _restore_target_vm(
        state, uuid, body.target_cluster, body.target_hypervisor
    )
    try:
        job = await state.jobs.submit_restore(
            cluster, vm, dry_run=True, **body.submit()
        )
    except (ValueError, JobError) as exc:
        return {"ok": False, "error": str(exc).removeprefix("failed to start: ")}
    return {"ok": True, "hypervisor": job.hypervisor}


@router.post(
    "/restores/batch",
    response_model=BatchRestoreResult,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(400, 404, 409),
)
async def batch_restore(
    request: Request,
    body: BatchRestoreRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.RESTORE_RUN)),
) -> Any:
    """Queue one restore per VM, each with its own `RestoreRequest`, all or
    none. No VM or disk is replaced: `redefine` and mode `replace` are refused.
    Every VM is reserved and every request checked as `POST /vms/{uuid}/restore`
    checks it before any is queued: 409 names a VM that is busy, 400 one whose
    request is refused."""
    state = request.app.state
    targets = [
        _restore_target_vm(state, r.uuid, r.target_cluster, r.target_hypervisor)
        for r in body.restores
    ]

    def audited(jobs: list[Job]) -> None:
        for job, (cluster, _), r in zip(jobs, targets, body.restores):
            audit(
                state,
                ident,
                "job.restore.start",
                target=r.uuid,
                detail=f"job={job.id} mode={r.mode.value} batch target={cluster.name}"
                f"{' start' if r.start else ''}",
            )

    try:
        jobs = await state.jobs.submit_restores(
            [(c, vm, r.submit()) for (c, vm), r in zip(targets, body.restores)],
            requested_by=ident.subject,
            accepted=audited,
        )
    except RestoreRefused as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, f"VM {exc.uuid}: {exc}")
    return {
        "jobs": [strip_commands_unless_exposed(state, job.summary()) for job in jobs]
    }


@router.get(
    "/vms/{uuid}/backups/{rotation}/{chain}/source",
    response_model=RestoreSource,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
    responses=errors(400, 409),
)
async def restore_source(
    request: Request,
    uuid: VmUuid,
    rotation: ChainComponent,
    chain: ChainComponent,
    repository: str | None = None,
    until: str | None = None,
    target_cluster: str | None = None,
) -> Any:
    """What a restore point holds: the VM's name, disks and NICs from the
    definition saved with it (`until`: that restore point's, default the
    newest), and for a restore into zone `target_cluster` (default: the VM's
    own cluster) the VM as CloudStack describes it. A NIC's position here is
    its `nic` in a restore's `nics`."""
    state = request.app.state
    _, backup_dir = resolve_chain_repo(state, uuid, rotation, chain, repository)
    chain_dir = catalog.chain_path(backup_dir, uuid, rotation, chain)
    try:
        xml = catalog.saved_definition(chain_dir, until)
        saved = discovery.parse_disks(xml)
        found = nics.parse(xml)
        name = ET.fromstring(xml).findtext("name")
    except (ValueError, ET.ParseError) as exc:
        raise HTTPException(HTTPStatus.NOT_FOUND, str(exc))
    cfg = effective(state)
    home = find_vm(cfg, uuid)
    idx = index_by(cfg.clusters, "name", target_cluster) if target_cluster else -1
    cluster = cfg.clusters[idx] if idx >= 0 else home[0] if home else None
    spec = None
    if cluster is not None and cluster.cloudstack is not None:
        spec = await cs_jobs.vm_description(cluster, cfg, uuid, chain_dir)
    in_chain = set(catalog.chain_disks(p.name for p in chain_dir.iterdir()))
    return {
        "name": name,
        "engine": catalog.chain_engine(chain_dir),
        "disks": [
            {
                "dev": d.dev,
                "format": d.format,
                "path": d.path or None,
                "ceph_pool": d.rbd.pool if d.rbd else None,
                "image": d.rbd.name if d.rbd else None,
            }
            for d in saved
            if d.dev in in_chain
        ],
        "nics": found,
        "cloudstack": spec,
    }
