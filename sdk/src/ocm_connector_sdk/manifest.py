"""The ``ocm-plugin.toml`` manifest: the packaging format for Connector plugins (Req 4.1).

A plugin ships as a wheel plus this manifest. Layout::

    manifest_version = 1

    [plugin]
    name = "ocm-connector-example"
    version = "1.0.0"
    interface_version = "1.1.0"      # the Connector interface the plugin implements
    author = "Jane Doe <jane@example.com>"
    license = "Apache-2.0"
    platform_compat = ">=0.1,<1.0"   # Platform versions the plugin supports

    [connector]
    entry_point = "ocm_example.connector:ExampleConnector"
    kind = "storage"
    capabilities = ["hash", "timestamps"]
    operations = ["authorize", "refresh", "enumerate", "read", "write", "delete"]  # optional

    [signature]
    method = "minisign"              # "sigstore", "minisign" or "none"
    artifact = "ocm_connector_example-1.0.0-py3-none-any.whl"
    artifact_sha256 = "<64 hex>"
    signature_file = "ocm_connector_example-1.0.0-py3-none-any.whl.minisig"
    public_key = "RWQ..."

    [conformance]                    # written by `ocm-conformance --manifest`
    suite_version = "0.1.0"
    interface_version = "1.1.0"
    passed = 14
    failed = 0
    skipped = 1
    run_at = 2025-01-01T00:00:00+00:00
    report_sha256 = "<64 hex>"

:func:`parse_manifest` checks the whole document and raises :class:`ManifestError` with every
problem found. ``schemas/ocm-plugin.schema.json`` (see :func:`json_schema`) describes the same
format as JSON Schema for editors and other tooling; a test keeps the two in step. Verifying
the signature and the interface version against a Platform is the PluginInstaller's job.
"""

from __future__ import annotations

import dataclasses
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any, Final, Literal, cast, get_args

from .interface import Capability, ConnectorKind

__all__ = [
    "CORE_OPERATIONS",
    "MANIFEST_FILENAME",
    "MANIFEST_VERSION",
    "OPERATIONS",
    "ConformanceResult",
    "ManifestError",
    "PluginManifest",
    "Signature",
    "SignatureMethod",
    "json_schema",
    "load_manifest",
    "parse_manifest",
]

MANIFEST_FILENAME: Final = "ocm-plugin.toml"
MANIFEST_VERSION: Final = 1

SignatureMethod = Literal["sigstore", "minisign", "none"]
SIGNATURE_METHODS: Final[tuple[str, ...]] = get_args(SignatureMethod)
CONNECTOR_KINDS: Final[tuple[str, ...]] = get_args(ConnectorKind)

CORE_OPERATIONS: Final = ("authorize", "refresh", "enumerate", "read", "write", "delete")
# Operations that only work with a capability; listing one without it is an error.
_OPERATION_CAPABILITIES: Final[dict[str, frozenset[Capability]]] = {
    "read_permissions": frozenset({Capability.PERMISSIONS}),
    "write_permissions": frozenset({Capability.PERMISSIONS}),
    "restore_version": frozenset({Capability.VERSIONS}),
    "list_versions": frozenset({Capability.VERSIONS}),
    "read_version": frozenset({Capability.VERSIONS}),
    "export": frozenset({Capability.EXPORT}),
    "changes": frozenset({Capability.CHANGE_FEED, Capability.CDC}),
    "list_users": frozenset({Capability.DIRECTORY}),
    "list_groups": frozenset({Capability.DIRECTORY}),
}
OPERATIONS: Final = CORE_OPERATIONS + tuple(_OPERATION_CAPABILITIES)

