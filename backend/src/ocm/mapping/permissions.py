"""PermissionTranslator: carry source sharing permissions to the destination (Req 6).

Roles are ranked ``reader (1) < commenter (2) < writer (3) < owner (4)``. Each provider
declares the rank of every role it reads and the roles it can grant (:data:`PROVIDER_ROLES`,
keyed by ``connector_instances.type``; unknown types use the generic ranked names). The
default :class:`RoleTable` of a provider pair maps each source role to the first
destination role of the same rank (for example Google ``writer`` to OneDrive ``write``,
Req 6.2). A job overrides entries with ``options_json.roles`` (``{source role: destination
role}``).

A source role with no entry falls to the highest destination role ranked at or below it
(ties: the first listed) and is recorded ``downgraded`` (Req 6.4); an unknown source role
ranks as ``reader``. An entry, default or override, whose destination role ranks below the
source role is also recorded ``downgraded``. A role with nothing at or below it is ``failed``
with ``NO_EQUIVALENT_ROLE``.

Principals (Req 6.1, 6.3), per permission, in order:

* inherited permissions are not written: the ancestor that carries them is migrated too;
* external principals (``external`` set by the connector, and every ``anyone`` link) are
  ``skipped_external`` unless ``options_json.external_sharing`` is true; when it is, they
  keep their address (or their mapping, when they have one);
* a user is written to its confirmed and valid User_Mapping, else ``skipped_unmapped``;
* a group is written to its User_Mapping when it has a ready one, else to the destination
  group with the same address (case-insensitive) in the imported directory, else
  ``skipped_unmapped``;
* a domain is written to ``options_json.domains[source domain]``, else ``skipped_unmapped``.

Every write passes ``notify=options_json.notifications`` (default False, Req 6.5).
:meth:`PermissionTranslator.apply` returns one :class:`~ocm.db.permissions.PermissionRecord`
per considered permission for the permission report and rollback (Req 8.1).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.connectors.interface import (
    ConnectorError,
    DestRef,
    ItemMeta,
    Permission,
    PermissionResult,
)
from ocm.db.mapping import DirectoryKind, DirectoryRecord, UserMapping
from ocm.db.models import ConnectorInstance, MigrationJob
from ocm.db.permissions import PermissionOutcome, PermissionRecord, PrincipalKind
from ocm.mapping.formats import identity_key

__all__ = [
    "COMMENTER",
    "DEST_REJECTED",
    "EXTERNAL_SHARING_DISABLED",
    "GENERIC_ROLES",
    "NO_EQUIVALENT_ROLE",
    "NO_VALID_MAPPING",
    "OWNER",
    "PROVIDER_ROLES",
    "READER",
    "ROLE_DOWNGRADED",
    "WRITER",
    "AppliedPermissions",
    "PermissionOptions",
    "PermissionReader",
    "PermissionTranslator",
    "PermissionWriter",
    "PlannedPermission",
    "PrincipalMap",
    "ProviderRoles",
    "RoleTable",
    "RoleTranslation",
]

READER: Final = 1
COMMENTER: Final = 2
WRITER: Final = 3
OWNER: Final = 4

NO_VALID_MAPPING: Final = "NO_VALID_MAPPING"
NO_EQUIVALENT_ROLE: Final = "NO_EQUIVALENT_ROLE"
EXTERNAL_SHARING_DISABLED: Final = "EXTERNAL_SHARING_DISABLED"
ROLE_DOWNGRADED: Final = "ROLE_DOWNGRADED"
DEST_REJECTED: Final = "DEST_REJECTED"

_WRITTEN_OUTCOMES: Final = frozenset({PermissionOutcome.APPLIED, PermissionOutcome.DOWNGRADED})


@runtime_checkable
class PermissionReader(Protocol):
    async def read_permissions(self, item: ItemMeta) -> list[Permission]: ...


@runtime_checkable
class PermissionWriter(Protocol):
    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]: ...


# ----- roles ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProviderRoles:
    """A provider's role vocabulary: ranks of readable roles and grantable roles."""

    ranks: Mapping[str, int]
    grantable: tuple[str, ...]  # lowest rank first

    def rank(self, role: str) -> int | None:
        if role in self.ranks:
            return self.ranks[role]
        folded = role.casefold()
        return next((r for name, r in self.ranks.items() if name.casefold() == folded), None)


