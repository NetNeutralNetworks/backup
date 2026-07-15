"""Feature routers for the control-plane API.

Each module owns one resource area and shares app-wide state (config, jobs,
TLS, locks) via `request.app.state` — see `common.py` for the shared helpers.
`api.create_api_app` assembles them.
"""

from . import catalog, clients, clusters, config, hostkeys, jobs, mounts

ALL_ROUTERS = (
    config.router,
    clients.router,
    clusters.router,
    hostkeys.router,
    jobs.router,
    catalog.router,
    mounts.router,
)
