"""Pre-migration assessment (Req 11.1-11.7; design: Phase 6 ``AssessmentService``).

:func:`assess` reads only source metadata: ``enumerate`` and ``read_permissions``. The source
is wrapped in a :class:`ReadGuard` that raises :class:`ContentReadAttemptError` if anything
calls ``read``, ``read_version``, or ``export``, so an assessment can never transfer Content
(Req 11.1).

For every item it projects the destination exactly as a transfer would: the format
conversion and FeatureFallback plan (unsupported items and the fallback that would apply,
Req 11.3), and the destination path from the job's PathPolicy (names with characters invalid
on the destination, and paths over the destination length limit, Req 11.4). It lists shared
links and external shares (Req 11.5) and risks: unmapped users, permissions with no
destination role or a downgraded role, and a destination quota shortfall (Req 11.6).

The result is a JSON-ready :class:`AssessmentReport`; :mod:`ocm.reports.service` stores it
and renders CSV and PDF (Req 11.7).
"""

from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from ocm.connectors.interface import (
    Capability,
    ItemMeta,
    Permission,
    ProviderLimits,
    Scope,
    VersionMeta,
)
from ocm.db.permissions import PermissionOutcome
from ocm.engine.feature_fallback import ItemAction, native_formats_of, plan_fallbacks
from ocm.engine.format_converter import Conversion, ConversionKind, FormatConverter
from ocm.engine.path_policy import PATH_TOO_LONG, PathPolicy
from ocm.engine.transfer import TransferOptions, field_writer_for
from ocm.mapping.permissions import PermissionTranslator

__all__ = [
    "DEFAULT_TOP_N",
    "UNKNOWN_OWNER",
    "AssessmentReport",
    "AssessmentSource",
    "ContentReadAttemptError",
    "Destination",
    "QuotaReporter",
    "ReadGuard",
    "assess",
    "destination_quota",
]

DEFAULT_TOP_N: Final = 20
UNKNOWN_OWNER: Final = "(unknown)"
ViolationReason = Literal["invalid_chars", "path_too_long"]


class ContentReadAttemptError(RuntimeError):
    """Something tried to read Content during an assessment (Req 11.1)."""

    def __init__(self, operation: str) -> None:
        super().__init__(f"assessment must not read Content: {operation} called")
        self.operation = operation


class AssessmentSource(Protocol):
    """The metadata operations an assessment may use."""

    def supports(self, capability: Capability) -> bool: ...

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]: ...

    async def read_permissions(self, item: ItemMeta) -> list[Permission]: ...


class Destination(Protocol):
    def supports(self, capability: Capability) -> bool: ...

    def limits(self) -> ProviderLimits: ...


class QuotaReporter(Protocol):
    """Optional destination operation: free bytes, or ``None`` when unlimited or unknown."""

    async def quota(self) -> int | None: ...


async def destination_quota(dest: object) -> int | None:
    """Free bytes at the destination when it reports a quota, else ``None``."""
    quota = getattr(dest, "quota", None)
    if quota is None or not callable(quota):
        return None
    value = await quota()
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


class ReadGuard:
    """Exposes only metadata operations of ``source``; Content reads raise.

    ``calls`` counts the operations used, so tests can check that only ``enumerate`` and
    ``read_permissions`` ran.
    """

    def __init__(self, source: AssessmentSource) -> None:
        self._source = source
        self.calls: Counter[str] = Counter()

    def supports(self, capability: Capability) -> bool:
        return self._source.supports(capability)

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        self.calls["enumerate"] += 1
        return self._source.enumerate(scope)

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        self.calls["read_permissions"] += 1
        return await self._source.read_permissions(item)

    def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        raise ContentReadAttemptError("read")

    def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        raise ContentReadAttemptError("read_version")

    def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]:
        raise ContentReadAttemptError("export")

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        raise ContentReadAttemptError("list_versions")