GENERIC_ROLES: Final = ProviderRoles(
    {"reader": READER, "commenter": COMMENTER, "writer": WRITER, "owner": OWNER},
    ("reader", "commenter", "writer", "owner"),
)

PROVIDER_ROLES: Final[Mapping[str, ProviderRoles]] = {
    "google_drive": ProviderRoles(
        {
            "reader": READER,
            "commenter": COMMENTER,
            "writer": WRITER,
            "fileOrganizer": WRITER,
            "organizer": OWNER,
            "owner": OWNER,
        },
        ("reader", "commenter", "writer"),
    ),
    "onedrive": ProviderRoles({"read": READER, "write": WRITER, "owner": OWNER}, ("read", "write")),
    "sharepoint": ProviderRoles(
        {"read": READER, "write": WRITER, "owner": OWNER}, ("read", "write")
    ),
    "box": ProviderRoles(
        {
            "previewer": READER,
            "uploader": READER,
            "previewer uploader": READER,
            "viewer": READER,
            "viewer uploader": COMMENTER,
            "editor": WRITER,
            "co-owner": OWNER,
            "owner": OWNER,
        },
        ("previewer", "viewer", "viewer uploader", "editor", "co-owner"),
    ),
    "dropbox": ProviderRoles(
        {"viewer_no_comment": READER, "viewer": COMMENTER, "editor": WRITER, "owner": OWNER},
        ("viewer_no_comment", "viewer", "editor"),
    ),
    "egnyte": ProviderRoles(
        {"Viewer Only": READER, "Viewer": READER, "Editor": WRITER, "Full": OWNER, "Owner": OWNER},
        ("Viewer Only", "Viewer", "Editor", "Full"),
    ),
    "sharefile": ProviderRoles(
        {
            "viewer": READER,
            "downloader": READER,
            "uploader": COMMENTER,
            "contributor": COMMENTER,
            "editor": WRITER,
            "manager": OWNER,
            "owner": OWNER,
        },
        ("viewer", "downloader", "uploader", "contributor", "editor", "manager"),
    ),
}


def provider_roles(connector_type: str | None) -> ProviderRoles:
    return PROVIDER_ROLES.get(connector_type or "", GENERIC_ROLES)


@dataclass(frozen=True, slots=True)
class RoleTranslation:
    dest_role: str | None  # None: no destination role at or below the source role
    downgraded: bool


@dataclass(frozen=True, slots=True)
class RoleTable:
    """Source role to destination role for one provider pair (Req 6.2, 6.4)."""

    source: ProviderRoles
    dest: ProviderRoles
    entries: Mapping[str, str] = field(default_factory=dict)  # source role -> dest role

    @classmethod
    def default(cls, source: ProviderRoles, dest: ProviderRoles) -> RoleTable:
        """Each source role to the first grantable destination role of the same rank."""
        entries: dict[str, str] = {}
        for role, rank in source.ranks.items():
            same = next((d for d in dest.grantable if dest.rank(d) == rank), None)
            if same is not None:
                entries[role] = same
        return cls(source, dest, entries)

    @classmethod
    def for_pair(cls, source_type: str | None, dest_type: str | None) -> RoleTable:
        return cls.default(provider_roles(source_type), provider_roles(dest_type))

    def with_overrides(self, overrides: Mapping[str, str]) -> RoleTable:
        """This table with ``overrides`` replacing entries. Raises ValueError on unknown roles."""
        for source_role, dest_role in overrides.items():
            if dest_role not in self.dest.grantable:
                raise ValueError(
                    f"options_json.roles[{source_role!r}]: {dest_role!r} is not a destination "
                    f"role; expected one of {list(self.dest.grantable)}"
                )
        return RoleTable(self.source, self.dest, {**self.entries, **overrides})

    def source_rank(self, role: str) -> int:
        return self.source.rank(role) or READER

    def translate(self, source_role: str) -> RoleTranslation:
        rank = self.source_rank(source_role)
        explicit = self.entries.get(source_role)
        if explicit is not None:
            return RoleTranslation(explicit, (self.dest.rank(explicit) or READER) < rank)
        best: str | None = None
        best_rank = 0
        for role in self.dest.grantable:
            r = self.dest.rank(role) or READER
            if best_rank < r <= rank:
                best, best_rank = role, r
        return RoleTranslation(best, True)


