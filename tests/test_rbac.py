"""Unit tests for the permission/role model (nc_backup.rbac)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from nc_backup.config import RbacConfig
from nc_backup.rbac import (
    ALL_PERMISSIONS,
    BUILTIN_ROLES,
    Permission,
    effective_roles,
)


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
    # operator holds the mutating perms but not the admin-only ones.
    assert Permission.BACKUP_RUN in BUILTIN_ROLES["operator"]
    assert Permission.INVENTORY_WRITE in BUILTIN_ROLES["operator"]
    for admin_only in (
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
