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
)

ALL_ROUTERS = (
    config.router,
    clusters.router,
    repositories.router,
    hostkeys.router,
    jobs.router,
    schedules.router,
    catalog.router,
    mounts.router,
    metrics.router,
    audit.router,
)
