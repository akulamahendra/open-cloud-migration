"""The upload format of a Connector plugin: one zip archive with flat entries (Req 4.1).

    ocm-plugin.toml                        the manifest (required)
    <package>.whl | <package>.tar.gz       the package; for a signed plugin, [signature].artifact
    <signature file>                       [signature].signature_file (signed plugins)
    conformance-report.json                the report ocm-conformance wrote (required)

Nothing else is allowed, entries may not contain directories, and sizes are capped, so a
bundle cannot write outside the plugin directory or exhaust memory.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from ocm_connector_sdk.manifest import (
    MANIFEST_FILENAME,
    ManifestError,
    PluginManifest,
    parse_manifest,
)

__all__ = [
    "MAX_BUNDLE_BYTES",
    "REPORT_FILENAME",
    "BundleError",
    "PluginBundle",
    "build_bundle_zip",
]

REPORT_FILENAME: Final = "conformance-report.json"
MAX_BUNDLE_BYTES: Final = 64 * 1024 * 1024
_MAX_ENTRIES: Final = 8
_MAX_TOTAL_BYTES: Final = 128 * 1024 * 1024
_MAX_META_BYTES: Final = 1024 * 1024  # manifest, signature, report
_FLAT_NAME: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,254}")
_PACKAGE_SUFFIXES: Final = (".whl", ".tar.gz")


class BundleError(ValueError):
    """The upload is not a valid plugin bundle."""


@dataclass(frozen=True)
class PluginBundle:
    manifest_text: str
    manifest: PluginManifest
    package_name: str
    package: bytes
    signature: bytes | None
    report: bytes | None

    @property
    def is_wheel(self) -> bool:
        return self.package_name.endswith(".whl")

    @classmethod
    def from_files(cls, files: Mapping[str, bytes]) -> PluginBundle:
        """Builds a bundle from ``{entry name: content}`` and checks its layout."""
        for name in files:
            if not _FLAT_NAME.fullmatch(name):
                raise BundleError(f"bundle entry {name!r} is not a plain file name")
        raw_manifest = files.get(MANIFEST_FILENAME)
        if raw_manifest is None:
            raise BundleError(f"the bundle has no {MANIFEST_FILENAME}")
        if len(raw_manifest) > _MAX_META_BYTES:
            raise BundleError(f"{MANIFEST_FILENAME} is too large")
        try:
            manifest_text = raw_manifest.decode("utf-8")
            manifest = parse_manifest(manifest_text)
        except UnicodeDecodeError:
            raise BundleError(f"{MANIFEST_FILENAME} is not UTF-8 text") from None
        except ManifestError as exc:
            raise BundleError(str(exc)) from None

        sig = manifest.signature
        packages = sorted(n for n in files if n.endswith(_PACKAGE_SUFFIXES))
        if len(packages) != 1:
            raise BundleError("the bundle must contain exactly one .whl or .tar.gz package")
        package_name = packages[0]
        if sig.signed and package_name != sig.artifact:
            raise BundleError(f"the bundle has no signed package {sig.artifact!r}")

        signature_name = sig.signature_file if sig.signed else None
        allowed = {MANIFEST_FILENAME, REPORT_FILENAME, package_name}
        if signature_name is not None:
            allowed.add(signature_name)
        unknown = sorted(set(files) - allowed)
        if unknown:
            raise BundleError(f"unexpected bundle entries: {', '.join(unknown)}")
        signature = files.get(signature_name) if signature_name is not None else None
        report = files.get(REPORT_FILENAME)
        for content in (signature, report):
            if content is not None and len(content) > _MAX_META_BYTES:
                raise BundleError("the signature file or conformance report is too large")
        return cls(manifest_text, manifest, package_name, files[package_name], signature, report)

    @classmethod
    def from_zip(cls, data: bytes) -> PluginBundle:
        if len(data) > MAX_BUNDLE_BYTES:
            raise BundleError("the bundle is too large")
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise BundleError("the bundle is not a zip archive") from None
        with archive:
            infos = archive.infolist()
            if len(infos) > _MAX_ENTRIES:
                raise BundleError("the bundle has too many entries")
            if sum(info.file_size for info in infos) > _MAX_TOTAL_BYTES:
                raise BundleError("the bundle is too large when unpacked")
            files: dict[str, bytes] = {}
            for info in infos:
                if info.is_dir() or info.filename in files:
                    raise BundleError(f"bundle entry {info.filename!r} is not a plain file")
                if not _FLAT_NAME.fullmatch(info.filename):
                    raise BundleError(f"bundle entry {info.filename!r} is not a plain file name")
                try:
                    with archive.open(info) as handle:
                        content = handle.read(info.file_size + 1)
                except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError):
                    raise BundleError(f"cannot read bundle entry {info.filename!r}") from None
                if len(content) != info.file_size:
                    raise BundleError(f"bundle entry {info.filename!r} has a wrong size")
                files[info.filename] = content
        return cls.from_files(files)

    def files(self) -> dict[str, bytes]:
        """The bundle's entries, as stored next to an installed plugin."""
        out = {
            MANIFEST_FILENAME: self.manifest_text.encode("utf-8"),
            self.package_name: self.package,
        }
        if self.signature is not None and self.manifest.signature.signature_file is not None:
            out[self.manifest.signature.signature_file] = self.signature
        if self.report is not None:
            out[REPORT_FILENAME] = self.report
        return out


def build_bundle_zip(files: Mapping[str, bytes]) -> bytes:
    """Writes ``{entry name: content}`` as a bundle zip (no layout checks)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()