# Patterns are shared with the JSON Schema, so they use syntax both Python and ECMA-262 read.
PATTERNS: Final[dict[str, str]] = {
    "name": r"^[a-z0-9]([a-z0-9._-]{0,98}[a-z0-9])?$",
    "version": r"^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$",
    "semver": r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
    "specifiers": (
        r"^ *(~=|==|!=|<=|>=|<|>) *[0-9]+(\.[0-9]+)*(\.\*)? *"
        r"(, *(~=|==|!=|<=|>=|<|>) *[0-9]+(\.[0-9]+)*(\.\*)? *)*$"
    ),
    "entry_point": (
        r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*"
        r":[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
    ),
    "sha256": r"^[0-9a-f]{64}$",
    "wheel": r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*\.whl$",
    "filename": r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$",
    "https_url": r"^https://[^ ]+$",
    "text": r"^[^\u0000-\u001f\u007f]+$",
}
_COMPILED: Final = {key: re.compile(p) for key, p in PATTERNS.items()}


@dataclass(frozen=True)
class _Field:
    kind: Literal["str", "int", "str_list", "datetime"]
    required: bool
    pattern: str | None = None
    max_length: int | None = None


_TEXT = _Field("str", True, "text", 200)
_OPTIONAL_TEXT = _Field("str", False, "text", 500)
_COUNT = _Field("int", True)

# The manifest format, table by table. The JSON Schema is checked against this in tests.
FIELDS: Final[dict[str, dict[str, _Field]]] = {
    "plugin": {
        "name": _Field("str", True, "name"),
        "version": _Field("str", True, "version", 64),
        "interface_version": _Field("str", True, "semver"),
        "author": _TEXT,
        "license": _TEXT,
        "platform_compat": _Field("str", True, "specifiers", 200),
        "description": _OPTIONAL_TEXT,
        "homepage": _Field("str", False, "https_url", 500),
    },
    "connector": {
        "entry_point": _Field("str", True, "entry_point", 200),
        "kind": _Field("str", True),
        "capabilities": _Field("str_list", True),
        "operations": _Field("str_list", False),
    },
    "signature": {
        "method": _Field("str", True),
        "artifact": _Field("str", False, "wheel", 255),
        "artifact_sha256": _Field("str", False, "sha256"),
        "signature_file": _Field("str", False, "filename", 255),
        "public_key": _Field("str", False, "text", 500),
        "identity": _Field("str", False, "text", 500),
        "issuer": _Field("str", False, "https_url", 500),
    },
    "conformance": {
        "suite_version": _Field("str", True, "version", 64),
        "interface_version": _Field("str", True, "semver"),
        "passed": _COUNT,
        "failed": _COUNT,
        "skipped": _COUNT,
        "run_at": _Field("datetime", True),
        "report_sha256": _Field("str", False, "sha256"),
    },
}
REQUIRED_TABLES: Final = ("plugin", "connector", "signature")
# Fields each signature method needs, and fields it must not have.
SIGNATURE_FIELDS: Final[dict[str, tuple[frozenset[str], frozenset[str]]]] = {
    "none": (frozenset(), frozenset({"signature_file", "public_key", "identity", "issuer"})),
    "minisign": (
        frozenset({"artifact", "artifact_sha256", "signature_file", "public_key"}),
        frozenset({"identity", "issuer"}),
    ),
    "sigstore": (
        frozenset({"artifact", "artifact_sha256", "signature_file", "identity", "issuer"}),
        frozenset({"public_key"}),
    ),
}


