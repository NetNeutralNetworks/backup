"""Helpers shared by the API routers.

Routers reach app-wide state through `request.app.state` (set up by
`api.create_api_app`):

- `state.config` — the live AppConfig (a BackupServerConfig on a real server),
  as written: what CRUD reads and saves
- `state.inventory` — `effective()` is that config as it is backed up, with
  CloudStack hosts and the VMs protected by a rule filled in
- `state.config_path` — YAML file to persist to (None = read-only app)
- `state.config_lock` — serializes every config read-modify-write
- `state.jobs` — the JobManager
- `state.scheduler` — BackupScheduler when enabled, else None
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import pathlib
import sqlite3
import subprocess
import uuid as uuidlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from http import HTTPStatus
from typing import Annotated, Any

from fastapi import HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    ValidationError,
)
from starlette.datastructures import State

from .. import config_store
from ..repository import catalog
from ..hypervisor import discovery
from ..config import (
    AppConfig,
    BackupRepository,
    Cluster,
    Hypervisor,
    Vm,
    masked_secret_fields,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from ..jobs.rbd import rbd_disks
from ..auth.security import CallerIdentity

logger = logging.getLogger(__name__)


# Declared as `uuid.UUID` so pydantic parses it (422 on junk, `format: uuid` in the
# schema), then handed on as the canonical string — matching `config.DomainUUID`,
# for the reasons given there. One conversion point, so nothing past the boundary
# ever compares a UUID against a str.

# Shared path parameter (`/vms/{uuid}/...` routes).
VmUuid = Annotated[
    uuidlib.UUID,
    AfterValidator(str),
    Path(description="Canonical UUID of the target VM (8-4-4-4-12 form)."),
]

# Same, as an optional collection filter (`?uuid=`).
VmUuidFilter = Annotated[
    uuidlib.UUID | None,
    AfterValidator(lambda u: None if u is None else str(u)),
    Query(description="Filter to a single VM by its canonical UUID."),
]

# Same, for request-body fields carrying a VM UUID (the serializer matches the
# runtime str, so echoing a request model back never warns).
VmUuidField = Annotated[
    uuidlib.UUID, AfterValidator(str), PlainSerializer(str, return_type=str)
]


def _chain_component(value: str) -> str:
    if not catalog._components_safe(value):
        raise ValueError("must be a single path segment (no separators, '.' or '..')")
    return value


# rotation/chain arrive from clients and become path components under a
# repository dir. Reject anything that isn't a single safe segment at the
# boundary (422); catalog re-checks before touching disk (defense in depth).
ChainComponent = Annotated[str, AfterValidator(_chain_component)]


class RequestModel(BaseModel):
    """A request body: an unknown field is refused, not ignored."""

    model_config = ConfigDict(extra="forbid")


def _iso_time(value: Any) -> datetime.datetime:
    """ISO 8601 text as a UTC time, one without an offset read as UTC. Not
    pydantic's own reading, which also takes a number of seconds."""
    try:
        when = datetime.datetime.fromisoformat(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        return when.astimezone(datetime.UTC)
    except TypeError, ValueError, OverflowError:
        raise ValueError("expected an ISO 8601 time") from None


# A time in a request body.
UtcTime = Annotated[datetime.datetime, BeforeValidator(_iso_time)]


def _time_bound(value: Any) -> Any:
    return value if value is None else _iso_time(value).isoformat()


def _keyset(value: str | None) -> str | None:
    if value is not None:
        when, _, key = value.partition("|")
        try:
            _iso_time(when)
        except ValueError:
            key = ""
        if not key or "|" in key:
            raise ValueError("not a next_cursor")
    return value


# The `next_cursor` of a page of history: `<time>|<id>` of its last row.
Cursor = Annotated[
    str | None,
    AfterValidator(_keyset),
    Query(description="`next_cursor` of the page before."),
]


def no_filter(name: str, instead: str) -> Callable[[Request], None]:
    """Refuse a query parameter a caller could take for a filter here: ignored,
    it would answer with every row."""

    def check(request: Request) -> None:
        if name in request.query_params:
            raise RequestValidationError(
                [{"loc": ("query", name), "msg": f"not a filter here: use {instead}"}]
            )

    return check


def _bound(side: str) -> Any:
    return Annotated[
        str | None,
        BeforeValidator(_time_bound),
        Query(
            description=f"Only what is at or {side} this ISO 8601 time; one "
            "without an offset is UTC.",
            json_schema_extra={"format": "date-time"},
        ),
    ]


# A time bound in a query, handed on as the UTC text the stores write a time
# as, which is what their text comparison needs.
Since = _bound("after")
Until = _bound("before")


def audit(
    state: State,
    ident: CallerIdentity,
    action: str,
    target: str | None = None,
    detail: str | None = None,
) -> None:
    """Record one audit row for a mutating action (best-effort; never raises)."""
    state.jobs.record_audit(ident.subject, ident.mechanism, action, target, detail)


def index_by(items: list, attr: str, value: str) -> int:
    for i, item in enumerate(items):
        if getattr(item, attr) == value:
            return i
    return -1


def effective(state: State) -> AppConfig:
    """The config as it is backed up: see `Inventory.effective`."""
    return state.inventory.effective()


def all_vm_uuids(clusters: list[Cluster]) -> set[str]:
    return {vm.uuid for cluster in clusters for vm in cluster.vms}


def dump(model: Any) -> Any:
    return model.model_dump(mode="json")


def find_vm(config: AppConfig, uuid: str) -> tuple[Cluster, Vm] | None:
    for cluster in config.clusters:
        for vm in cluster.vms:
            if vm.uuid == uuid:
                return cluster, vm
    return None


class JobCommand(BaseModel):
    """A command a job or mount ran."""

    phase: str
    argv: list[str]  # redacted
    started_at: str
    duration_seconds: float | None = None


def strip_commands_unless_exposed(state: State, record: dict) -> dict:
    """Drop the `commands` key unless `api.expose_commands` is on."""
    if not state.config.config.api.expose_commands:
        record.pop("commands", None)
    return record


async def sse_events(state: State, source: Any) -> Any:
    """SSE event dicts from a `(kind, data)` stream, `command` events dropped
    unless `api.expose_commands` is on."""
    expose_commands = state.config.config.api.expose_commands
    # aclosing: a client disconnect must close `source` now, not at its GC.
    async with contextlib.aclosing(source) as events:
        async for kind, data in events:
            if kind == "command" and not expose_commands:
                continue
            yield {"type": kind, "data": data}


def repositories_or_400(state: State) -> list:
    repos = state.config.repositories.repositories
    if not repos:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "no backup repository is configured"
        )
    return repos


