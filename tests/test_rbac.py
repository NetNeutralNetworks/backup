"""Unit tests for the permission/role model (nc_backup.auth.rbac)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from nc_backup.auth.rbac import (
    ALL_PERMISSIONS,
    BUILTIN_ROLES,
    Permission,
    effective_roles,
)
from nc_backup.config import RbacConfig


def test_builtin_role_presets():
    assert BUILTIN_ROLES["viewer"] == frozenset(
        {Permission.ALL_READ, Permission.METRICS_READ}
    )
    assert BUILTIN_ROLES["admin"] == ALL_PERMISSIONS
    # metrics reaches only the /metrics/* router.
    assert BUILTIN_ROLES["metrics"] == frozenset({Permission.METRICS_READ})
    # cache = read-only fleet mirror: viewer + audit.read, nothing mutating.
    assert BUILTIN_ROLES["cache"] == frozenset(
        {Permission.ALL_READ, Permission.METRICS_READ, Permission.AUDIT_READ}
    )
    for mutating in (
        Permission.BACKUP_RUN,
        Permission.RESTORE_RUN,
        Permission.CATALOG_DELETE,
        Permission.INVENTORY_WRITE,
        Permission.CONFIG_WRITE,
        Permission.CONFIG_ADMIN,
    ):
        assert mutating not in BUILTIN_ROLES["cache"]
    # viewer/operator/admin all inherit metrics access.
    for role in ("viewer", "operator", "admin"):
        assert Permission.METRICS_READ in BUILTIN_ROLES[role]
    # operator is between viewer and admin: strictly more than viewer, less than admin.
    assert BUILTIN_ROLES["viewer"] < BUILTIN_ROLES["operator"] < BUILTIN_ROLES["admin"]
    # operator holds the mutating perms but not the admin-only ones. All config
    # writes are admin-only, so CONFIG_WRITE grants nothing and no preset except
    # admin carries it.
    assert Permission.BACKUP_RUN in BUILTIN_ROLES["operator"]
    assert Permission.INVENTORY_WRITE in BUILTIN_ROLES["operator"]
    for admin_only in (
        Permission.CONFIG_WRITE,
        Permission.CONFIG_ADMIN,
        Permission.CATALOG_PURGE,
        Permission.HOSTKEY_TRUST,
        Permission.AUDIT_READ,
    ):
        assert admin_only not in BUILTIN_ROLES["operator"]


def test_effective_roles_override_replaces_and_adds():
    roles = effective_roles(
        {
            "viewer": [Permission.ALL_READ, Permission.AUDIT_READ],  # replace preset
            "auditor": [Permission.ALL_READ, Permission.AUDIT_READ],  # add new role
        }
    )
    assert roles["viewer"] == frozenset({Permission.ALL_READ, Permission.AUDIT_READ})
    assert roles["auditor"] == frozenset({Permission.ALL_READ, Permission.AUDIT_READ})
    # untouched presets remain
    assert roles["admin"] == ALL_PERMISSIONS


def test_rbacconfig_rejects_unknown_permission_string():
    with pytest.raises(ValidationError):
        RbacConfig(roles={"auditor": ["all.read", "not.a.permission"]})


def test_rbacconfig_rejects_removed_cert_role_fields():
    # cert→role mapping is gone; only role definitions remain (extra="forbid").
    for bad in ("client_roles", "default_client_role", "ui_default_role", "allowed"):
        with pytest.raises(ValidationError):
            RbacConfig(**{bad: {}})


def test_rbacconfig_accepts_custom_role_definitions():
    cfg = RbacConfig(roles={"auditor": [Permission.ALL_READ, Permission.AUDIT_READ]})
    assert cfg.roles["auditor"] == [Permission.ALL_READ, Permission.AUDIT_READ]


def test_rbacconfig_rejects_narrowing_admin():
    """`admin` must keep every permission: the gateway gates its own admin UI on
    the built-in preset, so a narrowed admin here would admit a user to that UI
    and then have the backend 403 their calls."""
    with pytest.raises(ValidationError, match="cannot drop permissions"):
        RbacConfig(roles={"admin": [Permission.ALL_READ]})
    # The message names what would be lost, so the operator can see the gap.
    with pytest.raises(ValidationError, match="config.admin"):
        RbacConfig(roles={"admin": sorted(ALL_PERMISSIONS - {Permission.CONFIG_ADMIN})})


def test_rbacconfig_allows_restating_admin_in_full():
    """Spelling out every permission changes nothing, so it is not an error."""
    cfg = RbacConfig(roles={"admin": sorted(ALL_PERMISSIONS)})
    assert effective_roles(cfg.roles)["admin"] == ALL_PERMISSIONS


def test_rbacconfig_still_allows_narrowing_other_builtins():
    """Only `admin` is pinned; a deployment may still restrict operator/viewer."""
    cfg = RbacConfig(roles={"operator": [Permission.ALL_READ]})
    roles = effective_roles(cfg.roles)
    assert roles["operator"] == frozenset({Permission.ALL_READ})
    assert roles["admin"] == ALL_PERMISSIONS
