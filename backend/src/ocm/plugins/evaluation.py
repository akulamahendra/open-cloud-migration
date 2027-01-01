"""The install decision for a plugin bundle, as one pure function (Req 4.2, 4.4, 4.5).

:func:`evaluate_bundle` runs every check in a fixed order and returns the first failure:

1. ``platform_compat`` admits the Platform version;
2. ``interface_version`` is compatible with the Platform's
   (:func:`~ocm.plugins.checks.compatibility`);
3. a signed package verifies (:func:`~ocm.plugins.signature.verify_signature`); an unsigned
   one needs ``allow_unsigned`` and the exact confirmation phrase. A signed package that
   fails verification is refused even with ``allow_unsigned``;
4. the conformance metadata matches the bundled report.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from ocm.plugins.bundle import PluginBundle
from ocm.plugins.checks import check_conformance, compatibility, platform_compatibility
from ocm.plugins.signature import DEFAULT_VERIFIERS, Verifier, verify_signature

__all__ = [
    "SignatureStatus",
    "Verdict",
    "evaluate_bundle",
    "unsigned_confirmation_phrase",
]

SignatureStatus = Literal["verified", "unsigned"]

INCOMPATIBLE: Final = "PLUGIN_INCOMPATIBLE"
SIGNATURE_INVALID: Final = "PLUGIN_SIGNATURE_INVALID"
UNSIGNED_NOT_CONFIRMED: Final = "PLUGIN_UNSIGNED_NOT_CONFIRMED"
CONFORMANCE_FAILED: Final = "PLUGIN_CONFORMANCE_FAILED"


@dataclass(frozen=True, slots=True)
class Verdict:
    """``ok`` with the signature status, or the error ``code`` and ``reason`` of the refusal."""

    ok: bool
    signature_status: SignatureStatus | None = None
    code: str | None = None
    reason: str | None = None


def unsigned_confirmation_phrase(plugin_name: str) -> str:
    """The text an Administrator types to install the unsigned plugin ``plugin_name``."""
    return f"install unsigned plugin {plugin_name}"


def _refuse(code: str, reason: str | None) -> Verdict:
    return Verdict(False, code=code, reason=reason)


def evaluate_bundle(
    bundle: PluginBundle,
    *,
    platform_interface_version: str,
    platform_version: str,
    allow_unsigned: bool = False,
    confirmation: str | None = None,
    verifiers: Mapping[str, Verifier] = DEFAULT_VERIFIERS,
) -> Verdict:
    manifest = bundle.manifest
    check = platform_compatibility(manifest.platform_compat, platform_version)
    if not check:
        return _refuse(INCOMPATIBLE, check.reason)
    check = compatibility(manifest.interface_version, platform_interface_version)
    if not check:
        return _refuse(INCOMPATIBLE, check.reason)

    status: SignatureStatus
    if manifest.signature.signed:
        check = verify_signature(
            manifest.signature, bundle.package_name, bundle.package, bundle.signature, verifiers
        )
        if not check:
            return _refuse(SIGNATURE_INVALID, check.reason)
        status = "verified"
    else:
        phrase = unsigned_confirmation_phrase(manifest.name)
        confirmed = confirmation is not None and hmac.compare_digest(
            confirmation.encode("utf-8"), phrase.encode("utf-8")
        )
        if not (allow_unsigned and confirmed):
            return _refuse(
                UNSIGNED_NOT_CONFIRMED,
                f"the package is unsigned; to install it anyway set allow_unsigned and "
                f"confirm with {phrase!r}",
            )
        status = "unsigned"

    check = check_conformance(manifest, bundle.report)
    if not check:
        return _refuse(CONFORMANCE_FAILED, check.reason)
    return Verdict(True, signature_status=status)
