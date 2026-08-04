"""Role-based access control: the permission vocabulary and role presets.

A *permission* is the atomic unit the API enforces; a *role* is a named set of
them, overridable via `api.rbac.roles`.

A leaf module: it must not import `config` (config imports it), so the vocabulary
has one home shared by backend enforcement and the config models.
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
    # Grants nothing: config writes require CONFIG_ADMIN. Kept so an
    # `api.rbac.roles` override naming it still validates — it fails closed.
    CONFIG_WRITE = "config.write"
    CONFIG_ADMIN = "config.admin"  # config edits (all of them)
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
}
# The metrics scrape identity: the /metrics/* router and nothing else.
_METRICS: frozenset[Permission] = frozenset({Permission.METRICS_READ})

# The gateway's fleet-cache ingest identity: read-only plus the audit log and
# nothing that mutates, so the mirror runs under least privilege, not as admin.
_CACHE: frozenset[Permission] = _VIEWER | {Permission.AUDIT_READ}

# Built-in role presets. An `api.rbac.roles` override can redefine any of these
# except `admin`, which config validation pins to every permission — the gateway
# gates its own admin UI on this preset rather than on the backend's config.
BUILTIN_ROLES: dict[str, frozenset[Permission]] = {
    "viewer": _VIEWER,
    "operator": _OPERATOR,
    "admin": ALL_PERMISSIONS,
    "metrics": _METRICS,
    "cache": _CACHE,
}


def role_grants(role: str | None, perm: Permission) -> bool:
    """Whether `role` holds `perm` per the built-in presets — fail closed.

    The gateway's own gates use this rather than a backend's configured roles: it
    holds no `api.rbac.roles`, so an unknown or custom role grants nothing here and
    falls back to the per-server proxy, which the backend still authorizes.
    """
    return perm in BUILTIN_ROLES.get(role or "", frozenset())


def effective_roles(
    overrides: dict[str, list[Permission]] | None = None,
) -> dict[str, frozenset[Permission]]:
    """Built-in role presets merged with config overrides. An entry *replaces* a
    role's permission set wholesale rather than adding to it, so a deployment can
    redefine a built-in role as well as add new ones.

    `RbacConfig` rejects an override that narrows `admin`, so every caller can rely
    on `admin` holding every permission.
    """
    roles = dict(BUILTIN_ROLES)
    for name, perms in (overrides or {}).items():
        roles[name] = frozenset(perms)
    return roles
