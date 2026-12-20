"""FastAPI application factory.

Assembles the control-plane app: shared state (config, config lock, job manager,
scheduler), the app-wide mTLS authorization dependency, the exception handlers,
the `/health` + `/api/v1/status` endpoints, and the feature routers. Routers
reach the shared state via `request.app.state` — see `routers/common.py`.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import pathlib
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .auth.rbac import Permission
from .auth.security import (
    ASSERTION_AUD,
    ASSERTION_HEADER,
    CallerIdentity,
    require_perm,
    resolve_identity,
)
from .config import ADMIN_CN, GATEWAY_CN, METRICS_CN, AppConfig, state_dir
from .hypervisor.discovery import (
    DomainAmbiguous,
    DomainNotFound,
    HostKeyUnverified,
    PoolNotFound,
    PoolQueryError,
)
from .jobs.errors import JobConflict
from .jobs.manager import JobManager
from .jobs.scheduler import BackupScheduler
from .metrics.store import MetricsBus, MetricsStore
from .repository.cache import DiscoveryCache, HostSampler, RepositoryCache
from .repository.mount import MountConflict, MountError, MountManager, MountNotFound
from .routers import ALL_ROUTERS
from .routers.errors import WHY, errors
from .util import GZIP_OPTIONS
from .virtual_infrastructure.inventory import Inventory, VirtualInfrastructureCache

logger = logging.getLogger(__name__)

# OpenAPI metadata served at /openapi.json (and dumped by scripts/gen-openapi.py).
# securitySchemes/security describe the transport layer, which FastAPI cannot
# express as route dependencies; they are injected via the openapi() override.
_API_DESCRIPTION = f"""\
Backup control-plane API (FastAPI). Served **HTTPS-only with mandatory mTLS** \
(client cert required). Caller identity is derived from the client-cert CN:

- CN `{ADMIN_CN}` -> superuser (all permissions).
- CN `{GATEWAY_CN}` -> role carried by a signed Ed25519 user-assertion JWT \
in the `{ASSERTION_HEADER}` header (aud `{ASSERTION_AUD}`, channel-bound to the \
peer cert). 403 if the header is absent.
- CN `{METRICS_CN}` -> `metrics` role.

RBAC permissions gate each route (enforced server-side; this document lists \
transport/identity schemes only). Error bodies follow FastAPI convention \
`{{"detail": ...}}`. Job conflicts return 409. The `detail` object contains \
`message` and `running_job`. The latter holds the job ID, `"pending"` while \
a restore or verification is being prepared, or `null` during catalog maintenance."""

_OPENAPI_SERVERS = [
    {
        "url": "https://{host}:{port}/",
        "variables": {"host": {"default": "localhost"}, "port": {"default": "8443"}},
    }
]

_SECURITY_SCHEMES = {
    "mutualTLS": {
        "type": "mutualTLS",
        "description": "Mandatory client-certificate (mTLS). CN selects identity: "
        f"{ADMIN_CN} / {GATEWAY_CN} / {METRICS_CN}.",
    },
    "userAssertion": {
        "type": "apiKey",
        "in": "header",
        "name": ASSERTION_HEADER,
        "description": f"Signed Ed25519 JWT (aud {ASSERTION_AUD}) minted by the "
        f"gateway for CN={GATEWAY_CN} connections. Required when the client cert "
        "is the gateway identity.",
    },
}

_SECURITY = [{"mutualTLS": []}, {"mutualTLS": [], "userAssertion": []}]

# Sidebar group order + blurbs in the API reference (one tag per feature router,
# plus `service` for the app-level endpoints).
_OPENAPI_TAGS = [
    {"name": "service", "description": "Liveness and service/identity summary."},
    {"name": "config", "description": "Tunable settings block (read/replace)."},
    {"name": "clusters", "description": "Clusters, their protection rules and status."},
    {
        "name": "hypervisors",
        "description": "A cluster's hosts, their pools and networks.",
    },
    {"name": "vms", "description": "Protected VMs, and the VMs picked by hand."},
    {"name": "inventory", "description": "The clusters as they are backed up."},
    {"name": "discovery", "description": "Domains found on a cluster's hosts."},
    {"name": "hostkeys", "description": "SSH host-key trust and the login key."},
    {"name": "cloudstack", "description": "What a zone's CloudStack offers a restore."},
    {
        "name": "virtual infrastructure",
        "description": "CloudStack servers and what they report.",
    },
    {
        "name": "jobs",
        "description": "Backup and verify triggers, job history, SSE streaming.",
    },
    {"name": "restores", "description": "Restore triggers, checks and restore points."},
    {
        "name": "schedules",
        "description": "Recurring (cron) and one-off backup schedules.",
    },
    {
        "name": "catalog",
        "description": "Backup catalog, retention cleanup, orphans, storage.",
    },
    {
        "name": "repositories",
        "description": "Backup repositories: list/get with usage, CRUD.",
    },
    {"name": "mounts", "description": "Read-only file-restore mounts."},
    {"name": "metrics", "description": "Metrics / trends read API."},
    {"name": "audit", "description": "Who performed which mutating action."},
]


_ERROR_CONTENT = {
    "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
}


def _permissions(dependant: Any) -> set[str]:
    """The permissions an operation's `require_perm` dependencies ask for."""
    found = set()
    for sub in dependant.dependencies:
        if (perm := getattr(sub.call, "permission", None)) is not None:
            found.add(perm.value)
        found |= _permissions(sub)
    return found