class ManifestError(ValueError):
    """The manifest is malformed; ``errors`` lists every problem as ``"table.key: reason"``."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("invalid ocm-plugin.toml: " + "; ".join(self.errors))


@dataclass(frozen=True)
class Signature:
    method: SignatureMethod
    artifact: str | None = None  # the signed wheel's file name
    artifact_sha256: str | None = None
    signature_file: str | None = None  # .minisig or Sigstore bundle, next to the manifest
    public_key: str | None = None  # minisign public key
    identity: str | None = None  # Sigstore certificate identity (email or URI)
    issuer: str | None = None  # Sigstore OIDC issuer URL

    @property
    def signed(self) -> bool:
        return self.method != "none"


@dataclass(frozen=True)
class ConformanceResult:
    """Outcome of an ``ocm-conformance`` run, recorded in the manifest.

    ``suite_version`` is the SDK version that ran the suite and ``interface_version`` the
    Connector interface version that suite checks; a plugin built for an older minor version
    of the interface can pass a newer suite.
    """

    suite_version: str
    interface_version: str
    passed: int
    failed: int
    skipped: int
    run_at: datetime
    report_sha256: str | None = None

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.passed > 0


@dataclass(frozen=True)
class PluginManifest:
    name: str
    version: str
    interface_version: str
    author: str
    license: str
    platform_compat: str
    entry_point: str
    kind: ConnectorKind
    capabilities: tuple[Capability, ...]
    operations: tuple[str, ...]
    signature: Signature
    conformance: ConformanceResult | None = None
    description: str | None = None
    homepage: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginManifest:
        return _Parser(data).parse()

    def with_conformance(self, result: ConformanceResult) -> PluginManifest:
        return dataclasses.replace(self, conformance=result)

    def to_toml(self) -> str:
        tables: dict[str, dict[str, object]] = {
            "plugin": {
                "name": self.name,
                "version": self.version,
                "interface_version": self.interface_version,
                "author": self.author,
                "license": self.license,
                "platform_compat": self.platform_compat,
                "description": self.description,
                "homepage": self.homepage,
            },
            "connector": {
                "entry_point": self.entry_point,
                "kind": self.kind,
                "capabilities": [c.value for c in self.capabilities],
                "operations": list(self.operations),
            },
            "signature": dataclasses.asdict(self.signature),
        }
        if self.conformance is not None:
            tables["conformance"] = dataclasses.asdict(self.conformance)
        lines = [f"manifest_version = {MANIFEST_VERSION}"]
        for table, values in tables.items():
            lines += ["", f"[{table}]"]
            lines += [f"{k} = {_toml_value(v)}" for k, v in values.items() if v is not None]
        return "\n".join(lines) + "\n"


def parse_manifest(text: str) -> PluginManifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError([f"not valid TOML: {exc}"]) from None
    return PluginManifest.from_dict(data)


def load_manifest(path: str | Path) -> PluginManifest:
    return parse_manifest(Path(path).read_text(encoding="utf-8"))


def json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of the manifest, as parsed from TOML."""
    source = resources.files("ocm_connector_sdk").joinpath("schemas/ocm-plugin.schema.json")
    return cast(dict[str, Any], json.loads(source.read_text(encoding="utf-8")))


