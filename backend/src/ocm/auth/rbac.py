"""Roles and permissions (Req 26.3).

Each route requires one :class:`Permission` (or is public, see :mod:`ocm.auth.registry`).
Roles are fixed permission sets: Viewer reads, Operator also runs migrations, Admin also
manages users, settings, approvals, and the audit log. MSPAdmin (MSP_Mode) adds tenant
management.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from typing import Final

from ocm.db.models import Role

__all__ = ["ROLE_PERMISSIONS", "Permission", "Role", "permissions_for", "role_grants"]


class Permission(enum.StrEnum):
    SELF_READ = "self:read"
    TOKENS_SELF = "tokens:self"
    DOCS_READ = "docs:read"
    CONNECTORS_READ = "connectors:read"
    CONNECTORS_WRITE = "connectors:write"
    JOBS_READ = "jobs:read"
    JOBS_WRITE = "jobs:write"
    PLANS_READ = "plans:read"
    PLANS_WRITE = "plans:write"
    PLANS_APPROVE = "plans:approve"
    REPORTS_READ = "reports:read"
    AUDIT_READ = "audit:read"
    USERS_MANAGE = "users:manage"
    SETTINGS_MANAGE = "settings:manage"
    TENANTS_MANAGE = "tenants:manage"


_VIEWER: Final = frozenset(
    {
        Permission.SELF_READ,
        Permission.TOKENS_SELF,
        Permission.DOCS_READ,
        Permission.CONNECTORS_READ,
        Permission.JOBS_READ,
        Permission.PLANS_READ,
        Permission.REPORTS_READ,
    }
)
_OPERATOR: Final = _VIEWER | {
    Permission.CONNECTORS_WRITE,
    Permission.JOBS_WRITE,
    Permission.PLANS_WRITE,
}
_ADMIN: Final = _OPERATOR | {
    Permission.PLANS_APPROVE,
    Permission.AUDIT_READ,
    Permission.USERS_MANAGE,
    Permission.SETTINGS_MANAGE,
}
_MSP_ADMIN: Final = _ADMIN | {Permission.TENANTS_MANAGE}

ROLE_PERMISSIONS: Final[Mapping[Role, frozenset[Permission]]] = {
    Role.VIEWER: _VIEWER,
    Role.OPERATOR: _OPERATOR,
    Role.ADMIN: _ADMIN,
    Role.MSP_ADMIN: _MSP_ADMIN,
}


def permissions_for(role: Role) -> frozenset[Permission]:
    return ROLE_PERMISSIONS[role]


def role_grants(holder: Role, requested: Role) -> bool:
    """True if ``holder`` has every permission of ``requested`` (used to scope API tokens)."""
    return ROLE_PERMISSIONS[requested] <= ROLE_PERMISSIONS[holder]