@dataclass
class AssessmentReport:
    """Every list is sorted by path (then principal), so equal inputs give equal reports."""

    total_items: int = 0
    total_bytes: int = 0
    counts_by_type: dict[str, int] = field(default_factory=dict)
    bytes_by_user: dict[str, int] = field(default_factory=dict)
    largest: list[dict[str, Any]] = field(default_factory=list)
    total_versions: int = 0
    items_with_versions: int = 0
    unsupported: list[dict[str, Any]] = field(default_factory=list)
    path_violations: list[dict[str, Any]] = field(default_factory=list)
    shares: list[dict[str, Any]] = field(default_factory=list)
    risks: list[dict[str, Any]] = field(default_factory=list)
    dest_quota_free: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "total_items": self.total_items,
            "total_bytes": self.total_bytes,
            "counts_by_type": dict(sorted(self.counts_by_type.items())),
            "bytes_by_user": dict(sorted(self.bytes_by_user.items())),
            "largest": self.largest,
            "total_versions": self.total_versions,
            "items_with_versions": self.items_with_versions,
            "unsupported": self.unsupported,
            "path_violations": self.path_violations,
            "shares": self.shares,
            "risks": self.risks,
            "dest_quota_free": self.dest_quota_free,
        }


def _capabilities(side: Destination | AssessmentSource) -> frozenset[Capability]:
    return frozenset(c for c in Capability if side.supports(c))


def _is_share(perm: Permission) -> bool:
    return perm.external or perm.principal_type in ("anyone", "domain")


def _largest(items: Iterable[ItemMeta], top_n: int) -> list[dict[str, Any]]:
    files = (m for m in items if not m.type.is_container)
    top = heapq.nsmallest(top_n, files, key=lambda m: (-m.size, m.path, m.source_id))
    return [{"path": m.path, "type": m.type.value, "size": m.size} for m in top]


async def assess(
    source: AssessmentSource,
    scope: Scope,
    dest: Destination,
    *,
    options: TransferOptions | None = None,
    translator: PermissionTranslator | None = None,
    dest_quota_free: int | None = None,
    top_n: int = DEFAULT_TOP_N,
    path_policy: PathPolicy | None = None,
) -> AssessmentReport:
    """Assess ``scope`` of ``source`` for migration to ``dest`` (module docstring).

    ``source`` is wrapped in a :class:`ReadGuard` unless it already is one. Permissions are
    read only when the source supports ``Capability.PERMISSIONS``; risks from them need a
    ``translator`` (the job's :class:`PermissionTranslator`).
    """
    opts = options or TransferOptions()
    guard = source if isinstance(source, ReadGuard) else ReadGuard(source)
    policy = path_policy or PathPolicy(opts.substitution)
    limits = dest.limits()
    source_caps, dest_caps = _capabilities(guard), _capabilities(dest)
    converter = FormatConverter(convert_to_native=opts.convert_to_native)
    dest_formats = native_formats_of(dest)
    dest_fields = field_writer_for(dest) is not None
    read_perms = Capability.PERMISSIONS in source_caps

    report = AssessmentReport(dest_quota_free=dest_quota_free)
    seen: list[ItemMeta] = []
    dest_paths: dict[str, str] = {}
    counts: Counter[str] = Counter()
    by_user: defaultdict[str, int] = defaultdict(int)
    unmapped: defaultdict[str, int] = defaultdict(int)
    risks: list[dict[str, Any]] = []
    root = opts.dest_root.path

    async for meta in guard.enumerate(scope):
        seen.append(meta)
        counts[meta.type.value] += 1
        if not meta.type.is_container:
            report.total_bytes += meta.size
            by_user[meta.owner or UNKNOWN_OWNER] += meta.size
            report.total_versions += max(meta.version_count, 1)
            if meta.version_count > 1:
                report.items_with_versions += 1

        if meta.type.is_container:
            conversion = Conversion(ConversionKind.NONE, meta.name, meta.mime_type)
        else:
            conversion = converter.plan(
                meta.name,
                meta.mime_type,
                dest_native_import=Capability.NATIVE_IMPORT in dest_caps,
            )
        plan = plan_fallbacks(
            meta,
            conversion,
            opts.request,
            source_caps,
            dest_caps,
            dest_fields=dest_fields,
            dest_formats=dest_formats,
            rules=opts.fallbacks,
        )
        for fallback in plan.fallbacks:
            report.unsupported.append(
                {
                    "path": meta.path,
                    "feature": fallback.feature.value,
                    "fallback": fallback.action.value,
                    "reason": fallback.reason,
                }
            )

        parent_path = dest_paths.get(meta.parent_id or "", root)
        name = plan.conversion.name if plan.action is ItemAction.COPY else meta.name
        resolved = policy.resolve(parent_path, name, limits)
        dest_paths[meta.source_id] = resolved.dest_path
        reasons: list[ViolationReason] = []
        if resolved.original_name is not None:
            reasons.append("invalid_chars")
        if resolved.error_code == PATH_TOO_LONG:
            reasons.append("path_too_long")
        for reason in reasons:
            report.path_violations.append(
                {
                    "path": meta.path,
                    "projected_path": resolved.dest_path,
                    "reason": reason,
                    "length": len(resolved.dest_path),
                    "limit": limits.max_path_length,
                }
            )

        if not read_perms:
            continue
        perms = [p for p in await guard.read_permissions(meta) if not p.inherited]
        for perm in perms:
            if _is_share(perm):
                report.shares.append(
                    {
                        "path": meta.path,
                        "principal": perm.principal,
                        "principal_type": perm.principal_type,
                        "role": perm.role,
                        "external": perm.external,
                    }
                )
        if translator is None:
            continue
        for planned in translator.plan(perms):
            if planned.outcome is PermissionOutcome.SKIPPED_UNMAPPED:
                unmapped[planned.source.principal] += 1
            elif planned.outcome is PermissionOutcome.FAILED:
                risks.append(_risk("no_equivalent_role", meta.path, planned.source, planned.reason))
            elif planned.outcome is PermissionOutcome.DOWNGRADED and planned.dest is not None:
                risk = _risk("role_downgraded", meta.path, planned.source, planned.reason)
                risk["dest_role"] = planned.dest.role
                risks.append(risk)

    report.total_items = len(seen)
    report.counts_by_type = dict(counts)
    report.bytes_by_user = dict(by_user)
    report.largest = _largest(seen, top_n)
    for principal, count in unmapped.items():
        risks.append(
            {"kind": "unmapped_user", "path": None, "principal": principal, "permissions": count}
        )
    if dest_quota_free is not None and report.total_bytes > dest_quota_free:
        risks.append(
            {
                "kind": "quota_shortfall",
                "path": None,
                "principal": None,
                "required_bytes": report.total_bytes,
                "free_bytes": dest_quota_free,
                "shortfall_bytes": report.total_bytes - dest_quota_free,
            }
        )
    report.unsupported.sort(key=lambda r: (r["path"], r["feature"]))
    report.path_violations.sort(key=lambda r: (r["path"], r["reason"]))
    report.shares.sort(key=lambda r: (r["path"], r["principal"], r["role"]))
    report.risks = sorted(risks, key=_risk_key)
    return report


