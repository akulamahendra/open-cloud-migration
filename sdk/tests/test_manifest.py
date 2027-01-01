"""The ocm-plugin.toml manifest parser, writer and JSON Schema (Req 4.1)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ocm_connector_sdk import Capability, ConformanceResult, ManifestError
from ocm_connector_sdk.manifest import (
    CONNECTOR_KINDS,
    CORE_OPERATIONS,
    FIELDS,
    MANIFEST_FILENAME,
    OPERATIONS,
    PATTERNS,
    REQUIRED_TABLES,
    SIGNATURE_FIELDS,
    SIGNATURE_METHODS,
    json_schema,
    load_manifest,
    parse_manifest,
)

SHA = "ab" * 32
WHEEL = "ocm_connector_example-1.0.0-py3-none-any.whl"

HEAD = """
manifest_version = 1

[plugin]
name = "ocm-connector-example"
version = "1.0.0"
interface_version = "1.1.0"
author = "Jane Doe <jane@example.com>"
license = "Apache-2.0"
platform_compat = ">=0.1, <1.0"

[connector]
entry_point = "ocm_example.connector:ExampleConnector"
kind = "storage"
capabilities = ["hash", "versions"]
"""

MINISIGN = f"""
[signature]
method = "minisign"
artifact = "{WHEEL}"
artifact_sha256 = "{SHA}"
signature_file = "{WHEEL}.minisig"
public_key = "RWQf6LRCGA9i53mlYecO4IzT51TGPpvWucNSCh1CBM0QTaLn73Y7GFO3"
"""

CONFORMANCE = f"""
[conformance]
suite_version = "0.1.0"
interface_version = "1.1.0"
passed = 14
failed = 0
skipped = 2
run_at = 2025-01-02T03:04:05+00:00
report_sha256 = "{SHA}"
"""


def errors_of(text: str) -> tuple[str, ...]:
    with pytest.raises(ManifestError) as exc:
        parse_manifest(text)
    return exc.value.errors


def test_parses_a_signed_manifest_with_conformance_metadata() -> None:
    m = parse_manifest(HEAD + MINISIGN + CONFORMANCE)
    assert (m.name, m.version, m.interface_version, m.kind) == (
        "ocm-connector-example",
        "1.0.0",
        "1.1.0",
        "storage",
    )
    assert m.entry_point == "ocm_example.connector:ExampleConnector"
    assert m.capabilities == (Capability.HASH, Capability.VERSIONS)
    # Operations default to the core set plus those the capabilities enable.
    assert m.operations == (*CORE_OPERATIONS, "restore_version", "list_versions", "read_version")
    assert m.signature.signed and m.signature.artifact_sha256 == SHA
    assert m.conformance == ConformanceResult(
        "0.1.0", "1.1.0", 14, 0, 2, datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC), SHA
    )
    assert m.conformance.ok


def test_unsigned_and_sigstore_manifests() -> None:
    unsigned = parse_manifest(HEAD + '[signature]\nmethod = "none"\n')
    assert not unsigned.signature.signed and unsigned.conformance is None
    sigstore = f"""
[signature]
method = "sigstore"
artifact = "{WHEEL}"
artifact_sha256 = "{SHA}"
signature_file = "{WHEEL}.sigstore.json"
identity = "jane@example.com"
issuer = "https://github.com/login/oauth"
"""
    assert parse_manifest(HEAD + sigstore).signature.issuer == "https://github.com/login/oauth"


def test_every_problem_is_reported_with_its_location() -> None:
    text = """
manifest_version = 2
extra = 1

[plugin]
name = "Bad Name"
version = "one"
interface_version = "1.1"
author = ""
license = "MIT"
platform_compat = "newest"
surprise = true

[connector]
entry_point = "no-colon"
kind = "fax"
capabilities = ["hash", "teleport", "hash"]
operations = ["changes", "fly"]

[signature]
method = "minisign"
identity = "x"