class _Parser:
    def __init__(self, data: Mapping[str, Any]) -> None:
        self.data = data
        self.errors: list[str] = []

    def parse(self) -> PluginManifest:
        data = self.data
        version = data.get("manifest_version")
        if version != MANIFEST_VERSION or isinstance(version, bool):
            self.errors.append(f"manifest_version: must be {MANIFEST_VERSION}")
        for key in data:
            if key != "manifest_version" and key not in FIELDS:
                self.errors.append(f"{key}: unknown key")
        tables = {name: self._table(name) for name in FIELDS}
        plugin, connector = tables["plugin"], tables["connector"]
        signature, conformance = tables["signature"], tables["conformance"]

        kind = connector.get("kind")
        if "kind" in connector and kind not in CONNECTOR_KINDS:
            self.errors.append(f"connector.kind: must be one of {', '.join(CONNECTOR_KINDS)}")
        capabilities = self._capabilities(connector.get("capabilities", []))
        operations = self._operations(connector.get("operations"), capabilities)
        sig = self._signature(signature)
        result = None
        if data.get("conformance") is not None:
            result = self._conformance(conformance)
        if self.errors:
            raise ManifestError(self.errors)
        return PluginManifest(
            name=plugin["name"],
            version=plugin["version"],
            interface_version=plugin["interface_version"],
            author=plugin["author"],
            license=plugin["license"],
            platform_compat=plugin["platform_compat"],
            entry_point=connector["entry_point"],
            kind=cast(ConnectorKind, kind),
            capabilities=capabilities,
            operations=operations,
            signature=cast(Signature, sig),
            conformance=result,
            description=plugin.get("description"),
            homepage=plugin.get("homepage"),
        )

    def _table(self, name: str) -> dict[str, Any]:
        raw = self.data.get(name)
        if raw is None:
            if name in REQUIRED_TABLES:
                self.errors.append(f"{name}: missing table")
            return {}
        if not isinstance(raw, Mapping):
            self.errors.append(f"{name}: must be a table")
            return {}
        values: dict[str, Any] = {}
        fields = FIELDS[name]
        for key in raw:
            if key not in fields:
                self.errors.append(f"{name}.{key}: unknown key")
        for key, spec in fields.items():
            where = f"{name}.{key}"
            if key not in raw:
                if spec.required:
                    self.errors.append(f"{where}: required")
                continue
            if self._check(where, raw[key], spec):
                values[key] = raw[key]
        return values

    def _check(self, where: str, value: object, spec: _Field) -> bool:
        if spec.kind == "int":
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                self.errors.append(f"{where}: must be a non-negative integer")
                return False
            return True
        if spec.kind == "datetime":
            if not isinstance(value, datetime) or value.tzinfo is None:
                self.errors.append(f"{where}: must be a date-time with a UTC offset")
                return False
            return True
        if spec.kind == "str_list":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                self.errors.append(f"{where}: must be a list of strings")
                return False
            if len(set(value)) != len(value):
                self.errors.append(f"{where}: must not repeat entries")
                return False
            return True
        if not isinstance(value, str) or not value:
            self.errors.append(f"{where}: must be a non-empty string")
            return False
        if spec.max_length is not None and len(value) > spec.max_length:
            self.errors.append(f"{where}: longer than {spec.max_length} characters")
            return False
        if spec.pattern is not None and not _COMPILED[spec.pattern].fullmatch(value):
            self.errors.append(f"{where}: does not match the {spec.pattern} format")
            return False
        return True

    def _capabilities(self, values: list[str]) -> tuple[Capability, ...]:
        known = {c.value for c in Capability}
        unknown = [v for v in values if v not in known]
        if unknown:
            self.errors.append(f"connector.capabilities: unknown {', '.join(unknown)}")
        return tuple(Capability(v) for v in values if v in known)

    def _operations(
        self, values: list[str] | None, capabilities: tuple[Capability, ...]
    ) -> tuple[str, ...]:
        caps = set(capabilities)
        if values is None:
            return CORE_OPERATIONS + tuple(
                op for op, needs in _OPERATION_CAPABILITIES.items() if needs & caps
            )
        for op in values:
            if op not in OPERATIONS:
                self.errors.append(f"connector.operations: unknown operation {op}")
            elif op in _OPERATION_CAPABILITIES and not _OPERATION_CAPABILITIES[op] & caps:
                needs = " or ".join(sorted(c.value for c in _OPERATION_CAPABILITIES[op]))
                self.errors.append(f"connector.operations: {op} needs capability {needs}")
        return tuple(values)

    def _signature(self, values: dict[str, Any]) -> Signature | None:
        method = values.get("method")
        if method is None:
            return None
        if method not in SIGNATURE_METHODS:
            self.errors.append(f"signature.method: must be one of {', '.join(SIGNATURE_METHODS)}")
            return None
        needed, forbidden = SIGNATURE_FIELDS[method]
        for key in sorted(needed - values.keys()):
            self.errors.append(f"signature.{key}: required for method {method}")
        for key in sorted(forbidden & values.keys()):
            self.errors.append(f"signature.{key}: not allowed for method {method}")
        if ("artifact" in values) != ("artifact_sha256" in values):
            self.errors.append("signature: artifact and artifact_sha256 go together")
        return Signature(**values)

    def _conformance(self, values: dict[str, Any]) -> ConformanceResult | None:
        if any(spec.required and key not in values for key, spec in FIELDS["conformance"].items()):
            return None  # the field errors are already recorded
        return ConformanceResult(**values)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def _toml_string(value: str) -> str:
    out = ['"']
    for ch in value:
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)
