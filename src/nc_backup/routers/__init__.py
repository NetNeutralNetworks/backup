"""Feature routers for the control-plane API.

Each module owns one resource area and shares app-wide state (config, jobs,
TLS, locks) via `request.app.state` — see `common.py` for the shared helpers.
`api.create_api_app` assembles them.
"""

from . import (
    audit,
    catalog,
    clusters,
    config,
    hostkeys,
    jobs,
    metrics,
    mounts,
    repositories,
    schedules,
    virtual_infrastructure,
)

ALL_ROUTERS = (
    audit.router,
    catalog.router,
    clusters.router,
    config.router,
    hostkeys.router,
    jobs.router,
    metrics.router,
    mounts.router,
    repositories.router,
    schedules.router,
    virtual_infrastructure.router,
)