[conformance]
suite_version = "0.1.0"
interface_version = "1.1.0"
passed = true
failed = -1
run_at = 2025-01-02T03:04:05
"""
    errors = errors_of(text)
    expected = [
        "manifest_version: must be 1",
        "extra: unknown key",
        "plugin.surprise: unknown key",
        "plugin.name: does not match the name format",
        "plugin.version: does not match the version format",
        "plugin.interface_version: does not match the semver format",
        "plugin.author: must be a non-empty string",
        "plugin.platform_compat: does not match the specifiers format",
        "connector.entry_point: does not match the entry_point format",
        "connector.capabilities: must not repeat entries",
        "connector.kind: must be one of storage, mail, chat, database",
        "connector.operations: changes needs capability cdc or change_feed",
        "connector.operations: unknown operation fly",
        "signature.artifact: required for method minisign",
        "signature.public_key: required for method minisign",
        "signature.identity: not allowed for method minisign",
        "conformance.passed: must be a non-negative integer",
        "conformance.failed: must be a non-negative integer",
        "conformance.skipped: required",
        "conformance.run_at: must be a date-time with a UTC offset",
    ]
    for fragment in expected:
        assert any(fragment in e for e in errors), f"{fragment!r} not in {errors}"


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("not [toml", "not valid TOML"),
        ("manifest_version = 1", "plugin: missing table"),
        (HEAD.replace('["hash", "versions"]', '["hash", "warp"]'), "unknown warp"),
        (HEAD + '[signature]\nmethod = "pgp"\n', "signature.method: must be one of"),
        (HEAD + f'[signature]\nmethod = "none"\nartifact = "{WHEEL}"\n', "go together"),
        (HEAD + '[signature]\nmethod = "none"\npublic_key = "k"\n', "not allowed for method none"),
    ],
)
def test_single_errors(text: str, fragment: str) -> None:
    assert any(fragment in e for e in errors_of(text))


def test_to_toml_round_trips() -> None:
    m = parse_manifest(HEAD + MINISIGN + CONFORMANCE)
    tricky = dataclasses.replace(
        m,
        description='Quotes " and \\ backslashes, ünïcode',
        homepage="https://example.com/plugin",
        operations=("authorize", "read"),
    )
    assert parse_manifest(tricky.to_toml()) == tricky
    assert parse_manifest(m.to_toml()) == m


def test_with_conformance_and_load_from_file(tmp_path: Path) -> None:
    base = parse_manifest(HEAD + MINISIGN)
    result = ConformanceResult("0.1.0", "1.1.0", 1, 1, 0, datetime(2025, 1, 1, tzinfo=UTC))
    path = tmp_path / MANIFEST_FILENAME
    path.write_text(base.with_conformance(result).to_toml(), encoding="utf-8")
    loaded = load_manifest(path)
    assert loaded.conformance == result and not result.ok
    assert loaded.with_conformance(result) == loaded


# ----- the JSON Schema matches the parser -----


def _schema_for(field_kind: str, schema: dict[str, Any]) -> None:
    types = {"str": "string", "int": "integer", "str_list": "array", "datetime": "string"}
    if "type" in schema:
        assert schema["type"] == types[field_kind]


def test_json_schema_ships_and_matches_the_parser() -> None:
    schema = json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["manifest_version", *REQUIRED_TABLES]
    assert set(schema["properties"]) == {"manifest_version", *FIELDS}
    for table, fields in FIELDS.items():
        node = schema["properties"][table]
        assert node["additionalProperties"] is False
        assert set(node["properties"]) == set(fields), table
        assert set(node["required"]) == {k for k, f in fields.items() if f.required}, table
        for key, spec in fields.items():
            prop = node["properties"][key]
            _schema_for(spec.kind, prop)
            assert prop.get("pattern") == (PATTERNS[spec.pattern] if spec.pattern else None)
            assert prop.get("maxLength") == spec.max_length, f"{table}.{key}"

    connector = schema["properties"]["connector"]["properties"]
    assert connector["kind"]["enum"] == list(CONNECTOR_KINDS)
    assert connector["capabilities"]["items"]["enum"] == [c.value for c in Capability]
    assert connector["operations"]["items"]["enum"] == list(OPERATIONS)

    signature = schema["properties"]["signature"]
    assert signature["properties"]["method"]["enum"] == list(SIGNATURE_METHODS)
    for rule in signature["allOf"]:
        method = rule["if"]["properties"]["method"]["const"]
        needed, forbidden = SIGNATURE_FIELDS[method]
        assert set(rule["then"].get("required", [])) == needed
        nots = rule["then"]["not"]
        listed = {k for r in nots.get("anyOf", [nots]) for k in r["required"]}
        assert listed == forbidden
