"""FastAPI application factory.

Assembles the control-plane app: shared state (config, config lock, TLS, job
manager, scheduler), the app-wide mTLS authorization dependency, the
`JobConflict` exception handler, the `/health` + `/api/v1/status` endpoints,
and the feature routers from `nc_backup.routers` (config, clients, clusters,
jobs, catalog). Routers reach the shared state via `request.app.state` — see
`routers/common.py`.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import pathlib
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .config import AppConfig
from .jobs import JobConflict, JobManager
from .metrics import MetricsBus, MetricsStore
from .mount import MountConflict, MountError, MountManager, MountNotFound
from .repository_cache import DiscoveryCache, HostSampler, RepositoryCache
from .routers import ALL_ROUTERS
from .routers.common import NON_ADMIN_CONFIG_PATHS
from .scheduler import BackupScheduler
from .security import require_client

logger = logging.getLogger(__name__)


def _cutoff(now: datetime.datetime, days: int) -> str | None:
    """ISO cutoff `days` before `now`, or None to disable that pruning tier."""
    if days <= 0:
        return None
    return (now - datetime.timedelta(days=days)).isoformat()


def _run_prune(app: FastAPI) -> None:
    """Enforce the metrics + job-history retention tiers (called daily)."""
    syscfg = app.state.config.config.system
    now = datetime.datetime.now(datetime.UTC)
    store: MetricsStore | None = app.state.metrics()
    if store is not None:
        store.prune(
            fine_before=_cutoff(now, syscfg.metrics_fine_retention_days),
            meta_before=_cutoff(now, syscfg.metrics_retention_days),
        )
    job_cut = _cutoff(now, syscfg.job_retention_days)
    if job_cut is not None:
        app.state.jobs.prune_history(job_cut)


async def _prune_loop(app: FastAPI) -> None:
    """Run the retention prune once a day for the life of the process."""
    while True:
        await asyncio.sleep(86400)
        try:
            await asyncio.to_thread(_run_prune, app)
        except Exception:  # a prune failure must never take the loop down
            logger.exception("metrics/history prune failed")


def create_api_app(
    config: AppConfig | None = None,
    config_path: pathlib.Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Start the cron scheduler on the running loop (always enabled).
        scheduler = BackupScheduler(app.state.jobs, lambda: app.state.config)
        scheduler.start()
        app.state.scheduler = scheduler
        # Background-refresh the Repositories view off the request path (needs the
        # running loop for its tasks). VM discovery is refreshed on demand only —
        # the service never probes hypervisors in the background.
        app.state.repository_cache.start()
        # Sample the backup server's own CPU/memory over time (local /proc only).
        if app.state.config.config.system.metrics_enabled:
            app.state.host_sampler.start()
        # Seed the vm_state last-backup read-model from job history (best-effort).
        try:
            await asyncio.to_thread(app.state.jobs.backfill_last_backup)
        except Exception:  # pragma: no cover - defensive
            logger.exception("vm_state last-backup backfill failed")
        # Daily retention prune of metrics + old job rows.
        prune_task = asyncio.create_task(_prune_loop(app), name="metrics-prune")
        # Reap idle file-restore mounts; also tears every mount down on shutdown.
        app.state.mounts.start()
        try:
            yield
        finally:
            prune_task.cancel()
            await app.state.mounts.stop()
            await app.state.host_sampler.stop()
            await app.state.repository_cache.stop()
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

    # Lazy metrics store: created on first use (once state_dir exists), so merely
    # constructing the app never touches the filesystem; None when disabled.
    # The lock makes first-access safe — the cache, job finalizers and request
    # threads can all call this concurrently, and two connections opening the
    # same WAL db at once would otherwise collide ("database is locked").
    _metrics_box: dict[str, MetricsStore] = {}
    _metrics_lock = threading.Lock()

    def get_metrics() -> MetricsStore | None:
        if not app.state.config.config.system.metrics_enabled:
            return None
        with _metrics_lock:
            store = _metrics_box.get("store")
            if store is None:
                store = MetricsStore(
                    app.state.config.config.system.state_dir / "metrics.db"
                )
                _metrics_box["store"] = store
            return store

    app.state.metrics = get_metrics
    # Live-sample fan-out for the SSE /metrics/stream endpoint.
    app.state.metrics_bus = MetricsBus()
    app.state.jobs = JobManager(
        lambda: app.state.config, metrics=get_metrics, bus=app.state.metrics_bus
    )
    app.state.scheduler = None  # set by lifespan when enabled
    app.state.repository_cache = RepositoryCache(
        lambda: app.state.config,
        app.state.jobs,
        metrics=get_metrics,
        bus=app.state.metrics_bus,
    )
    app.state.discovery_cache = DiscoveryCache(
        lambda: app.state.config, metrics=get_metrics
    )
    app.state.host_sampler = HostSampler(
        lambda: app.state.config, metrics=get_metrics, bus=app.state.metrics_bus
    )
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
            404
            if isinstance(exc, MountNotFound)
            else 409
            if isinstance(exc, MountConflict)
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
            "backup_dir": (
                str(d.dir) if (d := config.repositories.default_repo()) else None
            ),
            "scheduler": {
                "running": bool(app.state.scheduler and app.state.scheduler.running),
                "next_runs": app.state.scheduler.next_runs()
                if app.state.scheduler
                else {},
            },
            "notifications": {
                "enabled": app.state.jobs.notifier.enabled,
            },
            "listeners": {
                "https": {
                    "host": config.config.api.host,
                    "port": config.config.api.port,
                },
                "mtls": True,
            },
        }
        # `identity` is None for in-process callers (TestClient / the local
        # CLI over the admin bundle resolves to the admin CN).
        is_admin = identity is None or identity == config.config.api.admin_cn
        # Tells the UI who it is and which config paths a non-admin may edit, so
        # the config form can gate fields instead of failing the save with a 403.
        # `config_editable_paths` is the same whitelist the backend enforces.
        data["caller"] = {"admin": is_admin}
        data["config_editable_paths"] = list(NON_ADMIN_CONFIG_PATHS)
        if is_admin:
            data["listeners"]["admin_cn"] = config.config.api.admin_cn
            data["listeners"]["allowed_clients"] = config.config.api.allowed_clients
        return data

    for router in ALL_ROUTERS:
        app.include_router(router)

    return app
