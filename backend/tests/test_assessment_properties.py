"""Property 25: Assessment is metadata-only and accurate (Req 11.1-11.6, 29.4).

For any source scope, producing an Assessment_Report never calls Connector ``read``, and
its counts, sizes, unsupported list, path violations, shares, and risks equal those of a
reference model computed over the same metadata.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ocm.connectors.fakes import ROOT_ID, FakeStorage
from ocm.connectors.interface import (
    Capability,
    ItemMeta,
    Permission,
    PrincipalType,
    ProviderLimits,
    Scope,
)
from ocm.engine.transfer import TransferOptions
from ocm.mapping.permissions import (
    PermissionOptions,
    PermissionTranslator,
    PrincipalMap,
    RoleTable,
)
from ocm.reports.assessment import ContentReadAttemptError, ReadGuard, assess

INVALID = frozenset(":*?")
NAME_CHARS = "abcXY_ :*?é"
OWNERS = ("ann@src.example", "bob@src.example", None)
PRINCIPALS: tuple[tuple[str, str, bool], ...] = (
    ("ann@src.example", "user", False),  # mapped
    ("zed@src.example", "user", False),  # unmapped
    ("guest@other.example", "user", True),  # external
    ("anyone", "anyone", False),
    ("other.example", "domain", True),
)
ROLES = ("reader", "writer", "owner")


@dataclass(frozen=True)
class Node:
    parent: int | None  # index of an earlier folder, None for the scope root
    folder: bool
    name: str
    size: int
    owner: str | None
    updates: int
    perms: tuple[tuple[int, int], ...]  # (principal index, role index)


nodes_strategy = st.lists(
    st.builds(
        Node,
        parent=st.none() | st.integers(0, 7),
        folder=st.booleans(),
        name=st.text(NAME_CHARS, min_size=1, max_size=10),
        size=st.integers(0, 5000),
        owner=st.sampled_from(OWNERS),
        updates=st.integers(0, 2),
        perms=st.lists(
            st.tuples(st.integers(0, len(PRINCIPALS) - 1), st.integers(0, len(ROLES) - 1)),
            max_size=3,
            unique_by=lambda p: p[0],
        ).map(tuple),
    ),
    max_size=14,
)


def _build(nodes: list[Node]) -> tuple[FakeStorage, list[ItemMeta]]:
    source = FakeStorage()
    folders: list[str] = []
    created: list[ItemMeta] = []
    for index, node in enumerate(nodes):
        name = f"{node.name}{index}"  # unique among siblings
        parent = ROOT_ID
        if node.parent is not None and folders:
            parent = folders[node.parent % len(folders)]
        if node.folder:
            meta = source.add_container(name, parent, owner=node.owner)
            folders.append(meta.source_id)
        else:
            meta = source.add_item(name, b"x" * node.size, parent, owner=node.owner)
            for n in range(node.updates):
                meta = source.update_item(meta.source_id, b"y" * (node.size + n))
            meta = source.meta(meta.source_id)
        perms = [
            Permission(
                PRINCIPALS[p][0], ROLES[r], cast(PrincipalType, PRINCIPALS[p][1]), PRINCIPALS[p][2]
            )
            for p, r in node.perms
        ]
        source.set_permissions(meta.source_id, perms)
        created.append(meta)
    return source, created


def _translator() -> PermissionTranslator:
    principals = PrincipalMap.from_mappings([("ann@src.example", "ann@dst.example", True, True)])
    return PermissionTranslator(
        RoleTable.for_pair(None, "google_drive"), PermissionOptions(), principals
    )


def _reference(
    source: FakeStorage,
    limits: ProviderLimits,
    dest_caps: frozenset[Capability],
    translator: PermissionTranslator,
    quota: int | None,
) -> dict[str, Any]:
    metas = list(source.snapshot().values())
    metas = [m for m in metas if m.source_id != ROOT_ID]
    by_id = {m.source_id: m for m in metas}
    files = [m for m in metas if not m.type.is_container]

    def projected(meta: ItemMeta) -> str:
        names = []
        node: ItemMeta | None = meta
        while node is not None:
            names.append("".join("_" if c in INVALID else c for c in node.name))
            node = by_id.get(node.parent_id or "")
        return "/" + "/".join(reversed(names))

    violations = []
    unsupported = []
    shares = []
    risks: list[tuple[str, str | None, str | None]] = []
    unmapped: Counter[str] = Counter()
    for meta in metas:
        path = projected(meta)
        if any(c in INVALID for c in meta.name):
            violations.append((meta.path, "invalid_chars"))
        if len(path) > limits.max_path_length:
            violations.append((meta.path, "path_too_long"))
        if (
            not meta.type.is_container
            and Capability.VERSIONS not in dest_caps
            and meta.version_count > 1
        ):
            unsupported.append((meta.path, "versions"))
        if Capability.TIMESTAMPS not in dest_caps:
            unsupported.append((meta.path, "timestamps"))
        perms = source.permissions_of(meta.source_id)
        for perm in perms:
            if perm.external or perm.principal_type in ("anyone", "domain"):
                shares.append((meta.path, perm.principal, perm.role))
        for planned in translator.plan(perms):
            outcome = planned.outcome.value
            if outcome == "skipped_unmapped":
                unmapped[planned.source.principal] += 1
            elif outcome == "failed":
                risks.append(("no_equivalent_role", meta.path, planned.source.principal))
            elif outcome == "downgraded":
                risks.append(("role_downgraded", meta.path, planned.source.principal))
    risks += [("unmapped_user", None, p) for p in unmapped]
    total = sum(m.size for m in files)
    if quota is not None and total > quota:
        risks.append(("quota_shortfall", None, None))
    owners: defaultdict[str, int] = defaultdict(int)
    for m in files:
        owners[m.owner or "(unknown)"] += m.size
    return {
        "total_items": len(metas),
        "total_bytes": total,
        "counts_by_type": dict(Counter(m.type.value for m in metas)),
        "bytes_by_user": dict(owners),
        "total_versions": sum(m.version_count for m in files),
        "largest": sorted(m.size for m in files)[::-1][:5],
        "violations": sorted(violations),
        "unsupported": sorted(unsupported),
        "shares": sorted(shares),
        "risks": sorted(risks, key=lambda r: (r[0], r[1] or "", r[2] or "")),
    }


@settings(max_examples=60, deadline=None)
@given(
    nodes=nodes_strategy,
    max_path=st.integers(4, 40),
    dest_versions=st.booleans(),
    dest_timestamps=st.booleans(),
    quota=st.none() | st.integers(0, 20_000),
)
def test_assessment_is_metadata_only_and_matches_the_reference(
    nodes: list[Node],
    max_path: int,
    dest_versions: bool,
    dest_timestamps: bool,
    quota: int | None,
) -> None:
    source, _ = _build(nodes)
    caps = set(FakeStorage.default_capabilities)
    if not dest_versions:
        caps.discard(Capability.VERSIONS)
    if not dest_timestamps:
        caps.discard(Capability.TIMESTAMPS)
    limits = ProviderLimits(max_path_length=max_path, invalid_chars=INVALID)
    dest = FakeStorage(capabilities=caps, limits=limits)
    translator = _translator()
    guard = ReadGuard(source)
    report = asyncio.run(
        assess(
            guard,
            Scope(),
            dest,
            options=TransferOptions(versions=True),
            translator=translator,
            dest_quota_free=quota,
            top_n=5,
        )
    )
    assert source.calls["read"] == 0 and source.calls["export"] == 0
    assert set(guard.calls) <= {"enumerate", "read_permissions"}

    expected = _reference(source, limits, frozenset(caps), translator, quota)
    data = report.to_json()
    for key in ("total_items", "total_bytes", "counts_by_type", "bytes_by_user", "total_versions"):
        assert data[key] == expected[key], key
    assert [r["size"] for r in data["largest"]] == expected["largest"]
    assert (
        sorted((v["path"], v["reason"]) for v in data["path_violations"]) == expected["violations"]
    )
    assert sorted((u["path"], u["feature"]) for u in data["unsupported"]) == expected["unsupported"]
    assert (
        sorted((s["path"], s["principal"], s["role"]) for s in data["shares"]) == expected["shares"]
    )
    assert [(r["kind"], r["path"], r["principal"]) for r in data["risks"]] == expected["risks"]


def test_read_guard_refuses_every_content_read() -> None:
    source = FakeStorage()
    meta = source.add_item("a.txt", b"secret")
    guard = ReadGuard(source)
    with pytest.raises(ContentReadAttemptError):
        guard.read(meta, 1024)
    with pytest.raises(ContentReadAttemptError):
        guard.read_version(meta, "v1", 1024)
    with pytest.raises(ContentReadAttemptError):
        guard.export(meta, "application/pdf", 1024)
    with pytest.raises(ContentReadAttemptError):
        asyncio.run(guard.list_versions(meta))
    assert source.calls["read"] == 0
