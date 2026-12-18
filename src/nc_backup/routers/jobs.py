"""Backup/restore triggers, VM location, job history and SSE streaming."""

from __future__ import annotations

import contextlib
import enum
import uuid as uuidlib
import xml.etree.ElementTree as ET
from http import HTTPStatus
from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse
from pydantic import AfterValidator, BaseModel, Field, IPvAnyAddress, model_validator

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Cluster, Vm
from ..hypervisor import discovery, nics
from ..jobs import cloudstack as cs_jobs
from ..jobs.changes import Changes, NicChoice
from ..jobs.errors import JobError
from ..repository import catalog
from ..virtual_infrastructure.restore import VmSpec
from .common import (
    ChainComponent,
    JobCommand,
    VmUuid,
    VmUuidField,
    VmUuidFilter,
    audit,
    effective,
    find_vm,
    index_by,
    repositories_for_uuid,
    resolve_chain_repo,
    sse_events,
    strip_commands_unless_exposed,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["jobs"],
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


class JobRecord(BaseModel):
    """One job, live or from history. History rows carry no `name` (the UI maps
    uuid → name itself); `commands` appears only in per-job detail, and only
    when `api.expose_commands` allows."""

    id: str
    uuid: str | None = None
    name: str | None = None
    cluster: str | None = None
    hypervisor: str | None = None
    kind: str | None = None
    level: str | None = None
    engine: str | None = None  # virtnbd | rbd; None when the job never got to it
    status: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    exit_code: int | None = None
    error: str | None = None
    requested_by: str | None = None
    chain_intact: bool | None = None
    commands: list[JobCommand] | None = None


class JobPage(BaseModel):
    jobs: list[JobRecord]
    next_cursor: str | None  # set on a full page; pass back for the next one


class CancelAck(BaseModel):
    status: str  # "cancelling"
    id: str


# A CloudStack id, as the canonical string.
CsId = Annotated[uuidlib.UUID, AfterValidator(str)]
# A libvirt domain, network or bridge name: never read as an option or a path.
_NAME = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class RestoreOwner(BaseModel):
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


class RestoreNic(BaseModel):
    """What becomes of one NIC of the VM backed up. A NIC not listed is left
    out of the restored VM."""

    nic: int = Field(ge=0, le=63)  # its position, from 0
    # A CloudStack network's id or a libvirt network's name. Default: as it was.
    network: str | None = Field(None, max_length=255, pattern=_NAME)
    bridge: str | None = Field(None, max_length=15, pattern=_NAME)  # KVM cluster
    ip: IPvAnyAddress | None = None  # CloudStack; default: a new address
    keep_mac: bool = False  # default: a new MAC address


class RestoreRequest(BaseModel):
    # A listed libvirt storage pool; images land in <pool>/<uuid>. For a Ceph
    # RBD chain: a libvirt rbd pool for the new images (default: the one for
    # each disk's own Ceph pool).
    pool: str | None = None
    # The same for single disks, by target dev; `pool` takes the others.
    pools: dict[Annotated[str, Field(pattern=r"^[a-z]{2,4}[a-z0-9]{0,6}$")], str] = {}
    rotation: ChainComponent | None = None  # chain to restore from; default = latest
    chain: ChainComponent | None = None
    repository: str | None = None  # disambiguates a chain present in several repos
    until: str | None = None  # point-in-time: restore up to this checkpoint
    target_cluster: str | None = None  # default: the VM's own cluster
    target_hypervisor: str | None = (
        None  # default: current owner, else first in cluster
    )
    mode: RestoreMode = RestoreMode.DEFINE
    redefine: bool = False  # define over the original domain name (default: isolated)
    # Restore just these target devs ([] = all). Not for define or new_vm.
    disks: list[str] = []
    # Of the VM defined or deployed, or its volumes. Default:
    # <name>-restored-<timestamp>.
    name: str | None = Field(None, max_length=128, pattern=_NAME)
    owner: RestoreOwner | None = None  # CloudStack; default: the original owner
    offering: CsId | None = None  # CloudStack compute offering; default: as it was
    # CloudStack template a new VM gets its OS type from; default: as it was.
    template: CsId | None = None
    # define and new_vm. None: every NIC as it was, with new addresses.
    nics: list[RestoreNic] | None = Field(None, max_length=64)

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


class BatchRestoreRequest(BaseModel):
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


def _orphan_vm(state: Any, uuid: str) -> Vm:
    """Build a Vm from an orphan's backup metadata (backups on disk, gone from
    config). Raises 404 if the uuid has no backups anywhere."""
    repos = repositories_for_uuid(state, uuid)  # every repo holding the orphan
    if not repos:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"unknown VM '{uuid}' and no backups on disk"
        )
    meta = catalog.read_meta(repos[0][1], uuid) or {}  # first repo's meta.json
    last_name = meta.get("name")
    return Vm(
        uuid=uuid,
        name=last_name if isinstance(last_name, str) else None,
        raw=bool(meta.get("raw", False)),
    )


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
    home, vm = found if found is not None else (None, _orphan_vm(state, uuid))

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