def repositories_for_uuid(state: State, uuid: str) -> list[tuple[str, pathlib.Path]]:
    """(name, dir) for every configured repository holding a `{uuid}` dir — the
    aggregate view, since a VM's chains may span repositories over time. Empty if
    the uuid has no chains anywhere; 400 if no repositories are configured."""
    repos = repositories_or_400(state)
    if not catalog._components_safe(uuid):
        return []
    return [(r.name, r.dir) for r in repos if (r.dir / uuid).is_dir()]


def resolve_chain_repo(
    state: State,
    uuid: str,
    rotation: str,
    chain: str,
    repository: str | None = None,
) -> tuple[str, pathlib.Path]:
    """The single repository (name, dir) holding a specific chain.

    With `repository`, use it (404 if unknown or the chain isn't there). Otherwise
    find the unique repository holding it: 404 if none, 409 if several, which the
    caller disambiguates with `?repository=`.
    """
    repos = repositories_or_400(state)
    if not catalog._components_safe(uuid, rotation, chain):
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
        )
    if repository is not None:
        r = repository_or_404(state, repository)
        if not catalog.chain_path(r.dir, uuid, rotation, chain).is_dir():
            raise HTTPException(
                404,
                f"no such backup chain {rotation}/{chain} in repository '{repository}'",
            )
        return r.name, r.dir
    matches = [
        (r.name, r.dir)
        for r in repos
        if catalog.chain_path(r.dir, uuid, rotation, chain).is_dir()
    ]
    if not matches:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
        )
    if len(matches) > 1:
        names = ", ".join(n for n, _ in matches)
        raise HTTPException(
            409,
            f"chain {rotation}/{chain} exists in multiple repositories ({names}); "
            "specify ?repository=",
        )
    return matches[0]


def validated_config(state: State, data: dict[str, Any]) -> AppConfig:
    """Validate a full config dump against the *runtime* config type, so its
    `extra="forbid"` guarantees hold. Raises 422 on failure."""
    cls = type(state.config)
    data = dict(data)
    try:
        validated = cls.model_validate(data)
    except ValidationError as exc:
        # include_input=False: the dump under validation holds real secrets, and
        # pydantic would echo the offending input back in the error body.
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            exc.errors(include_input=False, include_url=False, include_context=False),
        )
    # Never persist the redaction placeholder as a real secret. Clients keep a
    # stored secret by omitting it (PATCH merges over the current config); a
    # literal "***" is a client echoing a GET response back verbatim.
    masked = masked_secret_fields(validated)
    if masked:
        raise HTTPException(
            422,
            f"refusing to store the redaction placeholder for secret field(s): "
            f"{', '.join(masked)}; omit them to keep the current value (PATCH) "
            f"or send the real secret",
        )
    return validated