def _risk(kind: str, path: str, perm: Permission, reason: str | None) -> dict[str, Any]:
    return {
        "kind": kind,
        "path": path,
        "principal": perm.principal,
        "source_role": perm.role,
        "reason": reason,
    }


def _risk_key(risk: dict[str, Any]) -> tuple[str, str, str]:
    return (risk["kind"], risk.get("path") or "", risk.get("principal") or "")


def report_tables(data: dict[str, Any]) -> list[tuple[str, Sequence[str], list[list[object]]]]:
    """The assessment as ``(section, columns, rows)`` tables for CSV and PDF export."""
    tables: list[tuple[str, Sequence[str], list[list[object]]]] = [
        (
            "counts_by_type",
            ("type", "count"),
            [[k, v] for k, v in data.get("counts_by_type", {}).items()],
        ),
        (
            "bytes_by_user",
            ("owner", "bytes"),
            [[k, v] for k, v in data.get("bytes_by_user", {}).items()],
        ),
        (
            "largest",
            ("path", "type", "size"),
            [[r["path"], r["type"], r["size"]] for r in data.get("largest", [])],
        ),
        (
            "unsupported",
            ("path", "feature", "fallback", "reason"),
            [[r["path"], r["feature"], r["fallback"], r["reason"]] for r in data["unsupported"]],
        ),
        (
            "path_violations",
            ("path", "projected_path", "reason", "length", "limit"),
            [
                [r["path"], r["projected_path"], r["reason"], r["length"], r["limit"]]
                for r in data.get("path_violations", [])
            ],
        ),
        (
            "shares",
            ("path", "principal", "principal_type", "role", "external"),
            [
                [r["path"], r["principal"], r["principal_type"], r["role"], r["external"]]
                for r in data.get("shares", [])
            ],
        ),
        (
            "risks",
            ("kind", "path", "principal", "detail"),
            [
                [
                    r["kind"],
                    r.get("path"),
                    r.get("principal"),
                    ", ".join(
                        f"{k}={v}"
                        for k, v in sorted(r.items())
                        if k not in ("kind", "path", "principal") and v is not None
                    ),
                ]
                for r in data.get("risks", [])
            ],
        ),
    ]
    return tables