class VerifyRequest(BaseModel):
    rotation: ChainComponent | None = None  # chain to verify; default = latest
    chain: ChainComponent | None = None
    repository: str | None = None  # disambiguates a chain present in several repos


def _require_job(request: Request, job_id: str) -> None:
    """404 if a job is neither live nor in history. Runs as a dependency (before the
    SSE stream starts) so the 404 is a real response, not an error mid-stream."""
    jobs = request.app.state.jobs
    if jobs.get(job_id) is None and jobs.record(job_id) is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")


@router.get("/jobs", response_model=JobPage, response_model_exclude_unset=True)
def list_jobs(
    request: Request,
    status: str | None = Query(None, description="Filter by job status."),
    kind: str | None = Query(
        None, description="Filter by job kind (backup/restore/verify/mount)."
    ),
    uuid: VmUuidFilter = None,
    since: str | None = Query(
        None, description="Only jobs created at/after this ISO 8601 time."
    ),
    until: str | None = Query(
        None, description="Only jobs created at/before this ISO 8601 time."
    ),
    limit: int = Query(50, ge=1, le=500, description="Max rows (newest first)."),
    cursor: str | None = Query(
        None, description="Keyset pagination cursor from a prior page."
    ),
) -> dict[str, Any]:
    """Global job history, newest first; filter + keyset-paginate via query params.

    Filter by VM with `?uuid=<vm-uuid>`. A full page carries `next_cursor` —
    pass it back to fetch the next (older) page."""
    rows = request.app.state.jobs.history(
        status=status,
        kind=kind,
        uuid=uuid,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
    )
    next_cursor = None
    if len(rows) == limit:  # a full page — there may be more
        last = rows[-1]
        next_cursor = f"{last['created_at']}|{last['id']}"
    return {"jobs": rows, "next_cursor": next_cursor}


@router.get("/jobs/stream", response_class=EventSourceResponse)
async def stream_jobs(request: Request) -> Any:
    """SSE of global job lifecycle events (queued/started/finished)."""
    # Registered before `/jobs/{job_id}` so the static path isn't read as a job id.
    async with contextlib.aclosing(request.app.state.jobs.events()) as events:
        async for event in events:
            yield event


# exclude_unset: history rows carry no `name`, and `commands` is stripped when
# `api.expose_commands` is off — absent keys must stay absent, not become null.
@router.get(
    "/jobs/{job_id}", response_model=JobRecord, response_model_exclude_unset=True
)
def get_job(request: Request, job_id: str) -> Any:
    """Get one job (live or from history), incl. executed commands; 404 if unknown."""
    state = request.app.state
    record = state.jobs.record(job_id)
    if record is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    return strip_commands_unless_exposed(state, record)


@router.post(
    "/jobs/{job_id}/cancel", response_model=CancelAck, status_code=HTTPStatus.ACCEPTED
)
async def cancel_job(
    request: Request,
    job_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.JOB_CANCEL)),
) -> Any:
    """Request cancellation of a running job; 404 unknown, 409 already finished."""
    result = await request.app.state.jobs.cancel(job_id)
    if result is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    if result is False:
        raise HTTPException(HTTPStatus.CONFLICT, f"job '{job_id}' has already finished")
    job = request.app.state.jobs.get(job_id)
    audit(
        request.app.state,
        ident,
        "job.cancel",
        target=job_id,
        detail=f"{job.kind} of {job.uuid}" if job is not None else None,
    )
    return {"status": "cancelling", "id": job_id}


