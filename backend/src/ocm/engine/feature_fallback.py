"""FeatureFallback: what to do when the destination lacks a feature an item uses (Req 3.3).

:func:`plan_fallbacks` is pure: from the source item, the planned format conversion, the job's
feature options, and both sides' capabilities it returns a :class:`FallbackPlan`, which says
whether to copy, skip or fail the item, how to copy it, and every :class:`Fallback` applied.
``transfer_item`` stores the fallbacks on the item (``migration_items.fallbacks_json``), so
they appear in the item report. The documented fallbacks:

=============  ==========================================  =================================
Feature        When                                        Fallback (``action``)
=============  ==========================================  =================================
format         Box Note, Dropbox Paper (or another         the configured rule: ``exported``
               non-downloadable file), or a Google native  to a format the source can
               type with no Office equivalent, and the     render, ``skipped`` (also when
               destination cannot store it natively        an export is impossible), or
                                                           ``failed`` (``UNSUPPORTED_FORMAT``)
versions       ``versions`` on, the item has prior         ``current_version_only``
               versions, and a side lacks ``VERSIONS`` or
               the item is converted
timestamps     ``preserve_timestamps`` on and the          ``dropped``
               destination lacks ``TIMESTAMPS``
permissions    ``permissions`` on and a side lacks         ``dropped``
               ``PERMISSIONS``
metadata       ``metadata.enabled`` and the destination    ``sidecar`` (``<name>.metadata
               has no library columns, or a column is      .json`` next to the file) or
               unmapped or incompatible                    ``dropped``, per
                                                           ``metadata.unmapped``
=============  ==========================================  =================================

Format rules are configured per kind in ``options_json.fallbacks``, for example
``{"box_note": "export:application/pdf", "dropbox_paper": "skip"}``. A rule is ``skip``,
``fail``, ``export`` (the item's own export format, such as Dropbox's ``export_as``) or
``export:<mime type>``. Defaults: :data:`DEFAULT_FORMAT_RULES`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Literal

from ocm.connectors.box import BOX_NOTE_MIME, BoxConnector
from ocm.connectors.interface import Capability, ItemMeta
from ocm.engine.format_converter import (
    DOCX,
    UNSUPPORTED_FORMAT,
    Conversion,
    ConversionKind,
)
from ocm.engine.metadata_columns import (
    MetadataColumnMapper,
    MetadataOptions,
    UnmappedPolicy,
)

__all__ = [
    "DEFAULT_FORMAT_RULES",
    "Fallback",
    "FallbackAction",
    "FallbackPlan",
    "FallbackRules",
    "Feature",
    "FeatureRequest",
    "FormatRule",
    "ItemAction",
    "ProprietaryKind",
    "classify",
    "native_formats_of",
    "plan_fallbacks",
]


class Feature(StrEnum):
    FORMAT = "format"
    VERSIONS = "versions"
    TIMESTAMPS = "timestamps"
    PERMISSIONS = "permissions"
    METADATA = "metadata"


class FallbackAction(StrEnum):
    EXPORTED = "exported"
    SKIPPED = "skipped"
    FAILED = "failed"
    CURRENT_VERSION_ONLY = "current_version_only"
    DROPPED = "dropped"
    SIDECAR = "sidecar"
    WRITE_FAILED = "write_failed"  # set by transfer_item when a metadata write fails


class ProprietaryKind(StrEnum):
    """Source formats other providers cannot store or open as is."""

    BOX_NOTE = "box_note"
    DROPBOX_PAPER = "dropbox_paper"
    NON_DOWNLOADABLE = "non_downloadable"  # other files with is_downloadable=false
    GOOGLE_NATIVE = "google_native"  # Google native types without an Office equivalent


class ItemAction(StrEnum):
    COPY = "copy"
    SKIP = "skip"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class Fallback:
    """One fallback applied to an item, as stored in ``fallbacks_json``."""

    feature: Feature
    action: FallbackAction
    reason: str
    detail: Mapping[str, str] = field(default_factory=dict, hash=False)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "feature": self.feature.value,
            "action": self.action.value,
            "reason": self.reason,
        }
        if self.detail:
            out["detail"] = dict(sorted(self.detail.items()))
        return out


@dataclass(frozen=True, slots=True)
class FormatRule:
    action: Literal["export", "skip", "fail"]
    mime_type: str | None = None  # export only; None means the item's own export format

    @classmethod
    def parse(cls, raw: object) -> FormatRule:
        if raw in ("skip", "fail", "export"):
            return cls(raw)
        if isinstance(raw, str) and raw.startswith("export:"):
            mime = raw.removeprefix("export:").strip()
            if "/" in mime and " " not in mime:
                return cls("export", mime)
        raise ValueError(f"fallback rule must be skip, fail, export or export:<mime>: {raw!r}")


DEFAULT_FORMAT_RULES: Final[Mapping[ProprietaryKind, FormatRule]] = {
    # Box exposes no export API, so Box Notes cannot be rendered for another provider.
    ProprietaryKind.BOX_NOTE: FormatRule("skip"),
    ProprietaryKind.DROPBOX_PAPER: FormatRule("export"),
    ProprietaryKind.NON_DOWNLOADABLE: FormatRule("export"),
    # Same as Req 2.4: native types with no Office equivalent (Forms, Sites) fail.
    ProprietaryKind.GOOGLE_NATIVE: FormatRule("fail"),
}


@dataclass(frozen=True, slots=True)
class FallbackRules:
    """Parsed ``options_json.fallbacks``: format rule per :class:`ProprietaryKind`."""

    formats: Mapping[ProprietaryKind, FormatRule] = field(
        default_factory=lambda: dict(DEFAULT_FORMAT_RULES)
    )

    @classmethod
    def from_json(cls, raw: object) -> FallbackRules:
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("options_json.fallbacks must be an object")
        formats = dict(DEFAULT_FORMAT_RULES)
        for key, value in raw.items():
            try:
                kind = ProprietaryKind(key)
            except ValueError:
                raise ValueError(f"unknown fallback kind {key!r}") from None
            formats[kind] = FormatRule.parse(value)
        return cls(formats)

    def rule(self, kind: ProprietaryKind) -> FormatRule:
        return self.formats.get(kind, DEFAULT_FORMAT_RULES[kind])


@dataclass(frozen=True, slots=True)
class FeatureRequest:
    """The features the job asks for (from ``options_json``)."""

    versions: bool = False
    timestamps: bool = True
    permissions: bool = False
    metadata: MetadataOptions = field(default_factory=MetadataOptions)


@dataclass(frozen=True, slots=True)
class FallbackPlan:
    action: ItemAction
    conversion: Conversion  # the conversion to use when copying
    copy_versions: bool
    write_permissions: bool
    fields: Mapping[str, object]  # library column values for write_fields
    sidecar: Mapping[str, str] | None  # source fields for a metadata sidecar file
    fallbacks: tuple[Fallback, ...]
    error_code: str | None = None  # set when action is FAIL

    def to_json(self) -> list[dict[str, Any]]:
        return [f.to_json() for f in self.fallbacks]


# ----- format -------------------------------------------------------------------------

# Dropbox ``export_info.export_as`` (and similar) format names to MIME type and extension.
_EXPORT_FORMATS: Final[Mapping[str, tuple[str, str]]] = {
    "html": ("text/html", ".html"),
    "markdown": ("text/markdown", ".md"),
    "md": ("text/markdown", ".md"),
    "txt": ("text/plain", ".txt"),
    "text": ("text/plain", ".txt"),
    "pdf": ("application/pdf", ".pdf"),
    "docx": (DOCX, ".docx"),
}
_EXTENSIONS: Final[Mapping[str, str]] = {mime: ext for mime, ext in _EXPORT_FORMATS.values()}
_PROPRIETARY_EXTENSIONS: Final = (".boxnote", ".paper")


def classify(meta: ItemMeta, conversion: Conversion) -> ProprietaryKind | None:
    """The proprietary kind of a source file, or None for an ordinary file."""
    if meta.type.is_container:
        return None
    if meta.mime_type == BOX_NOTE_MIME:
        return ProprietaryKind.BOX_NOTE
    if meta.extra.get("is_downloadable") == "false":
        if meta.name.lower().endswith(".paper"):
            return ProprietaryKind.DROPBOX_PAPER
        return ProprietaryKind.NON_DOWNLOADABLE
    if conversion.kind is ConversionKind.UNSUPPORTED:
        return ProprietaryKind.GOOGLE_NATIVE
    return None


def _default_export_mime(meta: ItemMeta) -> str | None:
    export_as = meta.extra.get("export_as")
    if export_as is None:
        return None
    if "/" in export_as:  # already a MIME type
        return export_as
    found = _EXPORT_FORMATS.get(export_as.strip().lower().lstrip("."))
    return found[0] if found else None


def _export_name(name: str, mime_type: str) -> str:
    ext = _EXTENSIONS.get(mime_type)
    if ext is None:
        return name
    lower = name.lower()
    for proprietary in _PROPRIETARY_EXTENSIONS:
        if lower.endswith(proprietary) and len(name) > len(proprietary):
            return name[: -len(proprietary)] + ext
    return name if lower.endswith(ext) else name + ext


@dataclass(frozen=True, slots=True)
class _FormatDecision:
    action: ItemAction
    conversion: Conversion
    fallback: Fallback | None


def _decide_format(
    meta: ItemMeta,
    conversion: Conversion,
    source_caps: frozenset[Capability],
    dest_formats: frozenset[ProprietaryKind],
    rules: FallbackRules,
) -> _FormatDecision:
    kind = classify(meta, conversion)
    if kind is None or kind in dest_formats:
        return _FormatDecision(ItemAction.COPY, conversion, None)
    rule = rules.rule(kind)
    if rule.action == "fail":
        failed = Fallback(Feature.FORMAT, FallbackAction.FAILED, kind.value)
        return _FormatDecision(ItemAction.FAIL, conversion, failed)
    if rule.action == "skip":
        skipped = Fallback(Feature.FORMAT, FallbackAction.SKIPPED, kind.value)
        return _FormatDecision(ItemAction.SKIP, conversion, skipped)
    mime = rule.mime_type or _default_export_mime(meta)
    if mime is None or Capability.EXPORT not in source_caps:
        cause = "no_export_format" if mime is None else "source_cannot_export"
        detail = {"cause": cause} | ({"mime_type": mime} if mime else {})
        skipped = Fallback(Feature.FORMAT, FallbackAction.SKIPPED, kind.value, detail)
        return _FormatDecision(ItemAction.SKIP, conversion, skipped)
    exported = Conversion(ConversionKind.EXPORT, _export_name(meta.name, mime), mime)
    fallback = Fallback(Feature.FORMAT, FallbackAction.EXPORTED, kind.value, {"mime_type": mime})
    return _FormatDecision(ItemAction.COPY, exported, fallback)


# ----- the plan -----------------------------------------------------------------------


def _missing_side(
    capability: Capability, source_caps: frozenset[Capability], dest_caps: frozenset[Capability]
) -> str | None:
    if capability not in source_caps:
        return "source_unsupported"
    if capability not in dest_caps:
        return "destination_unsupported"
    return None


def _columns(keys: Iterable[str]) -> dict[str, str]:
    return {"columns": ",".join(sorted(keys))}


def plan_fallbacks(
    meta: ItemMeta,
    conversion: Conversion,
    request: FeatureRequest,
    source_caps: frozenset[Capability],
    dest_caps: frozenset[Capability],
    *,
    dest_fields: bool = False,
    dest_formats: frozenset[ProprietaryKind] = frozenset(),
    rules: FallbackRules | None = None,
) -> FallbackPlan:
    """Decide how to transfer ``meta`` and which fallbacks apply (pure).

    ``conversion`` is :meth:`FormatConverter.plan`'s result (the plain copy for folders).
    ``dest_fields`` says whether the destination can write library columns
    (``write_fields``); ``dest_formats`` lists the proprietary kinds it stores natively
    (for example Box Notes on Box).
    """
    rules = rules or FallbackRules()
    fallbacks: list[Fallback] = []
    decision = _decide_format(meta, conversion, source_caps, dest_formats, rules)
    if decision.fallback is not None:
        fallbacks.append(decision.fallback)
    if decision.action is not ItemAction.COPY:
        return FallbackPlan(
            action=decision.action,
            conversion=decision.conversion,
            copy_versions=False,
            write_permissions=False,
            fields={},
            sidecar=None,
            fallbacks=tuple(fallbacks),
            error_code=UNSUPPORTED_FORMAT if decision.action is ItemAction.FAIL else None,
        )
    conversion = decision.conversion
    is_file = not meta.type.is_container

    copy_versions = False
    if request.versions and is_file:
        missing = _missing_side(Capability.VERSIONS, source_caps, dest_caps)
        if conversion.kind is not ConversionKind.NONE:
            missing = "converted"
        copy_versions = missing is None
        if missing is not None and meta.version_count > 1:
            fallbacks.append(
                Fallback(
                    Feature.VERSIONS,
                    FallbackAction.CURRENT_VERSION_ONLY,
                    missing,
                    {"version_count": str(meta.version_count)},
                )
            )

    if (
        request.timestamps
        and Capability.TIMESTAMPS not in dest_caps
        and (meta.created_at is not None or meta.modified_at is not None)
    ):
        fallbacks.append(
            Fallback(Feature.TIMESTAMPS, FallbackAction.DROPPED, "destination_unsupported")
        )

    write_permissions = False
    if request.permissions:
        missing = _missing_side(Capability.PERMISSIONS, source_caps, dest_caps)
        write_permissions = missing is None
        if missing is not None:
            fallbacks.append(Fallback(Feature.PERMISSIONS, FallbackAction.DROPPED, missing))

    fields: Mapping[str, object] = {}
    sidecar: Mapping[str, str] | None = None
    options = request.metadata
    if options.enabled and is_file:
        columns = MetadataColumnMapper(options).map(meta)
        keep = options.unmapped is UnmappedPolicy.SIDECAR
        action = FallbackAction.SIDECAR if keep else FallbackAction.DROPPED
        if not dest_fields:
            if columns.values:
                fallbacks.append(
                    Fallback(
                        Feature.METADATA,
                        action,
                        "destination_has_no_columns",
                        _columns(columns.values),
                    )
                )
                sidecar = dict(columns.values) if keep else None
        else:
            fields = dict(columns.fields)
            if columns.unmapped:
                fallbacks.append(
                    Fallback(Feature.METADATA, action, "unmapped", _columns(columns.unmapped))
                )
            if columns.incompatible:
                detail = _columns(columns.incompatible) | {
                    f"reason:{k}": v for k, v in columns.incompatible.items()
                }
                fallbacks.append(Fallback(Feature.METADATA, action, "incompatible", detail))
            leftover = columns.leftover
            sidecar = leftover if keep and leftover else None

    return FallbackPlan(
        action=ItemAction.COPY,
        conversion=conversion,
        copy_versions=copy_versions,
        write_permissions=write_permissions,
        fields=fields,
        sidecar=sidecar,
        fallbacks=tuple(fallbacks),
    )


# ----- destination facts (not pure: inspects the connector) ----------------------------


def native_formats_of(dest: object) -> frozenset[ProprietaryKind]:
    """Proprietary kinds the destination stores natively (Box Notes on Box)."""
    connector = getattr(dest, "connector", dest)
    if isinstance(connector, BoxConnector):
        return frozenset({ProprietaryKind.BOX_NOTE})
    return frozenset()