# ----- options and principals -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PermissionOptions:
    """Permission settings read from ``migration_jobs.options_json``."""

    external_sharing: bool = False
    notify: bool = False
    roles: Mapping[str, str] = field(default_factory=dict)
    domains: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_json(cls, options: Mapping[str, Any] | None) -> PermissionOptions:
        opts = options or {}
        flags: dict[str, bool] = {}
        for key in ("external_sharing", "notifications"):
            value = opts.get(key, False)
            if not isinstance(value, bool):
                raise ValueError(f"options_json.{key} must be a boolean")
            flags[key] = value
        maps: dict[str, dict[str, str]] = {}
        for key in ("roles", "domains"):
            value = opts.get(key) or {}
            if not isinstance(value, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                raise ValueError(f"options_json.{key} must map strings to strings")
            maps[key] = dict(value)
        return cls(
            external_sharing=flags["external_sharing"],
            notify=flags["notifications"],
            roles=maps["roles"],
            domains={k.casefold(): v for k, v in maps["domains"].items()},
        )


@dataclass(frozen=True, slots=True)
class PrincipalMap:
    """Destination identities for source principals."""

    users: Mapping[str, str] = field(default_factory=dict)  # source key -> dest identity
    dest_groups: Mapping[str, str] = field(default_factory=dict)  # key -> dest group address

    @classmethod
    def from_mappings(
        cls,
        mappings: Iterable[tuple[str, str, bool, bool | None]],
        dest_groups: Iterable[str] = (),
    ) -> PrincipalMap:
        """From ``(source, dest, confirmed, valid)`` rows: only confirmed, valid ones count."""
        users = {
            identity_key(src): dst
            for src, dst, confirmed, valid in mappings
            if confirmed and valid is True
        }
        return cls(users, {identity_key(g): g for g in dest_groups})


# ----- translation ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlannedPermission:
    source: Permission
    outcome: PermissionOutcome
    reason: str | None = None
    dest: Permission | None = None  # set when the permission is to be written

    @property
    def writes(self) -> bool:
        return self.dest is not None


@dataclass(frozen=True, slots=True)
class AppliedPermissions:
    records: tuple[PermissionRecord, ...]
    applied_ids: tuple[str, ...]
    notification_sent: bool
    notify: bool | None  # the notify flag passed to write_permissions; None: no write


class PermissionTranslator:
    """Plans and applies the destination permissions of one job's items."""

    def __init__(
        self,
        table: RoleTable,
        options: PermissionOptions,
        principals: PrincipalMap,
    ) -> None:
        self.table = table.with_overrides(options.roles) if options.roles else table
        self.options = options
        self.principals = principals

    @classmethod
    def for_job(cls, session: Session, job: MigrationJob) -> PermissionTranslator:
        """Build from the job's connectors, options, mappings and destination directory.

        Raises ValueError for invalid permission options.
        """
        types: dict[uuid.UUID, str] = {
            row.id: row.type
            for row in session.execute(
                select(ConnectorInstance.id, ConnectorInstance.type).where(
                    ConnectorInstance.id.in_([job.source_conn, job.dest_conn])
                )
            )
        }
        options = PermissionOptions.from_json(job.options_json)
        rows = session.execute(
            select(
                UserMapping.source_identity,
                UserMapping.dest_identity,
                UserMapping.confirmed,
                UserMapping.valid,
            ).where(UserMapping.tenant_id == job.tenant_id, UserMapping.job_id == job.id)
        )
        groups = session.scalars(
            select(DirectoryRecord.email).where(
                DirectoryRecord.tenant_id == job.tenant_id,
                DirectoryRecord.connector_id == job.dest_conn,
                DirectoryRecord.kind == DirectoryKind.GROUP,
                DirectoryRecord.active.is_(True),
                DirectoryRecord.email.is_not(None),
            )
        )
        principals = PrincipalMap.from_mappings(
            [(s, d, bool(c), v) for s, d, c, v in rows], [g for g in groups if g]
        )
        table = RoleTable.for_pair(types.get(job.source_conn), types.get(job.dest_conn))
        return cls(table, options, principals)

    def _dest_principal(self, perm: Permission, external: bool) -> str | None:
        key = identity_key(perm.principal)
        if perm.principal_type == "anyone":
            return perm.principal
        if perm.principal_type == "domain":
            return self.options.domains.get(key) or (perm.principal if external else None)
        mapped = self.principals.users.get(key)
        if mapped is not None:
            return mapped
        if perm.principal_type == "group" and key in self.principals.dest_groups:
            return self.principals.dest_groups[key]
        return perm.principal if external else None

    def plan_one(self, perm: Permission) -> PlannedPermission:
        external = perm.external or perm.principal_type == "anyone"
        if external and not self.options.external_sharing:
            return PlannedPermission(
                perm, PermissionOutcome.SKIPPED_EXTERNAL, EXTERNAL_SHARING_DISABLED
            )
        principal = self._dest_principal(perm, external)
        if principal is None:
            return PlannedPermission(perm, PermissionOutcome.SKIPPED_UNMAPPED, NO_VALID_MAPPING)
        role = self.table.translate(perm.role)
        if role.dest_role is None:
            return PlannedPermission(perm, PermissionOutcome.FAILED, NO_EQUIVALENT_ROLE)
        dest = Permission(principal, role.dest_role, perm.principal_type, perm.external)
        if role.downgraded:
            return PlannedPermission(perm, PermissionOutcome.DOWNGRADED, ROLE_DOWNGRADED, dest)
        return PlannedPermission(perm, PermissionOutcome.APPLIED, None, dest)

    def plan(self, perms: Iterable[Permission]) -> list[PlannedPermission]:
        """One plan entry per non-inherited source permission, in order."""
        return [self.plan_one(p) for p in perms if not p.inherited]

    async def apply(
        self,
        dest: PermissionWriter,
        ref: DestRef,
        perms: Sequence[Permission],
        *,
        tenant_id: uuid.UUID,
        job_id: uuid.UUID,
        item_id: uuid.UUID,
    ) -> AppliedPermissions:
        """Write the planned permissions with one ``write_permissions`` call; return rows.

        A ``ConnectorError`` from the write marks every planned write ``failed`` with the
        error code. The rows are not added to a session.
        """
        planned = self.plan(perms)
        to_write = [p for p in planned if p.dest is not None]
        results: list[PermissionResult | None] = [None] * len(to_write)
        error: str | None = None
        if to_write:
            try:
                written = await dest.write_permissions(
                    ref, [p.dest for p in to_write if p.dest is not None], self.options.notify
                )
                for i, written_result in enumerate(written[: len(to_write)]):
                    results[i] = written_result
            except ConnectorError as exc:
                error = exc.code
        final: list[
            tuple[PlannedPermission, PermissionOutcome, str | None, PermissionResult | None]
        ]
        final = []
        index = 0
        for p in planned:
            if p.dest is None:
                final.append((p, p.outcome, p.reason, None))
                continue
            result = results[index]
            index += 1
            if result is None:
                final.append((p, PermissionOutcome.FAILED, error or DEST_REJECTED, None))
            elif result.outcome == "applied":
                final.append((p, p.outcome, p.reason, result))
            elif result.outcome == "downgraded":
                final.append((p, PermissionOutcome.DOWNGRADED, ROLE_DOWNGRADED, result))
            else:
                final.append((p, PermissionOutcome(result.outcome), DEST_REJECTED, result))
        records = tuple(
            PermissionRecord(
                tenant_id=tenant_id,
                job_id=job_id,
                item_id=item_id,
                principal=p.source.principal,
                principal_type=PrincipalKind(p.source.principal_type),
                dest_principal=p.dest.principal if p.dest is not None else None,
                source_role=p.source.role,
                dest_role=(
                    p.dest.role if p.dest is not None and outcome in _WRITTEN_OUTCOMES else None
                ),
                outcome=outcome,
                reason=reason,
                applied_id=result.applied_id if result is not None else None,
                notification_sent=bool(result is not None and result.notification_sent),
            )
            for p, outcome, reason, result in final
        )
        return AppliedPermissions(
            records=records,
            applied_ids=tuple(r.applied_id for r in records if r.applied_id),
            notification_sent=any(r.notification_sent for r in records),
            notify=self.options.notify if to_write else None,
        )