@router.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
def get_job_log(request: Request, job_id: str, offset: int = Query(0, ge=0)) -> str:
    """Stored log text for a job; `?offset=` returns from that char (poll fallback)."""
    text = request.app.state.jobs.read_log(job_id)
    if text is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    return text[offset:]


@router.get(
    "/jobs/{job_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_require_job)],
)
async def stream_job(request: Request, job_id: str) -> Any:
    """SSE of a job's output + status: live if running, else replay from disk.

    Each yielded dict is JSON-encoded by FastAPI into a `data:` line, so the wire
    payload is `data: {"type": ..., "data": ...}`.
    """
    state = request.app.state
    job = state.jobs.get(job_id)
    source = (
        state.jobs.event_stream(job) if job is not None else state.jobs.replay(job_id)
    )
    async with contextlib.aclosing(sse_events(state, source)) as events:
        async for event in events:
            yield event


@router.post(
    "/vms/{uuid}/restore",
    response_model=JobRecord,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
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
    volumes, which stay detached, and `new_vm` deploys a VM like the original,
    not started, on them.
    """
    state = request.app.state
    cluster, vm = _restore_target_vm(
        state, uuid, body.target_cluster, body.target_hypervisor
    )
    try:
        job = await state.jobs.submit_restore(
            cluster, vm, requested_by=ident.subject, **body.submit()
        )
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, str(exc))
    audit(
        state,
        ident,
        "job.restore.start",
        target=uuid,
        detail=(
            f"job={job.id} mode={body.mode.value} pool={body.pool} "
            f"target={cluster.name}/{body.target_hypervisor or '-'}"
        ),
    )
    return strip_commands_unless_exposed(state, job.summary())


@router.post(
    "/vms/{uuid}/restore/check",
    response_model=RestoreCheck,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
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
)
async def batch_restore(
    request: Request,
    body: BatchRestoreRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.RESTORE_RUN)),
) -> Any:
    """Queue one restore per VM, each with its own `RestoreRequest`. No VM or
    disk is replaced: `redefine` and mode `replace` are refused. Every request
    is checked as `POST /vms/{uuid}/restore` checks it before any is queued;
    409 names a VM that is busy."""
    state = request.app.state
    targets = [
        _restore_target_vm(state, r.uuid, r.target_cluster, r.target_hypervisor)
        for r in body.restores
    ]
    try:
        for (cluster, vm), r in zip(targets, body.restores):
            await state.jobs.check_restore_request(cluster, vm, **r.submit())
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, f"VM {r.uuid}: {exc}")
    jobs = []
    for (cluster, vm), r in zip(targets, body.restores):
        try:
            job = await state.jobs.submit_restore(
                cluster, vm, requested_by=ident.subject, **r.submit()
            )
        except ValueError as exc:  # changed since the check
            raise HTTPException(HTTPStatus.BAD_REQUEST, f"VM {r.uuid}: {exc}")
        audit(
            state,
            ident,
            "job.restore.start",
            target=r.uuid,
            detail=f"job={job.id} mode={r.mode.value} batch target={cluster.name}",
        )
        jobs.append(strip_commands_unless_exposed(state, job.summary()))
    return {"jobs": jobs}


@router.get(
    "/vms/{uuid}/backups/{rotation}/{chain}/source",
    response_model=RestoreSource,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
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


@router.post(
    "/vms/{uuid}/verify",
    response_model=JobRecord,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
)
async def trigger_verify(
    request: Request,
    uuid: VmUuid,
    body: VerifyRequest | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Verify a VM's backup chain against its checksums; default = latest. 409 if busy.

    Works for orphaned backups too (VM removed from config but data on disk).
    """
    state = request.app.state
    body = body or VerifyRequest()
    found = find_vm(effective(state), uuid)
    if found is not None:
        cluster, vm = found
    else:
        cluster, vm = Cluster(name="(orphan)"), _orphan_vm(state, uuid)
    try:
        job = await state.jobs.submit_verify(
            cluster,
            vm,
            rotation=body.rotation,
            chain=body.chain,
            repository=body.repository,
            requested_by=ident.subject,
        )
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, str(exc))
    audit(state, ident, "job.verify.start", target=uuid, detail=f"job={job.id}")
    return strip_commands_unless_exposed(state, job.summary())
