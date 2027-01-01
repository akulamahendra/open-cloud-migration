"""Property test for FeatureFallback (task 10.7).

Feature: open-cloud-migration, Property 14: Unsupported feature fallback recorded.
For any source item, requested features, capability sets and fallback rules,
``plan_fallbacks`` records exactly one fallback for each requested feature the destination
(or source) cannot carry, and none for a supported or unrequested feature.

**Validates: Requirements 3.3**

The expected fallbacks are computed by an oracle written from the fallback table in
``ocm.engine.feature_fallback``'s docstring. For library columns the oracle uses
``MetadataColumnMapper`` (Req 3.4, tested on its own) to learn which columns are unmapped or
incompatible, and checks only how those are recorded.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors.box import BOX_NOTE_MIME
from ocm.connectors.interface import Capability, ItemMeta, ItemType
from ocm.connectors.sharepoint import FIELD_PREFIX
from ocm.engine.feature_fallback import (
    FallbackRules,
    FeatureRequest,
    ItemAction,
    ProprietaryKind,
    plan_fallbacks,
)
from ocm.engine.format_converter import UNSUPPORTED_FORMAT, Conversion, ConversionKind
from ocm.engine.metadata_columns import MetadataColumnMapper, MetadataOptions, UnmappedPolicy

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
GOOGLE_FORM = "application/vnd.google-apps.form"

# export_as values and the MIME type the documented default export resolves them to.
EXPORT_AS: Mapping[str | None, str | None] = {
    None: None,
    "markdown": "text/markdown",
    "html": "text/html",
    "pdf": "application/pdf",
    "application/pdf": "application/pdf",
    "hieroglyphs": None,
}
RAW_RULES = ("skip", "fail", "export", "export:application/pdf", "export:text/plain")
FIELD_KEYS = ("Department", "Budget", "Notes", "id", "_UIVersion")
FIELD_VALUES = ("Finance", "12", "abc", "true", '["a", "b"]')

Entry = tuple[str, str, str]  # (feature, action, reason)


@dataclass(frozen=True)
class Case:
    meta: ItemMeta
    conversion: Conversion
    request: FeatureRequest
    source_caps: frozenset[Capability]
    dest_caps: frozenset[Capability]
    dest_fields: bool
    dest_formats: frozenset[ProprietaryKind]
    raw_rules: Mapping[str, str]


@st.composite
def items(draw: st.DrawFn) -> tuple[ItemMeta, Conversion]:
    item_type = draw(st.sampled_from([ItemType.FILE, ItemType.FILE, ItemType.FOLDER]))
    name = draw(st.sampled_from(["a.txt", "Spec.paper", "Ideas.boxnote", "Survey", "x.docx"]))
    mime = draw(
        st.sampled_from([None, "text/plain", BOX_NOTE_MIME, GOOGLE_FORM, "application/pdf"])
    )
    extra: dict[str, str] = {}
    downloadable = draw(st.sampled_from([None, "true", "false"]))
    if downloadable is not None:
        extra["is_downloadable"] = downloadable
    export_as = draw(st.sampled_from(list(EXPORT_AS)))
    if export_as is not None:
        extra["export_as"] = export_as
    fields = draw(
        st.dictionaries(st.sampled_from(FIELD_KEYS), st.sampled_from(FIELD_VALUES), max_size=4)
    )
    extra.update({FIELD_PREFIX + key: value for key, value in fields.items()})
    meta = ItemMeta(
        source_id="s1",
        name=name,
        path=f"/{name}",
        type=item_type,
        mime_type=mime,
        created_at=draw(st.sampled_from([None, T0])),
        modified_at=draw(st.sampled_from([None, T0])),
        version_count=draw(st.integers(min_value=1, max_value=4)),
        extra=extra,
    )
    if item_type.is_container:
        kind = ConversionKind.NONE
    else:
        kind = draw(st.sampled_from(list(ConversionKind)))
    return meta, Conversion(kind, name, mime)


column_rules = st.one_of(
    st.none(),
    st.sampled_from(["Dept", "Budget", "id"]),
    st.fixed_dictionaries(
        {"column": st.sampled_from(["Dept", "Budget", "Notes"])},
        optional={"type": st.sampled_from(["text", "number", "boolean", "multichoice"])},
    ),
)

metadata_options = st.builds(
    lambda enabled, identity, unmapped, rules: MetadataOptions.from_json(
        {"enabled": enabled, "identity": identity, "unmapped": unmapped, "map": rules}
    ),
    st.booleans(),
    st.booleans(),
    st.sampled_from(["drop", "sidecar"]),
    st.dictionaries(st.sampled_from(FIELD_KEYS), column_rules, max_size=3),
)

capability_sets = st.frozensets(st.sampled_from(list(Capability)))


@st.composite
def cases(draw: st.DrawFn) -> Case:
    meta, conversion = draw(items())
    request = FeatureRequest(
        versions=draw(st.booleans()),
        timestamps=draw(st.booleans()),
        permissions=draw(st.booleans()),
        metadata=draw(metadata_options),
    )
    return Case(
        meta=meta,
        conversion=conversion,
        request=request,
        source_caps=draw(capability_sets),
        dest_caps=draw(capability_sets),
        dest_fields=draw(st.booleans()),
        dest_formats=draw(st.frozensets(st.sampled_from(list(ProprietaryKind)))),
        raw_rules=draw(
            st.dictionaries(
                st.sampled_from([k.value for k in ProprietaryKind]), st.sampled_from(RAW_RULES)
            )
        ),
    )


# ----- oracle ---------------------------------------------------------------------------

DEFAULT_RULES = {"box_note": "skip", "dropbox_paper": "export", "non_downloadable": "export"}
DEFAULT_RULES["google_native"] = "fail"


def proprietary_kind(meta: ItemMeta, conversion: Conversion) -> str | None:
    if meta.type.is_container:
        return None
    if meta.mime_type == BOX_NOTE_MIME:
        return "box_note"
    if meta.extra.get("is_downloadable") == "false":
        return "dropbox_paper" if meta.name.lower().endswith(".paper") else "non_downloadable"
    if conversion.kind is ConversionKind.UNSUPPORTED:
        return "google_native"
    return None


def expected_format(case: Case) -> tuple[ItemAction, Entry | None, bool]:
    """(item action, format fallback, exported) for the documented format rules."""
    kind = proprietary_kind(case.meta, case.conversion)
    if kind is None or ProprietaryKind(kind) in case.dest_formats:
        return ItemAction.COPY, None, False
    rule = case.raw_rules.get(kind, DEFAULT_RULES[kind])
    if rule == "fail":
        return ItemAction.FAIL, ("format", "failed", kind), False
    if rule == "skip":
        return ItemAction.SKIP, ("format", "skipped", kind), False
    default_mime = EXPORT_AS[case.meta.extra.get("export_as")]
    mime = rule.removeprefix("export:") if ":" in rule else default_mime
    if mime is None or Capability.EXPORT not in case.source_caps:
        return ItemAction.SKIP, ("format", "skipped", kind), False
    return ItemAction.COPY, ("format", "exported", kind), True


def missing(cap: Capability, case: Case) -> str | None:
    if cap not in case.source_caps:
        return "source_unsupported"
    if cap not in case.dest_caps:
        return "destination_unsupported"
    return None


def expected_entries(case: Case) -> tuple[ItemAction, list[Entry]]:
    action, format_entry, exported = expected_format(case)
    entries: list[Entry] = [format_entry] if format_entry else []
    if action is not ItemAction.COPY:
        return action, entries  # nothing is copied, so no other feature is lost
    meta, request = case.meta, case.request
    is_file = not meta.type.is_container
    converted = exported or case.conversion.kind is not ConversionKind.NONE

    if request.versions and is_file and meta.version_count > 1:
        lacking = "converted" if converted else missing(Capability.VERSIONS, case)
        if lacking is not None:
            entries.append(("versions", "current_version_only", lacking))
    has_times = meta.created_at is not None or meta.modified_at is not None
    if request.timestamps and has_times and Capability.TIMESTAMPS not in case.dest_caps:
        entries.append(("timestamps", "dropped", "destination_unsupported"))
    if request.permissions and (lacking := missing(Capability.PERMISSIONS, case)) is not None:
        entries.append(("permissions", "dropped", lacking))

    options = request.metadata
    if options.enabled and is_file:
        columns = MetadataColumnMapper(options).map(meta)
        verb = "sidecar" if options.unmapped is UnmappedPolicy.SIDECAR else "dropped"
        if not case.dest_fields:
            if columns.values:
                entries.append(("metadata", verb, "destination_has_no_columns"))
        else:
            if columns.unmapped:
                entries.append(("metadata", verb, "unmapped"))
            if columns.incompatible:
                entries.append(("metadata", verb, "incompatible"))
    return action, entries


def column_detail(case: Case, reason: str) -> list[str]:
    columns = MetadataColumnMapper(case.request.metadata).map(case.meta)
    keys = {
        "destination_has_no_columns": columns.values,
        "unmapped": columns.unmapped,
        "incompatible": columns.incompatible,
    }[reason]
    return sorted(keys)


# ----- the property ---------------------------------------------------------------------


@given(cases())
def test_every_unsupported_requested_feature_records_exactly_one_fallback(case: Case) -> None:
    """Feature: open-cloud-migration, Property 14: Unsupported feature fallback recorded.

    **Validates: Requirements 3.3**
    """
    plan = plan_fallbacks(
        case.meta,
        case.conversion,
        case.request,
        case.source_caps,
        case.dest_caps,
        dest_fields=case.dest_fields,
        dest_formats=case.dest_formats,
        rules=FallbackRules.from_json(dict(case.raw_rules)),
    )
    action, entries = expected_entries(case)
    recorded = [(f["feature"], f["action"], f["reason"]) for f in plan.to_json()]

    # Exactly the expected fallbacks: one per lacking feature (per reason for columns),
    # none for a supported or unrequested feature.
    assert Counter(recorded) == Counter(entries)
    assert len(set(recorded)) == len(recorded)
    assert plan.action is action
    assert plan.error_code == (UNSUPPORTED_FORMAT if action is ItemAction.FAIL else None)

    # What is applied agrees with what is recorded.
    features = {feature for feature, _, _ in recorded}
    if action is ItemAction.COPY:
        wants_versions = case.request.versions and not case.meta.type.is_container
        versions_ok = (
            wants_versions
            and plan.conversion.kind is ConversionKind.NONE
            and missing(Capability.VERSIONS, case) is None
        )
        assert plan.copy_versions == versions_ok
        if "versions" in features:
            assert not plan.copy_versions
        assert plan.write_permissions == (
            case.request.permissions and missing(Capability.PERMISSIONS, case) is None
        )
        exported = ("format", "exported") in {(f, a) for f, a, _ in recorded}
        assert (plan.conversion.kind is ConversionKind.EXPORT) == (
            exported or case.conversion.kind is ConversionKind.EXPORT
        )
    else:
        assert not plan.copy_versions and not plan.write_permissions
        assert plan.fields == {} and plan.sidecar is None

    # Column fallbacks name exactly the columns that were not written.
    for f in plan.to_json():
        if f["feature"] == "metadata":
            assert f["detail"]["columns"].split(",") == column_detail(case, f["reason"])
    if plan.sidecar is not None:
        assert "metadata" in features and case.request.metadata.unmapped is UnmappedPolicy.SIDECAR

    # The record is what transfer_item stores in migration_items.fallbacks_json.
    assert json.loads(json.dumps(plan.to_json())) == plan.to_json()
