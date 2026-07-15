"""FastAPI application factory.

Assembles the control-plane app: shared state (config, config lock, TLS, job
manager, scheduler), the app-wide mTLS authorization dependency, the
`JobConflict` exception handler, the `/health` + `/api/v1/status` endpoints,
and the feature routers from `nc_backup.routers` (config, clients, clusters,
jobs, catalog). Routers reach the shared state via `request.app.state` — see
`routers/common.py`.
"""

from __future__ import annotations

import pathlib
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .config import AppConfig, TlsConfig
from .jobs import JobConflict, JobManager
from .mount import MountConflict, MountError, MountManager, MountNotFound
from .routers import ALL_ROUTERS
from .routers.common import NON_ADMIN_CONFIG_PATHS
from .scheduler import BackupScheduler
from .security import require_client
from .storage_cache import StorageCache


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
        # Background-refresh the Storage view off the request path (needs the
        # running loop for its tasks).
        app.state.storage_cache.start()
        # Reap idle file-restore mounts; also tears every mount down on shutdown.
        app.state.mounts.start()
        try:
            yield
        finally:
            await app.state.mounts.stop()
            await app.state.storage_cache.stop()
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
    app.state.storage_cache = StorageCache(lambda: app.state.config, app.state.jobs)
    app.state.mounts = MountManager(lambda: app.state.config, app.state.jobs)

    @app.exception_handler(JobConflict)
    async def job_conflict_to_409(request: Request, exc: JobConflict) -> JSONResponse:
        # One place maps "a job is already running for this VM" to a 409 with
        # the running job's id, instead of a try/except per submit route.
        return JSONResponse(
            status_code=409,
            content={"detail": {"message": str(exc), "running_job": exc.job_id}},
        )

    @app.exception_handler(MountError)
    async def mount_error_to_http(request: Request, exc: MountError) -> JSONResponse:
        # Map the mount exception family to status codes in one place, so the
        # mounts router stays a thin pass-through (no per-route try/except).
        status = (
            404 if isinstance(exc, MountNotFound)
            else 409 if isinstance(exc, MountConflict)
            else 400
        )
        return JSONResponse(status_code=status, content={"detail": str(exc)})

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
        is_admin = identity is None or identity == config.api.admin_cn
        # Tells the UI who it is and which config paths a non-admin may edit, so
        # the config form can gate fields instead of failing the save with a 403.
        # `config_editable_paths` is the same whitelist the backend enforces.
        data["caller"] = {"admin": is_admin}
        data["config_editable_paths"] = list(NON_ADMIN_CONFIG_PATHS)
        if is_admin:
            data["listeners"]["admin_cn"] = config.api.admin_cn
            data["listeners"]["allowed_clients"] = config.api.allowed_clients
        return data

    for router in ALL_ROUTERS:
        app.include_router(router)

    return app
