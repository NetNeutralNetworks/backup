"""FastAPI application factory.

Endpoints so far: liveness (`/health`), a status summary (`/api/v1/status`),
and config read/replace — whole (`/api/v1/config`) or a single section
(`/api/v1/config/{section}`). Feature routers (clusters, jobs, catalog, ...)
are added in later slices, each alongside its client command and tests.
"""

from __future__ import annotations

import asyncio
import enum
import json
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from . import __version__, ca, catalog, discovery, storage
from .config import AppConfig, Cluster, Hypervisor, Vm, redacted_dict, save_config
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
    target_hypervisor: str | None = None  # default: current owner, else first in cluster
    mode: RestoreMode = RestoreMode.DEFINE
    redefine: bool = False  # define over the original domain name (default: isolated)


def create_app(
    config: AppConfig | None = None,
    config_path: pathlib.Path | None = None,
    config_loaded: bool = False,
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

    # `require_client` runs for every route: a no-op for local Unix-socket
    # callers (no peer cert), an allowlist check for HTTPS/mTLS callers.
    app = FastAPI(
        title="nc-backup",
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(require_client)],
    )
    app.state.config = config if config is not None else AppConfig()
    app.state.config_path = pathlib.Path(config_path) if config_path else None
    app.state.config_loaded = config_loaded
    app.state.jobs = JobManager(lambda: app.state.config)
    app.state.scheduler = None  # set by lifespan when enabled

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness probe."""
        return {"status": "ok"}

    @app.get("/api/v1/status")
    def status() -> dict[str, Any]:
        """Service summary: version, config path/state, scheduler, mTLS."""
        config: AppConfig = app.state.config
        return {
            "service": "nc-backup",
            "version": __version__,
            "config_file": str(app.state.config_path) if app.state.config_path else None,
            "config_loaded": app.state.config_loaded,
            "backup_dir": str(config.backup.dir) if config.backup.dir else None,
            "scheduler": {
                "enabled": config.scheduler.enabled,
                "running": bool(app.state.scheduler and app.state.scheduler.running),
                "next_runs": app.state.scheduler.next_runs() if app.state.scheduler else {},
            },
            "notifications": {
                "enabled": app.state.jobs.notifier.enabled,
                "last_heartbeat": app.state.jobs.notifier.last_heartbeat,
            },
            "listeners": {
                "https": {"host": config.api.host, "port": config.api.port},
                "mtls": True,
                "admin_cn": config.api.admin_cn,
                "allowed_clients": config.api.allowed_clients,
            },
        }

    def _persist(new_config: AppConfig) -> None:
        path: pathlib.Path | None = app.state.config_path
        if path is None:
            raise HTTPException(
                status_code=400,
                detail="No config file path configured; cannot persist changes.",
            )
        try:
            save_config(new_config, path)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"Failed to write config to {path}: {exc}"
            )
        app.state.config = new_config
        app.state.config_loaded = True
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
                status_code=400,
                detail=f"cannot issue another admin certificate (cn '{body.cn}')",
            )
        tls = config.api.tls
        if not tls.can_issue:
            raise HTTPException(
                status_code=400,
                detail="certificate issuance requires api.tls.ca and api.tls.ca_key",
            )
        try:
            ca_cert_pem = pathlib.Path(tls.ca).read_bytes()
            ca_key_pem = pathlib.Path(tls.ca_key).read_bytes()
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"cannot read CA material: {exc}")
        try:
            cert_pem, key_pem = ca.issue_client_cert(
                ca_cert_pem, ca_key_pem, body.cn, body.sans, body.days
            )
        except ca.CertIssueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if body.authorize and body.cn not in config.api.allowed_clients:
            updated = config.model_copy(deep=True)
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
    def put_config(new_config: AppConfig) -> dict[str, Any]:
        """Replace the whole config (validated, atomic write)."""
        _persist(new_config)
        return redacted_dict(new_config)

    @app.get("/api/v1/config/{section}")
    def get_config_section(section: str) -> Any:
        """Return one top-level config section (redacted); 404 if unknown."""
        if section not in CONFIG_SECTIONS:
            raise HTTPException(status_code=404, detail=_unknown_section(section))
        return redacted_dict(app.state.config)[section]

    @app.put("/api/v1/config/{section}")
    def put_config_section(section: str, value: Any = Body(...)) -> Any:
        """Replace one config section (full write); other sections preserved."""
        if section not in CONFIG_SECTIONS:
            raise HTTPException(status_code=404, detail=_unknown_section(section))
        # Full write of the section: splice into the current config and
        # re-validate the whole thing (so cross-field rules still hold).
        data = app.state.config.model_dump(mode="json")
        data[section] = value
        try:
            new_config = AppConfig.model_validate(data)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json()))
        _persist(new_config)
        return redacted_dict(new_config)[section]

    # ---- clusters / hypervisors / VMs CRUD ---------------------------------

    def _save_clusters(clusters: list[Cluster]) -> None:
        # Rebuild + re-validate the whole config (enforces uniqueness invariants)
        # then persist atomically.
        data = app.state.config.model_dump(mode="json")
        data["clusters"] = [_dump(c) for c in clusters]
        try:
            new_config = AppConfig.model_validate(data)
        except ValidationError as exc:
            raise HTTPException(status_code=409, detail=json.loads(exc.json()))
        _persist(new_config)

    def _cluster_or_404(name: str) -> tuple[int, Cluster]:
        idx = _index_by(app.state.config.clusters, "name", name)
        if idx < 0:
            raise HTTPException(status_code=404, detail=f"unknown cluster '{name}'")
        return idx, app.state.config.clusters[idx]

    def _replace_cluster(idx: int, cluster: Cluster) -> None:
        clusters = list(app.state.config.clusters)
        clusters[idx] = cluster
        _save_clusters(clusters)

    @app.get("/api/v1/clusters")
    def list_clusters() -> list[Any]:
        """List all clusters."""
        return [_dump(c) for c in app.state.config.clusters]

    @app.post("/api/v1/clusters", status_code=201)
    def add_cluster(cluster: Cluster) -> Any:
        """Add a cluster; 409 if the name already exists."""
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
        idx, _ = _cluster_or_404(cluster)
        if body.name != cluster:
            raise HTTPException(400, "cluster name in body must match the URL")
        _replace_cluster(idx, body)
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}", status_code=204)
    def delete_cluster(cluster: str) -> None:
        """Delete a cluster; 404 if unknown."""
        idx, _ = _cluster_or_404(cluster)
        _save_clusters(
            [c for i, c in enumerate(app.state.config.clusters) if i != idx]
        )

    @app.get("/api/v1/clusters/{cluster}/hypervisors")
    def list_hypervisors(cluster: str) -> list[Any]:
        """List a cluster's hypervisors."""
        return [_dump(h) for h in _cluster_or_404(cluster)[1].hypervisors]

    @app.post("/api/v1/clusters/{cluster}/hypervisors", status_code=201)
    def add_hypervisor(cluster: str, hypervisor: Hypervisor) -> Any:
        """Add a hypervisor to a cluster; 409 if the name exists."""
        idx, c = _cluster_or_404(cluster)
        if _index_by(c.hypervisors, "name", hypervisor.name) >= 0:
            raise HTTPException(
                409, f"hypervisor '{hypervisor.name}' already exists in '{cluster}'"
            )
        _replace_cluster(
            idx, c.model_copy(update={"hypervisors": [*c.hypervisors, hypervisor]})
        )
        return _dump(hypervisor)

    @app.get("/api/v1/clusters/{cluster}/hypervisors/{name}")
    def get_hypervisor(cluster: str, name: str) -> Any:
        """Get one hypervisor in a cluster; 404 if unknown."""
        _, c = _cluster_or_404(cluster)
        j = _index_by(c.hypervisors, "name", name)
        if j < 0:
            raise HTTPException(404, f"unknown hypervisor '{name}' in '{cluster}'")
        return _dump(c.hypervisors[j])

    @app.put("/api/v1/clusters/{cluster}/hypervisors/{name}")
    def put_hypervisor(cluster: str, name: str, body: Hypervisor) -> Any:
        """Replace a hypervisor (body name must match the URL)."""
        idx, c = _cluster_or_404(cluster)
        j = _index_by(c.hypervisors, "name", name)
        if j < 0:
            raise HTTPException(404, f"unknown hypervisor '{name}' in '{cluster}'")
        if body.name != name:
            raise HTTPException(400, "hypervisor name in body must match the URL")
        hvs = list(c.hypervisors)
        hvs[j] = body
        _replace_cluster(idx, c.model_copy(update={"hypervisors": hvs}))
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}/hypervisors/{name}", status_code=204)
    def delete_hypervisor(cluster: str, name: str) -> None:
        """Delete a hypervisor from a cluster; 404 if unknown."""
        idx, c = _cluster_or_404(cluster)
        j = _index_by(c.hypervisors, "name", name)
        if j < 0:
            raise HTTPException(404, f"unknown hypervisor '{name}' in '{cluster}'")
        hvs = [h for k, h in enumerate(c.hypervisors) if k != j]
        _replace_cluster(idx, c.model_copy(update={"hypervisors": hvs}))

    @app.get("/api/v1/clusters/{cluster}/vms")
    def list_vms(cluster: str) -> list[Any]:
        """List a cluster's VMs."""
        return [_dump(v) for v in _cluster_or_404(cluster)[1].vms]

    @app.post("/api/v1/clusters/{cluster}/vms", status_code=201)
    def add_vm(cluster: str, vm: Vm) -> Any:
        """Add a VM to a cluster; 409 if the uuid exists in any cluster."""
        idx, c = _cluster_or_404(cluster)
        if vm.uuid in _all_vm_uuids(app.state.config.clusters):
            raise HTTPException(409, f"VM uuid '{vm.uuid}' already exists")
        _replace_cluster(idx, c.model_copy(update={"vms": [*c.vms, vm]}))
        return _dump(vm)

    @app.get("/api/v1/clusters/{cluster}/vms/{uuid}")
    def get_vm(cluster: str, uuid: str) -> Any:
        """Get one VM in a cluster; 404 if unknown."""
        _, c = _cluster_or_404(cluster)
        j = _index_by(c.vms, "uuid", uuid)
        if j < 0:
            raise HTTPException(404, f"unknown VM '{uuid}' in '{cluster}'")
        return _dump(c.vms[j])

    @app.put("/api/v1/clusters/{cluster}/vms/{uuid}")
    def put_vm(cluster: str, uuid: str, body: Vm) -> Any:
        """Replace a VM (body uuid must match the URL)."""
        idx, c = _cluster_or_404(cluster)
        j = _index_by(c.vms, "uuid", uuid)
        if j < 0:
            raise HTTPException(404, f"unknown VM '{uuid}' in '{cluster}'")
        if body.uuid != uuid:
            raise HTTPException(400, "VM uuid in body must match the URL")
        vms = list(c.vms)
        vms[j] = body
        _replace_cluster(idx, c.model_copy(update={"vms": vms}))
        return _dump(body)

    @app.delete("/api/v1/clusters/{cluster}/vms/{uuid}", status_code=204)
    def delete_vm(cluster: str, uuid: str) -> None:
        """Delete a VM from a cluster; 404 if unknown."""
        idx, c = _cluster_or_404(cluster)
        j = _index_by(c.vms, "uuid", uuid)
        if j < 0:
            raise HTTPException(404, f"unknown VM '{uuid}' in '{cluster}'")
        vms = [v for k, v in enumerate(c.vms) if k != j]
        _replace_cluster(idx, c.model_copy(update={"vms": vms}))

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
        except JobConflict as conflict:
            raise HTTPException(
                409, {"message": str(conflict), "running_job": conflict.job_id}
            )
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
        virsh = app.state.config.runner.virsh_command
        try:
            loc = await asyncio.to_thread(
                discovery.locate, cluster.hypervisors, uuid, virsh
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
        """Restore a VM from a backup chain to `output_path` (isolated by default); 409 if busy."""
        found = _find_vm(app.state.config, uuid)
        if found is None:
            raise HTTPException(404, f"unknown VM '{uuid}'")
        cluster, vm = found
        try:
            job = await app.state.jobs.submit_restore(
                cluster, vm,
                output_path=body.output_path, rotation=body.rotation, chain=body.chain,
                until=body.until, target_hypervisor=body.target_hypervisor,
                mode=body.mode.value, redefine=body.redefine,
            )
        except JobConflict as conflict:
            raise HTTPException(409, {"message": str(conflict), "running_job": conflict.job_id})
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
            _backup_dir(), uuid, rotation, chain, app.state.config.runner.restore_command
        )
        if detail is None:
            raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
        return detail

    @app.delete("/api/v1/vms/{uuid}/backups/{rotation}/{chain}", status_code=204)
    def delete_backup(uuid: str, rotation: str, chain: str, force: bool = False) -> None:
        """Delete a whole chain. Requires `?force=true`; 409 if a job is running for the VM."""
        if not force:
            raise HTTPException(409, "deleting a backup requires ?force=true")
        if app.state.jobs.is_active(uuid):
            raise HTTPException(409, f"a job is running for VM '{uuid}'")
        if not catalog.delete_chain(_backup_dir(), uuid, rotation, chain):
            raise HTTPException(404, f"no such backup chain {rotation}/{chain}")

    @app.get("/api/v1/storage")
    def storage_usage() -> Any:
        """Backup volume total/used/free bytes."""
        return storage.volume_usage(_backup_dir())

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
            status=status, kind=type, uuid=uuid, since=since, until=until,
            limit=limit, cursor=cursor,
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