def merge_patch(target: Any, patch: Any) -> Any:
    """Apply an RFC 7386 JSON Merge Patch of `patch` onto `target`.

    Objects merge recursively, a null removes that member (which then takes its
    default on re-validation), and any other value — lists included — replaces
    wholesale. Omitted secrets are left as-is, so they are never round-tripped.
    """
    if not isinstance(patch, dict):
        return patch
    if not isinstance(target, dict):
        target = {}
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = merge_patch(target.get(key), value)
    return target


def require_config_path(state: State) -> pathlib.Path:
    """The config file path, or 400 on a read-only app (no path configured).
    Shared by the write path and the dry run, so a preflight against a
    read-only backend fails the same way the real write would."""
    path: pathlib.Path | None = state.config_path
    if path is None:
        raise HTTPException(
            400, "No config file path configured; cannot persist changes."
        )
    return path


def persist_config(state: State, new_config: AppConfig) -> None:
    """Store the config, write it to its file and swap it in.
    `state.config_lock` must be held."""
    path = require_config_path(state)
    try:
        config_store.save(path, new_config, state.jobs.store)
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(
            HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to write config to {path}: {exc}"
        )
    # Every config mutation over the API funnels through here — one audit line.
    logger.info("configuration updated via API; persisted to %s", path)
    state.config = new_config
    if state.scheduler is not None:  # pick up schedule changes
        state.scheduler.reload()
    state.inventory.poke()  # a new zone or rule may need a read
    state.jobs.limits_changed()


@contextlib.contextmanager
def cluster_write(
    state: State,
    ident: CallerIdentity,
    action: str,
    target: str,
    detail: str | None = None,
):
    """Hold `state.config_lock` for a change to the clusters; what it yields
    takes the new list, validates the whole config and saves it. The saved
    change is audited as `action`. A VM the change stops backing up keeps
    every backup: it is reserved before the save (409 while it has a job,
    nothing saved) and recorded as an orphan after it, with the lock released."""
    lost: list[tuple[Cluster, Vm]] | None = None
    with contextlib.ExitStack() as claims:

        def save(clusters: list[Cluster]) -> None:
            nonlocal lost
            data = state.config.model_dump(mode="json")
            data["clusters"] = [dump(c) for c in clusters]
            new = validated_config(state, data)
            losing = state.inventory.unprotected_by(new)
            for _, vm in losing:
                claims.enter_context(state.jobs.catalog_write(vm.uuid))
            persist_config(state, new)
            lost = losing

        with state.config_lock:
            yield save
        if lost is None:  # nothing was saved
            return
        # Before the disk phase: the change stands whatever that comes to.
        audit(state, ident, action, target, detail)
        _record_orphans(state, ident, lost)


def _record_orphans(
    state: State, ident: CallerIdentity, lost: list[tuple[Cluster, Vm]]
) -> None:
    """Disk phase of a change that stopped backing VMs up, outside the config
    lock: in every repository holding one, write its last-known name and
    cluster, and remove the snapshots its Ceph RBD chains kept, which nothing
    continues from. No backup is deleted. A VM whose metadata cannot be
    written is audited and answered with a 500."""
    deleted_at = datetime.datetime.now(datetime.UTC).isoformat()
    failed = []
    for cluster, vm in lost:
        logger.info("VM %s is no longer backed up; its backups stay", vm.uuid)
        for repo in state.config.repositories.repositories:
            backup_dir = repo.dir
            if not (backup_dir / vm.uuid).is_dir():
                continue
            # Every chain: a copy leaves the snapshot with the chain before it.
            state.jobs.drop_rbd_anchors(
                cluster,
                *(
                    catalog.chain_path(backup_dir, vm.uuid, c["rotation"], c["chain"])
                    for c in catalog.list_chains(backup_dir, vm.uuid)
                ),
            )
            try:
                catalog.write_meta(
                    backup_dir,
                    vm.uuid,
                    name=vm.name,
                    cluster=cluster.name,
                    raw=vm.raw,
                    deleted_at=deleted_at,
                )
            except OSError as exc:
                logger.error("orphan metadata of %s: %s", vm.uuid, exc)
                audit(
                    state,
                    ident,
                    "inventory.vm.orphan",
                    vm.uuid,
                    f"metadata not written in {repo.name}: {exc}",
                )
                failed.append(f"{vm.uuid}: {exc}")
    if failed:
        raise HTTPException(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "saved, but the orphan metadata was not written for: " + "; ".join(failed),
        )


def repository_or_404(state: State, name: str) -> BackupRepository:
    repo = state.config.repositories.repository_by_name(name)
    if repo is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown repository '{name}'")
    return repo


