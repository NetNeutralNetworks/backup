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
    assert BUILTIN_ROLES["viewer"] == frozenset({Permission.ALL_READ})
    assert BUILTIN_ROLES["admin"] == ALL_PERMISSIONS
    # operator is between the two: strictly more than viewer, strictly less than admin.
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


def test_rbacconfig_rejects_undefined_role_reference():
    with pytest.raises(ValidationError, match="undefined role"):
        RbacConfig(client_roles={"someone": "ghost"})
    with pytest.raises(ValidationError, match="undefined role"):
        RbacConfig(default_client_role="ghost")
    with pytest.raises(ValidationError, match="undefined role"):
        RbacConfig(ui_default_role="ghost")


def test_rbacconfig_accepts_custom_role_reference():
    cfg = RbacConfig(
        roles={"auditor": [Permission.ALL_READ, Permission.AUDIT_READ]},
        client_roles={"dash": "auditor"},
        default_client_role="viewer",
    )
    assert cfg.client_roles["dash"] == "auditor"
