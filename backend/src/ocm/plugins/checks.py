"""Pure install checks for Connector plugins (Req 4.2; design Property 15).

Each check returns a :class:`CheckResult` and has no side effects, so property tests can
drive them directly:

- :func:`compatibility`: the plugin's ``interface_version`` against the Platform's
  (same major, plugin minor <= Platform minor; the patch level is ignored);
- :func:`platform_compatibility`: the manifest's ``platform_compat`` specifiers against the
  Platform version;
- :func:`check_conformance`: the ``[conformance]`` table against the bundled JSON report.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from ocm_connector_sdk.manifest import PluginManifest

__all__ = [
    "CheckResult",
    "check_conformance",
    "compatibility",
    "parse_semver",
    "platform_compatibility",
]

_SEMVER: Final = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of one check. ``reason`` explains a failure and is shown to the Administrator."""

    ok: bool
    reason: str | None = None

    def __bool__(self) -> bool:
        return self.ok


PASS: Final = CheckResult(True)


def _fail(reason: str) -> CheckResult:
    return CheckResult(False, reason)


def parse_semver(value: str) -> tuple[int, int, int] | None:
    """``(major, minor, patch)`` of a ``MAJOR.MINOR.PATCH`` string, or None if malformed."""
    match = _SEMVER.fullmatch(value)
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def compatibility(plugin_iv: str, platform_iv: str) -> CheckResult:
    """A plugin works on the Platform when the majors match and its minor is not newer."""
    plugin = parse_semver(plugin_iv)
    platform = parse_semver(platform_iv)
    if plugin is None:
        return _fail(f"plugin interface_version {plugin_iv!r} is not MAJOR.MINOR.PATCH")
    if platform is None:
        return _fail(f"Platform interface version {platform_iv!r} is not MAJOR.MINOR.PATCH")
    if plugin[0] != platform[0]:
        return _fail(
            f"plugin interface_version {plugin_iv} has major version {plugin[0]}; "
            f"the Platform implements {platform_iv} (major {platform[0]})"
        )
    if plugin[1] > platform[1]:
        return _fail(
            f"plugin interface_version {plugin_iv} is newer than the Platform's {platform_iv}"
        )
    return PASS


def platform_compatibility(platform_compat: str, platform_version: str) -> CheckResult:
    """The manifest's ``platform_compat`` specifiers (``>=0.1,<1.0``) admit this Platform."""
    try:
        specifiers = SpecifierSet(platform_compat)
        version = Version(platform_version)
    except (InvalidSpecifier, InvalidVersion) as exc:
        return _fail(f"cannot compare platform_compat {platform_compat!r}: {exc}")
    if not specifiers.contains(version, prereleases=True):
        return _fail(
            f"plugin supports Platform versions {platform_compat}; this Platform is "
            f"{platform_version}"
        )
    return PASS


def check_conformance(manifest: PluginManifest, report: bytes | None) -> CheckResult:
    """Checks the conformance metadata the SDK's ``ocm-conformance --manifest`` writes.

    The run must have passed (no failures, at least one pass), must have checked the plugin's
    interface (same major, suite minor >= plugin minor), and the bundled report must hash to
    ``report_sha256`` and carry the same counts, versions and time as the manifest.
    """
    result = manifest.conformance
    if result is None:
        return _fail("the manifest has no [conformance] result; run ocm-conformance --manifest")
    if result.failed > 0:
        return _fail(f"the conformance run had {result.failed} failing test(s)")
    if result.passed == 0:
        return _fail("the conformance run passed no tests")

    plugin = parse_semver(manifest.interface_version)
    suite = parse_semver(result.interface_version)
    if plugin is None or suite is None or suite[0] != plugin[0] or suite[1] < plugin[1]:
        return _fail(
            f"the conformance suite checked interface {result.interface_version}, which does "
            f"not cover the plugin's interface_version {manifest.interface_version}"
        )

    if result.report_sha256 is None:
        return _fail("the [conformance] table has no report_sha256")
    if report is None:
        return _fail("the bundle has no conformance report")
    digest = hashlib.sha256(report).hexdigest()
    if not hmac.compare_digest(digest, result.report_sha256):
        return _fail("the conformance report does not match report_sha256")
    return _report_matches(report, manifest)


def _report_matches(report: bytes, manifest: PluginManifest) -> CheckResult:
    result = manifest.conformance
    if result is None:  # checked by the caller
        return _fail("the manifest has no [conformance] result")
    try:
        data = json.loads(report)
        recorded = (
            str(data["suite_version"]),
            str(data["interface_version"]),
            int(data["passed"]),
            int(data["failed"]),
            int(data["skipped"]),
            datetime.fromisoformat(str(data["run_at"])),
        )
    except (ValueError, KeyError, TypeError):
        return _fail("the conformance report is not a valid ocm-conformance report")
    declared = (
        result.suite_version,
        result.interface_version,
        result.passed,
        result.failed,
        result.skipped,
        result.run_at,
    )
    if recorded != declared:
        return _fail("the [conformance] table does not match the bundled report")
    return PASS