class HealthStatus(BaseModel):
    status: str  # "ok"


class SchedulerStatus(BaseModel):
    running: bool
    next_runs: dict[str, str | None]  # vm uuid → next fire time (ISO)


class NotificationsStatus(BaseModel):
    enabled: bool


class HttpsListener(BaseModel):
    host: str
    port: int


class Listeners(BaseModel):
    https: HttpsListener
    client_identities: dict[str, str] | None = None  # config.admin callers only


class Caller(BaseModel):
    user: str | None
    role: str | None
    permissions: list[str]
    mechanism: str


class ServiceStatus(BaseModel):
    service: str
    version: str
    config_file: str | None
    config_version: int | None  # changes stored so far; None: not stored
    backup_dir: str | None
    scheduler: SchedulerStatus
    notifications: NotificationsStatus
    listeners: Listeners
    caller: Caller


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
        store.trim(syscfg.metrics_max_bytes)  # size backstop behind the day tiers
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


_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    422: "validation",
    500: "internal",
    502: "bad_gateway",
    503: "unavailable",
}


def _error(
    status: int,
    message: str,
    *,
    code: str | None = None,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    """Every error the API answers: `{"detail": {"code", "message", …}}`. The
    code is the status's unless given."""
    code = code or _ERROR_CODES.get(status, f"http_{int(status)}")
    return JSONResponse(
        status_code=status,
        content={"detail": {"code": code, "message": message, **extra}},
        headers=headers,
    )


def _invalid(found: Any) -> JSONResponse:
    """A 422 with where and why each value is refused, and never the value."""
    refused = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", "")} for e in found]
    message = "; ".join(
        ": ".join(filter(None, (".".join(map(str, e["loc"])), e["msg"])))
        for e in refused
    )
    return _error(HTTPStatus.UNPROCESSABLE_ENTITY, message, errors=refused)


def create_api_app(
    config: AppConfig | None = None,
    config_path: pathlib.Path | None = None,
    assertion_servers: frozenset[str] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await app.state.jobs.start()
        # Start the cron scheduler on the running loop (always enabled).
        scheduler = BackupScheduler(
            app.state.jobs,
            app.state.inventory.effective,
            stopped=app.state.inventory.stopped,
        )
        app.state.scheduler = scheduler
        # Keep CloudStack's hosts and VMs, and the clusters protected by rule,
        # current; schedules follow what is found.
        app.state.inventory.start(scheduler.reload)
        # Background-refresh the Repositories view off the request path.
        app.state.repository_cache.start()
        # Sample the backup server's own CPU/memory over time (local /proc only).
        if app.state.config.config.system.metrics_enabled:
            app.state.host_sampler.start()
        # Seed the vm_state last-backup read-model from job history (best-effort).
        try:
            await asyncio.to_thread(app.state.jobs.backfill_last_backup)
        except Exception:  # pragma: no cover - defensive
            logger.exception("vm_state last-backup backfill failed")
        # A run that died between freeze and thaw left its guest quiesced.
        try:
            await asyncio.to_thread(app.state.jobs.release_frozen_guests)
        except Exception:  # pragma: no cover - defensive
            logger.exception("releasing frozen guests failed")
        # Backups the previous process left queued start again.
        try:
            await app.state.jobs.resume_queued(app.state.inventory.effective)
        except Exception:  # pragma: no cover - defensive
            logger.exception("resuming queued backups failed")
        scheduler.start()
        # Daily retention prune of metrics + old job rows.
        prune_task = asyncio.create_task(_prune_loop(app), name="metrics-prune")
        # Reap idle file-restore mounts; also tears every mount down on shutdown.
        app.state.mounts.start()
        try:
            yield
        finally:
            scheduler.shutdown()
            prune_task.cancel()
            await app.state.inventory.stop()
            await app.state.jobs.shutdown()
            await app.state.mounts.stop()
            await app.state.host_sampler.stop()
            await app.state.repository_cache.stop()

    # `resolve_identity` runs for every route: it authenticates the caller (mTLS
    # cert identity, or trusted in-process) and resolves its permissions. Routes
    # add `require_perm(...)` for the specific permission they need.
    app = FastAPI(
        title="nc-backup control-plane API",
        description=_API_DESCRIPTION,
        version=__version__,
        servers=_OPENAPI_SERVERS,
        openapi_tags=_OPENAPI_TAGS,
        responses=errors(500),
        lifespan=lifespan,
        dependencies=[Depends(resolve_identity)],
    )
    app.add_middleware(GZipMiddleware, **GZIP_OPTIONS)

    def _openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = FastAPI.openapi(app)
        schema.setdefault("components", {})["securitySchemes"] = _SECURITY_SCHEMES
        schema["security"] = _SECURITY
        # What each operation needs, for a program and for a reader.
        routes = [*app.routes, *(r for router in ALL_ROUTERS for r in router.routes)]
        for route in (r for r in routes if isinstance(r, APIRoute)):
            needs = sorted(_permissions(route.dependant))
            for method in route.methods:
                operation = schema["paths"].get(route.path, {}).get(method.lower())
                if operation is None:
                    continue
                # The errors every operation shares; an error is JSON whatever
                # the operation answers with.
                answers = operation["responses"]
                shared = [403] if needs else []
                shared += [404] if "{" in route.path else []
                shared += [422] if "422" in answers else []  # it takes input
                for status in shared:
                    answers[str(status)] = {"description": WHY[status]}
                for status in WHY.keys() & set(map(int, answers)):
                    answers[str(status)]["content"] = _ERROR_CONTENT
                if needs:
                    operation["x-permissions"] = needs
                    said = operation.get("description", "")
                    held = " and ".join(f"`{p}`" for p in needs)
                    operation["description"] = f"{said}\n\nNeeds {held}.".strip()
        for unused in ("HTTPValidationError", "ValidationError"):
            schema["components"]["schemas"].pop(unused, None)
        return schema

    app.openapi = _openapi  # type: ignore[method-assign]
    app.state.config = config if config is not None else AppConfig()
    app.state.config_path = pathlib.Path(config_path) if config_path else None
    # Names this backend's TLS cert carries (serve.py); a gateway assertion's
    # `server` claim must name one of them. Empty → every gateway assertion is
    # rejected (fail closed).
    app.state.assertion_servers = frozenset(assertion_servers or ())
    # Serializes every config mutation (read → splice → validate → persist → swap).
    # Mutating endpoints are sync `def`s on the threadpool, so without this two
    # concurrent writes would splice the same old config and one would be lost.
    app.state.config_lock = threading.Lock()

    # Lazy metrics store, so constructing the app never touches the filesystem;
    # None when disabled. The lock makes first access safe — the cache, job
    # finalizers and request threads can all call this at once, and two connections
    # opening the same WAL db would collide with "database is locked".
    _metrics_box: dict[str, MetricsStore] = {}
    _metrics_lock = threading.Lock()

    def get_metrics() -> MetricsStore | None:
        if not app.state.config.config.system.metrics_enabled:
            return None
        with _metrics_lock:
            store = _metrics_box.get("store")
            if store is None:
                try:
                    store = MetricsStore(state_dir() / "metrics.db")
                except (OSError, sqlite3.Error, RuntimeError) as exc:
                    logger.error("metrics unavailable: %s", exc)
                    return None
                _metrics_box["store"] = store
            return store

    app.state.metrics = get_metrics
    # Live-sample fan-out for the SSE /metrics/stream endpoint.
    app.state.metrics_bus = MetricsBus()
    app.state.virtual_infrastructure = VirtualInfrastructureCache(
        lambda: app.state.config
    )
    # `state.config` is the config as written; jobs, schedules and the caches
    # run on what it resolves to (CloudStack hosts, VMs protected by rule).
    app.state.inventory = Inventory(
        lambda: app.state.config, app.state.virtual_infrastructure
    )
    effective = app.state.inventory.effective
    app.state.jobs = JobManager(
        effective, metrics=get_metrics, bus=app.state.metrics_bus
    )
    app.state.scheduler = None  # set by lifespan when enabled
    app.state.repository_cache = RepositoryCache(
        effective,
        app.state.jobs,
        metrics=get_metrics,
        bus=app.state.metrics_bus,
    )
    app.state.discovery_cache = DiscoveryCache(effective, metrics=get_metrics)
    app.state.host_sampler = HostSampler(
        lambda: app.state.config, metrics=get_metrics, bus=app.state.metrics_bus
    )
    app.state.mounts = MountManager(
        lambda: app.state.config,
        app.state.jobs,
        metrics=get_metrics,
        bus=app.state.metrics_bus,
    )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, list):  # a config that does not validate
            return _invalid(exc.detail)
        if exc.status_code == HTTPStatus.UNPROCESSABLE_ENTITY:  # a rule of ours
            return _invalid([{"msg": str(exc.detail)}])
        return _error(exc.status_code, str(exc.detail), headers=exc.headers)

    @app.exception_handler(Exception)
    async def failed(request: Request, exc: Exception) -> JSONResponse:
        # Says nothing of what failed: the log has it (Starlette re-raises).
        return _error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal server error")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _invalid(exc.errors())

    @app.exception_handler(JobConflict)
    async def job_conflict_to_409(request: Request, exc: JobConflict) -> JSONResponse:
        return _error(
            HTTPStatus.CONFLICT, str(exc), code="vm_busy", running_job=exc.job_id
        )

    # Discovery failures map to the same status everywhere, so map them once here
    # instead of an identical try/except ladder in five routes. `ValueError` is
    # deliberately NOT registered: a route that means "bad input" catches it
    # locally, so an unexpected one still surfaces as a 500 rather than a 400.
    for _exc_type, _status in (
        (DomainNotFound, HTTPStatus.NOT_FOUND),
        (DomainAmbiguous, HTTPStatus.CONFLICT),
        (HostKeyUnverified, HTTPStatus.CONFLICT),
        (PoolNotFound, HTTPStatus.BAD_REQUEST),
        (PoolQueryError, HTTPStatus.BAD_GATEWAY),
    ):

        def _handler(request: Request, exc: Exception, status: int = _status):
            return _error(status, str(exc))

        app.add_exception_handler(_exc_type, _handler)

    @app.exception_handler(MountError)
    async def mount_error_to_http(request: Request, exc: MountError) -> JSONResponse:
        # Map the mount exception family in one place, so the mounts router stays a
        # thin pass-through with no per-route try/except.
        status = (
            404
            if isinstance(exc, MountNotFound)
            else 409
            if isinstance(exc, MountConflict)
            else 400
        )
        return _error(status, str(exc))

    @app.get("/health", response_model=HealthStatus, tags=["service"])
    def health() -> dict[str, str]:
        """Liveness probe."""
        return {"status": "ok"}

    # exclude_unset: `listeners.client_identities` appears only for config.admin.
    @app.get(
        "/api/v1/status",
        response_model=ServiceStatus,
        response_model_exclude_unset=True,
        tags=["service"],
    )
    def status(
        identity: CallerIdentity = Depends(require_perm(Permission.ALL_READ)),
    ) -> dict[str, Any]:
        """Service summary: version, config path/state, scheduler, mTLS.

        Also reports who the caller is (user/role/permissions) so the UI can gate
        controls. Requires `all.read`, so the metrics scrape identity can't read
        service internals; the fixed client identities are included only for a
        `config.admin` caller rather than broadcast to everyone.
        """
        config: AppConfig = app.state.config
        data: dict[str, Any] = {
            "service": "nc-backup",
            "version": __version__,
            "config_file": str(app.state.config_path)
            if app.state.config_path
            else None,
            "config_version": stored["version"]
            if (store := app.state.jobs.store) and (stored := store.config())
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
            },
        }
        data["caller"] = {
            "user": identity.user,
            "role": identity.role,
            "permissions": sorted(p.value for p in identity.permissions),
            "mechanism": identity.mechanism,
        }
        if identity.has(Permission.CONFIG_ADMIN):
            data["listeners"]["client_identities"] = {
                "admin": ADMIN_CN,
                "gateway": GATEWAY_CN,
                "metrics": METRICS_CN,
            }
        return data

    for router in ALL_ROUTERS:
        app.include_router(router)

    return app
