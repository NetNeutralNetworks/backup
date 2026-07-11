"""FastAPI application factory.

Endpoints so far: liveness (`/health`), a status summary (`/api/v1/status`),
and config read/replace — whole (`/api/v1/config`) or a single section
(`/api/v1/config/{section}`). Feature routers (clusters, jobs, catalog, ...)
are added in later slices, each alongside its client command and tests.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
import json
import pathlib
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from . import __version__, ca, catalog, discovery, storage
from .config import (
    AppConfig,
    Cluster,
    Hypervisor,
    TlsConfig,
    Vm,
    redacted_dict,
    save_service_section,
)
from .discovery import DomainAmbiguous, DomainNotFound
from .engine import BackupLevel
from .jobs import JobConflict, JobManager
from .scheduler import BackupScheduler
from .security import require_admin_local, require_client

# Top-level config sections (system, backup, runner, notifications, api,
# scheduler, clusters) — each viewable/replaceable on its own.
CONFIG_SECTIONS = tuple(AppConfig.model_fields)


def _index_by(items: list, attr: str, value: str) -> int:
    for i, item in enumerate(items):
        if getattr(item, attr) == value:
            return i
    return -1


def _all_vm_uuids(clusters: list[Cluster]) -> set[str]:
    return {vm.uuid for cluster in clusters for vm in cluster.vms}


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json")


def _find_vm(config: AppConfig, uuid: str) -> tuple[Cluster, Vm] | None:
    for cluster in config.clusters:
        for vm in cluster.vms:
            if vm.uuid == uuid:
                return cluster, vm
    return None


class BackupRequest(BaseModel):
    level: BackupLevel | None = None  # overrides the VM's default type


class RestoreMode(str, enum.Enum):
    FILES_ONLY = "files_only"
    DEFINE = "define"


class ClientCertRequest(BaseModel):
    cn: str  # common name / primary identity of the client
    sans: list[str] = []  # optional extra DNS/IP identities
    days: int = 365  # validity period
    authorize: bool = False  # also add `cn` to api.allowed_clients (and persist)


class RestoreRequest(BaseModel):
    output_path: str  # where to reconstruct disks (never the live VM's storage)
    rotation: str | None = None  # chain to restore from; default = latest
    chain: str | None = None
    until: str | None = None  # point-in-time: restore up to this checkpoint
    target_hypervisor: str | None = (
        None  # default: current owner, else first in cluster
    )
    mode: RestoreMode = RestoreMode.DEFINE
    redefine: bool = False  # define over the original domain name (default: isolated)


def create_api_app(
    config: AppConfig | None = None,
    config_path: pathlib.Path | None = None,
    tls: TlsConfig | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Start the cron scheduler on the running loop (if enabled).
        if app.state.config.scheduler.enabled:
            scheduler = BackupScheduler(app.state.jobs, lambda: app.state.config)
            scheduler.start()
            app.state.scheduler = scheduler
        try:
            yield
        finally:
            if app.state.scheduler is not None:
                app.state.scheduler.shutdown()

    # `require_client` runs for every route: an allowlist check for mTLS
    # callers; a no-op for in-process callers (TestClient — no peer cert).
    app = FastAPI(
        title="nc-backup",
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(require_client)],
    )
    app.state.config = config if config is not None else AppConfig()
    app.state.config_path = pathlib.Path(config_path) if config_path else None
    # Serializes every config mutation (read → splice → validate → persist →
    # swap). Mutating endpoints are sync `def`s running in the threadpool, so
    # two concurrent writes would otherwise both splice the same old config
    # and one update would be silently lost.
    app.state.config_lock = threading.Lock()
    # Shared server TLS (ServiceConfig.tls); needed by `clients create` issuance.
    app.state.tls = tls if tls is not None else TlsConfig()
    app.state.jobs = JobManager(lambda: app.state.config)
    app.state.scheduler = None  # set by lifespan when enabled

    @app.exception_handler(JobConflict)
    async def job_conflict_to_409(request: Request, exc: JobConflict) -> JSONResponse:
        # One place maps "a job is already running for this VM" to a 409 with
        # the running job's id, instead of a try/except per submit route.
        return JSONResponse(
            status_code=409,
            content={"detail": {"message": str(exc), "running_job": exc.job_id}},
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness probe."""
        return {"status": "ok"}

    @app.get("/api/v1/status")
    def status(identity: str | None = Depends(require_client)) -> dict[str, Any]:
        """Service summary: version, config path/state, scheduler, mTLS.

        The authorization roster (admin CN + allowlist) is included only for
        the admin identity — any CA-signed cert may call /status, and the
        roster shouldn't be broadcast to every client.
        """
        config: AppConfig = app.state.config
        data = {
            "service": "nc-backup",
            "version": __version__,
            "config_file": str(app.state.config_path)
            if app.state.config_path
            else None,
            "backup_dir": str(config.backup.dir) if config.backup.dir else None,
            "scheduler": {
                "enabled": config.scheduler.enabled,
                "running": bool(app.state.scheduler and app.state.scheduler.running),
                "next_runs": app.state.scheduler.next_runs()
                if app.state.scheduler
                else {},
            },
            "notifications": {
                "enabled": app.state.jobs.notifier.enabled,
            },
            "listeners": {
                "https": {"host": config.api.host, "port": config.api.port},
                "mtls": True,
            },
        }
        # `identity` is None for in-process callers (TestClient / the local
        # CLI over the admin bundle resolves to the admin CN).
        if identity is None or identity == config.api.admin_cn:
            data["listeners"]["admin_cn"] = config.api.admin_cn
            data["listeners"]["allowed_clients"] = config.api.allowed_clients
        return data

    def _validated_config(data: dict[str, Any]) -> AppConfig:
        """Validate a full config dump against the *runtime* config type.

        At runtime `app.state.config` is a `BackupServerConfig` (an `AppConfig`
        plus the service-level `enabled` flag), so validating against bare
        `AppConfig` (extra="forbid") would reject every mutation. `enabled` is
        not settable over the API: whatever the body says, it is pinned to its
        current value. Raises 422 on validation failure.
        """
        cls = type(app.state.config)
        data = dict(data)
        data.pop("enabled", None)
        if "enabled" in cls.model_fields:
            data["enabled"] = getattr(app.state.config, "enabled", True)
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json()))

    def _persist(new_config: AppConfig) -> None:
        """Write the config to disk and swap it in. `config_lock` must be held."""
        path: pathlib.Path | None = app.state.config_path
        if path is None:
            raise HTTPException(
                400, "No config file path configured; cannot persist changes."
            )
        try:
            # Write only the backup_server section so the shared `tls` and the
            # `management` section (owned by the config file) are preserved.
            section = new_config.model_dump(mode="json")
            if "enabled" not in section:
                section["enabled"] = getattr(app.state.config, "enabled", True)
            save_service_section(path, "backup_server", section)
        except OSError as exc:
            raise HTTPException(500, f"Failed to write config to {path}: {exc}")
        app.state.config = new_config
        if app.state.scheduler is not None:  # pick up schedule changes
            app.state.scheduler.reload()

    @app.post(
        "/api/v1/clients", status_code=201, dependencies=[Depends(require_admin_local)]
    )
    def create_client_cert(body: ClientCertRequest) -> dict[str, Any]:
        """Generate + sign a client certificate.

        Admin-only and localhost-only (see `require_admin_local`): only the admin
        certificate, connecting from a loopback address, may call this. Returns
        the certificate, its **private key**, and the CA cert (all PEM), so the
        bundle can authenticate to the HTTPS listener directly. With
        `authorize: true`, the CN is also added to `api.allowed_clients` and
        persisted (so removing it later revokes access) — note an empty allowlist
        means "any CA-signed cert", so authorizing the first CN restricts access
        to only that identity.
        """
        config: AppConfig = app.state.config
        if body.cn == config.api.admin_cn:
            raise HTTPException(
                400, f"cannot issue another admin certificate (cn '{body.cn}')"
            )
        # SANs count as full identities during authorization (see
        # `security.cert_identities`), so an admin or allowlisted name smuggled
        # into a SAN would grant that identity to a different key. Refuse it.
        smuggled = sorted(
            san
            for san in body.sans
            if san == config.api.admin_cn or san in config.api.allowed_clients
        )
        if smuggled:
            raise HTTPException(
                400, "SAN(s) would grant an existing identity: " + ", ".join(smuggled)
            )
        tls: TlsConfig = app.state.tls
        if not tls.can_issue:
            raise HTTPException(
                400, "certificate issuance requires tls.ca and tls.ca_key"
            )
        try:
            ca_cert_pem = pathlib.Path(tls.ca).read_bytes()
            ca_key_pem = pathlib.Path(tls.ca_key).read_bytes()
        except OSError as exc:
            raise HTTPException(500, f"cannot read CA material: {exc}")
        try:
            cert_pem, key_pem = ca.issue_client_cert(
                ca_cert_pem, ca_key_pem, body.cn, body.sans, body.days
            )
        except ca.CertIssueError as exc:
            raise HTTPException(400, str(exc))

        if body.authorize:
            with app.state.config_lock:
                current: AppConfig = app.state.config  # re-read under the lock
                if body.cn not in current.api.allowed_clients:
                    updated = current.model_copy(deep=True)
                    updated.api.allowed_clients.append(body.cn)
                    _persist(updated)

        return {
            "cn": body.cn,
            "cert": cert_pem,
            "key": key_pem,
            "ca": ca_cert_pem.decode(),
            "authorized": body.authorize,
        }

    @app.get("/api/v1/config")
    def get_config() -> dict[str, Any]:
        """Return the whole config, secrets redacted."""
        return redacted_dict(app.state.config)

    @app.put("/api/v1/config")
    def put_config(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Replace the whole config (validated, atomic write).

        Validated manually against the runtime config type so a
        `GET /config` → `PUT /config` round-trip works on a real server
        (whose config carries the service-level `enabled` flag).
        """
        with app.state.config_lock:
            new_config = _validated_config(body)
            _persist(new_config)
        return redacted_dict(new_config)

    @app.get("/api/v1/config/{section}")
    def get_config_section(section: str) -> Any:
        """Return one top-level config section (redacted); 404 if unknown."""
        if section not in CONFIG_SECTIONS:
            raise HTTPException(404, _unknown_section(section))
        return redacted_dict(app.state.config)[section]

    @app.put("/api/v1/config/{section}")
    def put_config_section(section: str, value: Any = Body(...)) -> Any:
        """Replace one config section (full write); other sections preserved."""
        if section not in CONFIG_SECTIONS:
            raise HTTPException(404, _unknown_section(section))
        # Full write of the section: splice into the current config and
        # re-validate the whole thing (so cross-field rules still hold).
        with app.state.config_lock:
            data = app.state.config.model_dump(mode="json")
            data[section] = value
            new_config = _validated_config(data)
            _persist(new_config)
        return redacted_dict(new_config)[section]

    # ---- clusters / hypervisors / VMs CRUD ---------------------------------

    def _save_clusters(clusters: list[Cluster]) -> None:
        # Rebuild + re-validate the whole config (enforces uniqueness invariants)
        # then persist atomically. `config_lock` must be held by the caller.
        data = app.state.config.model_dump(mode="json")
        data["clusters"] = [_dump(c) for c in clusters]
        _persist(_validated_config(data))

    def _cluster_or_404(name: str) -> tuple[int, Cluster]:
        idx = _index_by(app.state.config.clusters, "name", name)
        if idx < 0:
            raise HTTPException(404, f"unknown cluster '{name}'")
        return idx, app.state.config.clusters[idx]

    def _child_or_404(
        items: list, attr: str, value: str, kind: str, cluster: str
    ) -> tuple[int, Any]:
        """Find a hypervisor/VM in a cluster by name/uuid, or 404."""
        j = _index_by(items, attr, value)
        if j < 0:
            raise HTTPException(404, f"unknown {kind} '{value}' in '{cluster}'")
        return j, items[j]

    def _require_body_matches(body_value: str, url_value: str, what: str) -> None:
        if body_value != url_value:
            raise HTTPException(400, f"{what} in body must match the URL")

    def _replace_cluster(idx: int, cluster: Cluster) -> None:
        clusters = list(app.state.config.clusters)
        clusters[idx] = cluster
        _save_clusters(clusters)

    def _orphan_vm_backups(cluster_name: str, vm: Vm) -> str | None:
        """Disk phase of a VM delete (see `catalog.orphan_vm`)."""
        backup_dir = app.state.config.backup.dir
        if backup_dir is None:
            return None  # no backup storage configured — config-only delete
        return catalog.orphan_vm(
            backup_dir, vm.uuid, name=vm.name, cluster=cluster_name, raw=vm.raw
        )

    @app.get("/api/v1/clusters")
    def list_clusters() -> list[Any]:
        """List all clusters."""
        return [_dump(c) for c in app.state.config.clusters]

    @app.post("/api/v1/clusters", status_code=201)
    def add_cluster(cluster: Cluster) -> Any:
        """Add a cluster; 409 if the name already exists."""
        with app.state.config_lock:
            if _index_by(app.state.config.clusters, "name", cluster.name) >= 0:
                raise HTTPException(409, f"cluster '{cluster.name}' already exists")
            _save_clusters([*app.state.config.clusters, cluster])
        return _dump(cluster)

    @app.get("/api/v1/clusters/{cluster}")
    def get_cluster(cluster: str) -> Any:
        """Get one cluster; 404 if unknown."""
        return _dump(_cluster_or_404(cluster)[1])

    @app.put("/api/v1/clusters/{cluster}")
    def put_cluster(cluster: str, body: Cluster) -> Any:
        """Replace a cluster (body name must match the URL)."""
        _require_body_matches(body.name, cluster, "cluster name")
        with app.state.config_lock:
            idx, _ = _cluster_or_404(cluster)
            _replace_cluster(idx, body)
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}", status_code=204)
    def delete_cluster(cluster: str) -> None:
        """Delete a cluster; its VMs' backups are trimmed to the newest chain
        and left on disk as orphans. 409 while any of its VMs has a job."""
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            busy = [v.uuid for v in c.vms if app.state.jobs.is_active(v.uuid)]
            if busy:
                raise HTTPException(
                    409, f"jobs are running for VM(s): {', '.join(busy)}"
                )
            _save_clusters(
                [cl for i, cl in enumerate(app.state.config.clusters) if i != idx]
            )
        # Disk phase outside the lock — trimming chains can be slow and must
        # not block other config writes. Attempt every VM even if one fails;
        # report the failures together.
        errors = [e for vm in c.vms if (e := _orphan_vm_backups(c.name, vm))]
        if errors:
            raise HTTPException(
                500,
                "cluster removed from config, but trimming backups failed for: "
                + "; ".join(errors),
            )

    @app.get("/api/v1/clusters/{cluster}/hypervisors")
    def list_hypervisors(cluster: str) -> list[Any]:
        """List a cluster's hypervisors."""
        return [_dump(h) for h in _cluster_or_404(cluster)[1].hypervisors]

    @app.post("/api/v1/clusters/{cluster}/hypervisors", status_code=201)
    def add_hypervisor(cluster: str, hypervisor: Hypervisor) -> Any:
        """Add a hypervisor to a cluster; 409 if the name exists."""
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            if _index_by(c.hypervisors, "name", hypervisor.name) >= 0:
                raise HTTPException(
                    409,
                    f"hypervisor '{hypervisor.name}' already exists in '{cluster}'",
                )
            _replace_cluster(
                idx, c.model_copy(update={"hypervisors": [*c.hypervisors, hypervisor]})
            )
        return _dump(hypervisor)

    @app.get("/api/v1/clusters/{cluster}/hypervisors/{name}")
    def get_hypervisor(cluster: str, name: str) -> Any:
        """Get one hypervisor in a cluster; 404 if unknown."""
        _, c = _cluster_or_404(cluster)
        return _dump(_child_or_404(c.hypervisors, "name", name, "hypervisor", cluster)[1])

    @app.put("/api/v1/clusters/{cluster}/hypervisors/{name}")
    def put_hypervisor(cluster: str, name: str, body: Hypervisor) -> Any:
        """Replace a hypervisor (body name must match the URL)."""
        _require_body_matches(body.name, name, "hypervisor name")
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            j, _ = _child_or_404(c.hypervisors, "name", name, "hypervisor", cluster)
            hvs = list(c.hypervisors)
            hvs[j] = body
            _replace_cluster(idx, c.model_copy(update={"hypervisors": hvs}))
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}/hypervisors/{name}", status_code=204)
    def delete_hypervisor(cluster: str, name: str) -> None:
        """Delete a hypervisor from a cluster; 404 if unknown."""
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            j, _ = _child_or_404(c.hypervisors, "name", name, "hypervisor", cluster)
            hvs = [h for k, h in enumerate(c.hypervisors) if k != j]
            _replace_cluster(idx, c.model_copy(update={"hypervisors": hvs}))

    @app.get("/api/v1/clusters/{cluster}/vms")
    def list_vms(cluster: str) -> list[Any]:
        """List a cluster's VMs."""
        return [_dump(v) for v in _cluster_or_404(cluster)[1].vms]

    @app.post("/api/v1/clusters/{cluster}/vms", status_code=201)
    def add_vm(cluster: str, vm: Vm | list[Vm]) -> Any:
        """Add one VM or a batch to a cluster (all-or-nothing).

        409 if any uuid already exists in any cluster, or the batch repeats a
        uuid; on conflict nothing is added. The response is always a list of
        the added VMs, whichever body shape was sent.
        """
        batch = vm if isinstance(vm, list) else [vm]
        if not batch:
            raise HTTPException(422, "empty VM list")
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            existing = _all_vm_uuids(app.state.config.clusters)
            uuids = [v.uuid for v in batch]
            dupes = sorted({u for u in uuids if u in existing or uuids.count(u) > 1})
            if dupes:
                raise HTTPException(
                    409, f"VM uuid(s) already exist or repeat: {', '.join(dupes)}"
                )
            _replace_cluster(idx, c.model_copy(update={"vms": [*c.vms, *batch]}))
        return [_dump(v) for v in batch]

    @app.get("/api/v1/clusters/{cluster}/domains")
    async def list_cluster_domains(cluster: str) -> Any:
        """Discover all libvirt domains on the cluster's hypervisors (virsh).

        Each domain is flagged `configured` when its uuid is already a VM in
        any cluster; an unreachable hypervisor lands in `errors` instead of
        failing the listing.
        """
        _, c = _cluster_or_404(cluster)
        runner_cfg = app.state.config.runner
        domains, errors = await asyncio.to_thread(
            discovery.list_domains,
            c.hypervisors,
            runner_cfg.virsh_command,
            timeout=runner_cfg.discovery_timeout,
        )
        configured = _all_vm_uuids(app.state.config.clusters)
        return {
            "domains": [
                {
                    "uuid": d.uuid,
                    "name": d.name,
                    "state": d.state,
                    "hypervisor": d.hypervisor,
                    "configured": d.uuid in configured,
                }
                for d in domains
            ],
            "errors": errors,
        }

    @app.get("/api/v1/clusters/{cluster}/vms/{uuid}")
    def get_vm(cluster: str, uuid: str) -> Any:
        """Get one VM in a cluster; 404 if unknown."""
        _, c = _cluster_or_404(cluster)
        return _dump(_child_or_404(c.vms, "uuid", uuid, "VM", cluster)[1])

    @app.put("/api/v1/clusters/{cluster}/vms/{uuid}")
    def put_vm(cluster: str, uuid: str, body: Vm) -> Any:
        """Replace a VM (body uuid must match the URL)."""
        _require_body_matches(body.uuid, uuid, "VM uuid")
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            j, _ = _child_or_404(c.vms, "uuid", uuid, "VM", cluster)
            vms = list(c.vms)
            vms[j] = body
            _replace_cluster(idx, c.model_copy(update={"vms": vms}))
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}/vms/{uuid}", status_code=204)
    def delete_vm(cluster: str, uuid: str) -> None:
        """Delete a VM from config; its backups are trimmed to the newest
        chain and left on disk as an orphan. 404 if unknown; 409 while a job
        is running (same accepted check-then-act race as chain deletion)."""
        with app.state.config_lock:
            idx, c = _cluster_or_404(cluster)
            j, vm = _child_or_404(c.vms, "uuid", uuid, "VM", cluster)
            if app.state.jobs.is_active(uuid):
                raise HTTPException(409, f"a job is running for VM '{uuid}'")
            vms = [v for k, v in enumerate(c.vms) if k != j]
            _replace_cluster(idx, c.model_copy(update={"vms": vms}))
        # Disk phase outside the lock (can be slow; see delete_cluster).
        error = _orphan_vm_backups(c.name, vm)
        if error:
            raise HTTPException(
                500, f"VM removed from config, but trimming backups failed: {error}"
            )

    # ---- backups & jobs ----------------------------------------------------

    @app.post("/api/v1/vms/{uuid}/backup", status_code=202)
    async def trigger_backup(uuid: str, body: BackupRequest | None = None) -> Any:
        """Start a backup of a VM (optional `level` overrides its type); 409 if busy."""
        found = _find_vm(app.state.config, uuid)
        if found is None:
            raise HTTPException(404, f"unknown VM '{uuid}'")
        cluster, vm = found
        level = body.level.value if body and body.level else None
        try:
            job = await app.state.jobs.submit_backup(cluster, vm, level)
        except DomainNotFound as exc:
            raise HTTPException(404, str(exc))
        except DomainAmbiguous as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return job.summary()

    @app.get("/api/v1/vms/{uuid}/location")
    async def vm_location(uuid: str) -> Any:
        """Find which hypervisor currently defines the VM (via virsh discovery)."""
        found = _find_vm(app.state.config, uuid)
        if found is None:
            raise HTTPException(404, f"unknown VM '{uuid}'")
        cluster, _ = found
        runner_cfg = app.state.config.runner
        try:
            loc = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                uuid,
                runner_cfg.virsh_command,
                timeout=runner_cfg.discovery_timeout,
            )
        except DomainNotFound as exc:
            raise HTTPException(404, str(exc))
        except DomainAmbiguous as exc:
            raise HTTPException(409, str(exc))
        return {
            "cluster": cluster.name,
            "hypervisor": loc.hypervisor.name,
            "name": loc.name,
            "state": loc.state,
        }

    # ---- restore -----------------------------------------------------------

    @app.post("/api/v1/vms/{uuid}/restore", status_code=202)
    async def trigger_restore(uuid: str, body: RestoreRequest) -> Any:
        """Restore a VM from a backup chain to `output_path` (isolated by default); 409 if busy.

        Also restores *orphans* (backups on disk whose VM was deleted from
        config) — those require an explicit `target_hypervisor`, since an
        orphan has no cluster to resolve one from.
        """
        found = _find_vm(app.state.config, uuid)
        if found is not None:
            cluster, vm = found
        else:
            backup_dir = _backup_dir()
            if not (backup_dir / uuid).is_dir():
                raise HTTPException(404, f"unknown VM '{uuid}' and no backups on disk")
            if not body.target_hypervisor:
                raise HTTPException(
                    400,
                    "restoring an orphaned VM requires 'target_hypervisor'",
                )
            matches = [
                (c, h)
                for c in app.state.config.clusters
                for h in c.hypervisors
                if h.name == body.target_hypervisor
            ]
            if not matches:
                raise HTTPException(
                    400, f"unknown hypervisor '{body.target_hypervisor}'"
                )
            if len(matches) > 1:
                raise HTTPException(
                    409,
                    f"hypervisor name '{body.target_hypervisor}' exists in "
                    f"multiple clusters: {', '.join(c.name for c, _ in matches)}",
                )
            cluster = matches[0][0]
            meta = catalog.read_meta(backup_dir, uuid) or {}
            last_name = meta.get("name")
            vm = Vm(
                uuid=uuid,
                name=last_name if isinstance(last_name, str) else None,
                raw=bool(meta.get("raw", False)),
            )
        try:
            job = await app.state.jobs.submit_restore(
                cluster,
                vm,
                output_path=body.output_path,
                rotation=body.rotation,
                chain=body.chain,
                until=body.until,
                target_hypervisor=body.target_hypervisor,
                mode=body.mode.value,
                redefine=body.redefine,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return job.summary()

    # ---- backup catalog + storage -----------------------------------------

    def _backup_dir() -> pathlib.Path:
        backup_dir = app.state.config.backup.dir
        if backup_dir is None:
            raise HTTPException(400, "backup.dir is not configured")
        return backup_dir

    @app.get("/api/v1/vms/{uuid}/backups")
    def list_backups(uuid: str) -> list[Any]:
        """List a VM's backup chains (filesystem-derived; works without the DB)."""
        return catalog.list_chains(_backup_dir(), uuid)

    @app.get("/api/v1/vms/{uuid}/backups/{rotation}/{chain}")
    def backup_detail(uuid: str, rotation: str, chain: str) -> Any:
        """Detail for one chain: file listing + `virtnbdrestore -o dump`; 404 if absent."""
        detail = catalog.chain_detail(
            _backup_dir(),
            uuid,
            rotation,
            chain,
            app.state.config.runner.restore_command,
        )
        if detail is None:
            raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
        return detail

    @app.delete("/api/v1/vms/{uuid}/backups/{rotation}/{chain}", status_code=204)
    def delete_backup(
        uuid: str, rotation: str, chain: str, force: bool = False
    ) -> None:
        """Delete a whole chain. Requires `?force=true`; 409 if a job is running for the VM."""
        if not force:
            raise HTTPException(409, "deleting a backup requires ?force=true")
        if app.state.jobs.is_active(uuid):
            raise HTTPException(409, f"a job is running for VM '{uuid}'")
        if not catalog.delete_chain(_backup_dir(), uuid, rotation, chain):
            raise HTTPException(404, f"no such backup chain {rotation}/{chain}")

    @app.post("/api/v1/cleanup")
    def run_cleanup(delete: bool = False) -> Any:
        """Apply retention to every configured VM's chains.

        Dry run by default — the response lists what *would* go; `?delete=true`
        actually deletes. Per VM the effective policy is its override else
        `backup.retention` (None = keep forever → skipped). The newest
        functional chain is never deleted. VMs with a running job are skipped
        (reported in `skipped_busy`). Orphans are untouched — prune those
        explicitly.
        """
        backup_dir = _backup_dir()
        cfg: AppConfig = app.state.config
        now = datetime.datetime.now(datetime.UTC)
        report: list[dict[str, Any]] = []
        skipped: list[str] = []
        for cluster in cfg.clusters:
            for vm in cluster.vms:
                policy = cfg.retention_for(vm)
                if policy is None:
                    continue  # keep forever
                if delete and app.state.jobs.is_active(vm.uuid):
                    skipped.append(vm.uuid)
                    continue
                victims = catalog.apply_retention(
                    backup_dir,
                    vm.uuid,
                    policy.count,
                    str(policy.unit),
                    now=now,
                    delete=delete,
                )
                if victims:
                    report.append(
                        {
                            "uuid": vm.uuid,
                            "name": vm.name,
                            "cluster": cluster.name,
                            "policy": {"count": policy.count, "unit": str(policy.unit)},
                            "chains": victims,
                        }
                    )
        return {"deleted": delete, "vms": report, "skipped_busy": skipped}

    @app.get("/api/v1/orphans")
    def list_orphans() -> list[Any]:
        """On-disk backups whose VM is in no cluster (deleted VMs/clusters).

        Filesystem-derived, enriched from each orphan's `meta.json`
        (last-known name/cluster, written at delete time).
        """
        return catalog.list_orphans(
            _backup_dir(), _all_vm_uuids(app.state.config.clusters)
        )

    @app.delete("/api/v1/vms/{uuid}/backups", status_code=204)
    def prune_vm_backups(uuid: str, force: bool = False) -> None:
        """Prune an orphan: delete ALL its backups including the `{uuid}` dir.

        Requires `?force=true`; refused for configured VMs (remove the VM
        first, or delete individual chains) and while a job is running.
        """
        if not force:
            raise HTTPException(409, "pruning a VM's backups requires ?force=true")
        if _find_vm(app.state.config, uuid) is not None:
            raise HTTPException(
                409,
                f"VM '{uuid}' is in the config; delete individual chains or "
                "remove the VM first",
            )
        if app.state.jobs.is_active(uuid):
            raise HTTPException(409, f"a job is running for VM '{uuid}'")
        if not catalog.delete_vm_dir(_backup_dir(), uuid):
            raise HTTPException(404, f"no backups on disk for '{uuid}'")

    @app.get("/api/v1/storage")
    def storage_usage(vms: bool = False) -> Any:
        """Backup volume total/used/free bytes.

        With `?vms=true`, adds a per-configured-VM breakdown (used bytes,
        chains, points, newest) computed in one tree walk per VM — so the
        storage view needs one request instead of two per VM.
        """
        backup_dir = _backup_dir()
        data: dict[str, Any] = storage.volume_usage(backup_dir)
        if vms:
            data["vms"] = [
                {
                    "uuid": vm.uuid,
                    "name": vm.name,
                    "cluster": cluster.name,
                    **catalog.vm_report(backup_dir, vm.uuid),
                }
                for cluster in app.state.config.clusters
                for vm in cluster.vms
            ]
        return data

    @app.get("/api/v1/vms/{uuid}/storage")
    def vm_storage_usage(uuid: str) -> Any:
        """Bytes used by one VM's backups."""
        return storage.vm_storage(_backup_dir(), uuid)

    @app.get("/api/v1/jobs")
    def list_jobs(
        status: str | None = None,
        type: str | None = None,
        uuid: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[Any]:
        """Global job history, newest first; filter + keyset-paginate via query params."""
        return app.state.jobs.history(
            status=status,
            kind=type,
            uuid=uuid,
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
        )

    @app.get("/api/v1/vms/{uuid}/jobs")
    def list_vm_jobs(
        uuid: str,
        status: str | None = None,
        type: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[Any]:
        """Job history for one VM (same filters/pagination as /jobs)."""
        return app.state.jobs.history(
            uuid=uuid, status=status, kind=type, limit=limit, cursor=cursor
        )

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str) -> Any:
        """Get one job (live or from history), incl. executed commands; 404 if unknown."""
        record = app.state.jobs.record(job_id)
        if record is None:
            raise HTTPException(404, f"unknown job '{job_id}'")
        if not app.state.config.api.expose_commands:
            record.pop("commands", None)
        return record

    @app.get("/api/v1/jobs/{job_id}/log", response_class=PlainTextResponse)
    def get_job_log(job_id: str, offset: int = 0) -> str:
        """Stored log text for a job; `?offset=` returns from that char (poll fallback)."""
        text = app.state.jobs.read_log(job_id)
        if text is None:
            raise HTTPException(404, f"unknown job '{job_id}'")
        return text[offset:]

    @app.get("/api/v1/jobs/{job_id}/stream")
    def stream_job(job_id: str) -> StreamingResponse:
        """SSE of a job's output + status: live if running, else replay from disk."""
        job = app.state.jobs.get(job_id)
        if job is None and app.state.jobs.record(job_id) is None:
            raise HTTPException(404, f"unknown job '{job_id}'")

        expose_commands = app.state.config.api.expose_commands

        async def gen() -> Any:
            source = (
                app.state.jobs.event_stream(job)
                if job is not None
                else app.state.jobs.replay(job_id)
            )
            async for kind, data in source:
                if kind == "command" and not expose_commands:
                    continue
                yield f"data: {json.dumps({'type': kind, 'data': data})}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/v1/events")
    def stream_events() -> StreamingResponse:
        """SSE of global job lifecycle events (queued/started/finished)."""

        async def gen() -> Any:
            async for event in app.state.jobs.events():
                yield f"data: {json.dumps(event)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/v1/jobs/{job_id}/cancel", status_code=202)
    async def cancel_job(job_id: str) -> Any:
        """Request cancellation of a running job; 404 unknown, 409 already finished."""
        result = await app.state.jobs.cancel(job_id)
        if result is None:
            raise HTTPException(404, f"unknown job '{job_id}'")
        if result is False:
            raise HTTPException(409, f"job '{job_id}' has already finished")
        return {"status": "cancelling", "id": job_id}

    return app


def _unknown_section(section: str) -> str:
    return f"unknown config section '{section}'; valid: {', '.join(CONFIG_SECTIONS)}"