def vm_or_404(state: State, uuid: str) -> tuple[Cluster, Vm]:
    """A backed-up VM and its cluster, both as they are backed up."""
    found = find_vm(effective(state), uuid)
    if found is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown VM '{uuid}'")
    return found


def cluster_or_404(state: State, name: str) -> tuple[int, Cluster]:
    idx = index_by(state.config.clusters, "name", name)
    if idx < 0:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown cluster '{name}'")
    return idx, state.config.clusters[idx]


def reached_cluster_or_404(state: State, name: str) -> Cluster:
    """The cluster as it is backed up: to reach its hosts, not to edit it."""
    cluster = next((c for c in effective(state).clusters if c.name == name), None)
    if cluster is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown cluster '{name}'")
    return cluster


def child_or_404(
    items: list, attr: str, value: str, kind: str, cluster: str
) -> tuple[int, Any]:
    """Find a hypervisor/VM in a cluster by name/uuid, or 404."""
    j = index_by(items, attr, value)
    if j < 0:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"unknown {kind} '{value}' in '{cluster}'"
        )
    return j, items[j]


def require_body_matches(body_value: str, url_value: str, what: str) -> None:
    if body_value != url_value:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"{what} in body must match the URL"
        )


def with_cluster(state: State, idx: int, cluster: Cluster) -> list[Cluster]:
    """The live clusters with the one at `idx` replaced."""
    clusters = list(state.config.clusters)
    clusters[idx] = cluster
    return clusters


def disk_engine(
    state: State, hv: Hypervisor, uuid: str
) -> tuple[str | None, str | None]:
    """(engine, problem) of the domain `uuid` on `hv`, from its disks: "rbd"
    when all are Ceph RBD, "virtnbd" when none is, and a problem when the VM
    can't be backed up as it is. (None, None) when the disks can't be read."""
    runner = state.config.config.runner
    try:
        disks = discovery.list_disks(
            hv,
            uuid,
            runner.virsh_command,
            timeout=runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
        )
    except discovery.DomainNotFound, OSError, subprocess.SubprocessError:
        return None, None
    try:
        return ("rbd" if rbd_disks(disks) else "virtnbd"), None
    except ValueError as exc:
        return None, str(exc)


def domain_engine(
    state: State, cluster: Cluster, uuid: str
) -> tuple[str | None, str | None]:
    """`disk_engine` on whichever of the cluster's hypervisors defines `uuid`;
    (None, None) when none can be asked."""
    runner = state.config.config.runner
    try:
        loc = discovery.locate(
            cluster.hypervisors,
            uuid,
            runner.virsh_command,
            timeout=runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
        )
    except (
        discovery.DomainNotFound,
        discovery.DomainAmbiguous,
        discovery.HostKeyUnverified,
        OSError,
        subprocess.SubprocessError,
    ):
        return None, None
    return disk_engine(state, loc.hypervisor, uuid)


def require_backupable(state: State, cluster: Cluster, vms: list[Vm]) -> None:
    """400 for a VM that would not be backed up as configured: Ceph RBD and
    other disks together, or `raw` set for Ceph RBD disks. A VM that can't be
    found right now is not checked."""
    with ThreadPoolExecutor(max_workers=8) as workers:
        found = list(
            workers.map(lambda vm: domain_engine(state, cluster, vm.uuid), vms)
        )
    for vm, (engine, problem) in zip(vms, found, strict=True):
        if problem is None and engine == "rbd" and vm.raw:
            problem = "`raw` does not apply to Ceph RBD disks"
        if problem is not None:
            raise HTTPException(HTTPStatus.BAD_REQUEST, f"VM {vm.uuid}: {problem}")


def drop_chain_anchors(
    state: State, uuid: str, backup_dir: pathlib.Path, chain_dir: pathlib.Path
) -> None:
    """Best-effort, before a chain is deleted: remove the snapshots it kept on
    its Ceph images. An orphan is asked for on the cluster its metadata names;
    when that cluster is gone there is no host to ask."""
    if catalog.chain_engine(chain_dir) != "rbd":
        return
    found = find_vm(effective(state), uuid)
    if found is not None:
        cluster = found[0]
    else:
        name = (catalog.read_meta(backup_dir, uuid) or {}).get("cluster")
        cluster = next((c for c in effective(state).clusters if c.name == name), None)
    if cluster is None:
        logger.warning(
            "chain %s: no cluster to remove its Ceph snapshots on", chain_dir
        )
        return
    state.jobs.drop_rbd_anchors(cluster, chain_dir)


def orphan_vm(state: Any, uuid: str) -> Vm:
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
