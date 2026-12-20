"""Feature routers for the control-plane API.

Each module owns one resource area and shares app-wide state (config, jobs,
TLS, locks) via `request.app.state` — see `common.py` for the shared helpers.
`api.create_api_app` assembles them.
"""

from . import (
    audit,
    catalog,
    cloudstack,
    clusters,
    config,
    discovery,
    hostkeys,
    hypervisors,
    inventory,
    jobs,
    metrics,
    mounts,
    repositories,
    restores,
    schedules,
    virtual_infrastructure,
    vms,
)

ALL_ROUTERS = (
    audit.router,
    catalog.router,
    cloudstack.router,
    clusters.router,
    config.router,
    discovery.router,
    hostkeys.router,
    hypervisors.router,
    inventory.router,
    jobs.router,
    metrics.router,
    mounts.router,
    repositories.router,
    restores.router,
    schedules.router,
    virtual_infrastructure.router,
    vms.router,
)
