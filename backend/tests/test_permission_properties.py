"""Property test for permission translation.

Feature: open-cloud-migration, Property 19: Permission translation.

For any source permission set, role table, and options: permissions are applied only for
principals with a valid mapping; external principals are skipped and recorded when
external sharing is disabled; an unmapped role becomes a destination role ranked at or
below the source role and is recorded as a downgrade; and every write carries
notify=false when notifications are disabled.

**Validates: Requirements 6.1, 6.3, 6.4, 6.5**
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field

from hypothesis import given, settings
from hypothesis import strategies as st

from ocm.connectors.interface import DestRef, Permission, PermissionResult
from ocm.db.permissions import PermissionOutcome
from ocm.mapping.formats import identity_key
from ocm.mapping.permissions import (
    GENERIC_ROLES,
    NO_VALID_MAPPING,
    PROVIDER_ROLES,
    READER,
    PermissionOptions,
    PermissionTranslator,
    PrincipalMap,
    ProviderRoles,
    RoleTable,
)

VOCABULARIES: list[ProviderRoles] = [GENERIC_ROLES, *PROVIDER_ROLES.values()]
PRINCIPALS = ["a@src.example", "B@src.example", "c@src.example", "team@src.example"]
TENANT, JOB, ITEM = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


@dataclass
class RecordingWriter:
    calls: list[tuple[list[Permission], bool]] = field(default_factory=list)

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        self.calls.append((list(perms), notify))
        return [
            PermissionResult(p.principal, p.role, "applied", f"perm-{i}", notify)
            for i, p in enumerate(perms)
        ]


@st.composite
def scenario(
    draw: st.DrawFn,
) -> tuple[RoleTable, list[Permission], PrincipalMap, PermissionOptions]:
    source = draw(st.sampled_from(VOCABULARIES))
    dest = draw(st.sampled_from(VOCABULARIES))
    table = RoleTable.default(source, dest)
    # Drop some default entries so unmapped roles are exercised too.
    keep = draw(st.lists(st.sampled_from(sorted(table.entries) or ["-"]), unique=True))
    table = RoleTable(source, dest, {k: v for k, v in table.entries.items() if k in keep})
    roles = st.one_of(st.sampled_from(sorted(source.ranks)), st.sampled_from(["mystery", "x"]))
    perms = draw(
        st.lists(
            st.builds(
                Permission,
                st.sampled_from([*PRINCIPALS, "anyone", "src.example"]),
                roles,
                st.sampled_from(["user", "group", "domain", "anyone"]),
                st.booleans(),
                st.booleans(),
            ),
            max_size=10,
        )
    )
    mapped = draw(st.lists(st.sampled_from(PRINCIPALS), unique=True))
    rows = [
        (
            p,
            p.lower().replace("@src.", "@dst."),
            draw(st.booleans()),
            draw(st.sampled_from([True, False, None])),
        )
        for p in mapped
    ]
    groups = draw(st.lists(st.sampled_from(["team@src.example", "other@dst.example"]), unique=True))
    options = PermissionOptions(
        external_sharing=draw(st.booleans()),
        notify=draw(st.booleans()),
        domains=draw(st.sampled_from([{}, {"src.example": "dst.example"}])),
    )
    return table, perms, PrincipalMap.from_mappings(rows, groups), options


@settings(max_examples=200, deadline=None)
@given(scenario())
def test_permission_translation(
    case: tuple[RoleTable, list[Permission], PrincipalMap, PermissionOptions],
) -> None:
    table, perms, principals, options = case
    translator = PermissionTranslator(table, options, principals)
    writer = RecordingWriter()
    applied = asyncio.run(
        translator.apply(
            writer, DestRef("d1", "/f"), perms, tenant_id=TENANT, job_id=JOB, item_id=ITEM
        )
    )
    considered = [p for p in perms if not p.inherited]
    assert len(applied.records) == len(considered)

    # At most one write, always with the job's notify flag (Req 6.5).
    assert len(writer.calls) <= 1
    for _, notify in writer.calls:
        assert notify is options.notify
    if not options.notify:
        assert applied.notification_sent is False

    written = writer.calls[0][0] if writer.calls else []
    assert len(written) == sum(
        r.outcome in (PermissionOutcome.APPLIED, PermissionOutcome.DOWNGRADED)
        for r in applied.records
    )
    for perm, record in zip(considered, applied.records, strict=True):
        assert record.principal == perm.principal and record.source_role == perm.role
        external = perm.external or perm.principal_type == "anyone"
        written_ok = record.outcome in (PermissionOutcome.APPLIED, PermissionOutcome.DOWNGRADED)
        if external and not options.external_sharing:
            # Req 6.3: skipped and recorded.
            assert record.outcome is PermissionOutcome.SKIPPED_EXTERNAL
            continue
        key = identity_key(perm.principal)
        has_mapping = key in principals.users or (
            perm.principal_type == "group" and key in principals.dest_groups
        )
        if perm.principal_type == "domain":
            has_mapping = key in options.domains
        if not external and perm.principal_type != "anyone":
            # Req 6.1: internal principals are written only through a valid mapping.
            if not has_mapping:
                assert record.outcome is PermissionOutcome.SKIPPED_UNMAPPED
                assert record.reason == NO_VALID_MAPPING
                continue
            if perm.principal_type in ("user", "group") and key in principals.users:
                assert record.dest_principal == principals.users[key]
        if record.outcome is PermissionOutcome.FAILED:
            assert all(
                (table.dest.rank(r) or READER) > table.source_rank(perm.role)
                for r in table.dest.grantable
            )
            continue
        assert written_ok
        assert record.dest_role in table.dest.grantable
        if perm.role not in table.entries:
            # Req 6.4: a role without an entry falls at or below the source rank, recorded.
            assert record.outcome is PermissionOutcome.DOWNGRADED
            assert (table.dest.rank(record.dest_role) or READER) <= table.source_rank(perm.role)
        else:
            assert record.dest_role == table.entries[perm.role]
        assert record.applied_id is not None
