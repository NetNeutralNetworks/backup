"""Role-based access control: the permission vocabulary and role presets.

A *permission* is the atomic unit the API enforces; a *role* is a named set of
permissions. Built-in roles (viewer/operator/admin) are presets a deployment may
override or extend via `api.rbac.roles`.

This module is a leaf: it must not import `config` (config imports it), so the
permission vocabulary has one home shared by backend enforcement and the config
models.
"""

from __future__ import annotations

import enum


class Permission(enum.StrEnum):
    ALL_READ = "all.read"  # base "use the API": every read incl. config/SSE
    METRICS_READ = "metrics.read"  # the /api/v1/metrics/* router (scrape + UI trends)
    BACKUP_RUN = "backup.run"  # backup + verify
    RESTORE_RUN = "restore.run"
    MOUNT_RUN = "mount.run"  # open/ls/download/close a file-restore mount
    JOB_CANCEL = "job.cancel"
    CATALOG_DELETE = "catalog.delete"  # chain delete, cleanup?delete=true
    CATALOG_PURGE = "catalog.purge"  # last-chain delete, orphan prune-all
    INVENTORY_WRITE = "inventory.write"  # clusters/hypervisors/vms/repositories
    HOSTKEY_SCAN = "hostkey.scan"  # scan only (trusts nothing)
    HOSTKEY_TRUST = "hostkey.trust"  # confirm/reject a scanned key
    CONFIG_WRITE = "config.write"  # NON_ADMIN_CONFIG_PATHS only
    CONFIG_ADMIN = "config.admin"  # unrestricted config edits
    AUDIT_READ = "audit.read"  # read the audit log


ALL_PERMISSIONS: frozenset[Permission] = frozenset(Permission)

_VIEWER: frozenset[Permission] = frozenset(
    {Permission.ALL_READ, Permission.METRICS_READ}
)
_OPERATOR: frozenset[Permission] = _VIEWER | {
    Permission.BACKUP_RUN,
    Permission.RESTORE_RUN,
    Permission.MOUNT_RUN,
    Permission.JOB_CANCEL,
    Permission.CATALOG_DELETE,
    Permission.INVENTORY_WRITE,
    Permission.HOSTKEY_SCAN,
    Permission.CONFIG_WRITE,
}
# The metrics scrape identity: the /metrics/* router and nothing else.
_METRICS: frozenset[Permission] = frozenset({Permission.METRICS_READ})

# The management gateway's fleet-cache ingest identity: read-only across the API
# plus the audit log, and nothing that mutates — so the gateway can mirror
# jobs/metrics/audit under least privilege instead of running as admin.
_CACHE: frozenset[Permission] = _VIEWER | {Permission.AUDIT_READ}

# Built-in role presets. `admin` always holds every permission.
BUILTIN_ROLES: dict[str, frozenset[Permission]] = {
    "viewer": _VIEWER,
    "operator": _OPERATOR,
    "admin": ALL_PERMISSIONS,
    "metrics": _METRICS,
    "cache": _CACHE,
}


def effective_roles(
    overrides: dict[str, list[Permission]] | None = None,
) -> dict[str, frozenset[Permission]]:
    """Built-in role presets merged with config overrides.

    An override entry *replaces* that role's permission set wholesale (it does
    not add to a preset), so a deployment can both redefine a built-in role and
    add new named roles.
    """
    roles = dict(BUILTIN_ROLES)
    for name, perms in (overrides or {}).items():
        roles[name] = frozenset(perms)
    return roles
