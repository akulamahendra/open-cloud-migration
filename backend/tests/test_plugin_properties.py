"""Property test for the plugin install checks (task 11.3).

Feature: open-cloud-migration, Property 15: Plugin compatibility and signature checks.

For any plugin manifest and Platform version, installation succeeds only if the interface
version is compatible and the signature verifies (or unsigned install is enabled and
confirmed); any tampered package is rejected.

**Validates: Requirements 4.2, 4.4**
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
from typing import Final, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given
from hypothesis import strategies as st

from ocm.plugins.bundle import PluginBundle
from ocm.plugins.checks import compatibility
from ocm.plugins.evaluation import (
    CONFORMANCE_FAILED,
    INCOMPATIBLE,
    SIGNATURE_INVALID,
    UNSIGNED_NOT_CONFIRMED,
    evaluate_bundle,
    unsigned_confirmation_phrase,
)
from ocm.plugins.signature import minisign_public_key, minisign_sign, verify_signature
from ocm_connector_sdk.manifest import Signature
from tests.plugin_fixtures import make_plugin, make_report

# Ed25519 key generation is cheap but not free; three keys per module are enough to pick a
# signer and a different "wrong" key.
KEYS: Final = tuple(Ed25519PrivateKey.generate() for _ in range(3))
ARTIFACT: Final = "ocm_prop15-1.0.0-py3-none-any.whl"

Tamper = Literal[
    "none",
    "payload",  # one bit of the package flipped; the manifest keeps the old SHA-256
    "payload_and_hash",  # one bit flipped and the manifest SHA-256 updated to match
    "sig_blob",  # one bit of the signature line (algorithm, key id or signature) flipped
    "global_sig",  # one bit of the global signature flipped
    "wrong_key",  # the manifest names another key with the same key id
    "wrong_key_id",  # the manifest names the signing key under another key id
    "trusted_comment",  # the trusted comment replaced after signing
]
TAMPERS: Final[tuple[Tamper, ...]] = (
    "none",
    "payload",
    "payload_and_hash",
    "sig_blob",
    "global_sig",
    "wrong_key",
    "wrong_key_id",
    "trusted_comment",
)

triples = st.tuples(
    st.integers(min_value=0, max_value=3),
    st.integers(min_value=0, max_value=4),
    st.integers(min_value=0, max_value=4),
)
key_ids = st.binary(min_size=8, max_size=8)
# A trusted comment is one line of text; minisign_sign refuses only CR and LF, so other
# characters that str.splitlines() treats as line breaks are drawn on purpose.
_OTHER_BREAKS: Final = "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
# Lone surrogates cannot be UTF-8 encoded, so they are not valid comment text.
_SURROGATES: Final[tuple[Literal["Cs"]]] = ("Cs",)
comments = st.text(
    st.characters(blacklist_characters="\r\n", blacklist_categories=_SURROGATES)
    | st.sampled_from(_OTHER_BREAKS),
    max_size=40,
)


def _semver(triple: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in triple)


def _flip(data: bytes, index: int, bit: int) -> bytes:
    out = bytearray(data)
    out[index % len(out)] ^= 1 << bit
    return bytes(out)


def _flip_line(signature: bytes, line: int, index: int, bit: int) -> bytes:
    """Flips one bit inside the base64-decoded content of ``line`` of a .minisig file."""
    lines = signature.decode("utf-8").split("\n")
    raw = base64.b64decode(lines[line])
    lines[line] = base64.b64encode(_flip(raw, index, bit)).decode("ascii")
    return "\n".join(lines).encode("utf-8")


def _replace_comment(signature: bytes, comment: str) -> bytes:
    lines = signature.decode("utf-8").split("\n")
    lines[2] = f"trusted comment: {comment}"
    return "\n".join(lines).encode("utf-8")


def _signed_case(
    payload: bytes,
    *,
    key_index: int,
    key_id: bytes,
    prehashed: bool,
    comment: str,
    tamper: Tamper,
    other_comment: str,
    index: int,
    bit: int,
) -> tuple[Signature, bytes, bytes]:
    """Signs ``payload`` and applies ``tamper``: returns (manifest table, package, signature)."""
    key = KEYS[key_index]
    signature = minisign_sign(key, key_id, payload, prehashed=prehashed, trusted_comment=comment)
    package = payload
    public_key = minisign_public_key(key, key_id)
    sha = hashlib.sha256(payload).hexdigest()
    if tamper == "payload":
        package = _flip(payload, index, bit)
    elif tamper == "payload_and_hash":
        package = _flip(payload, index, bit)
        sha = hashlib.sha256(package).hexdigest()
    elif tamper == "sig_blob":
        signature = _flip_line(signature, 1, index, bit)
    elif tamper == "global_sig":
        signature = _flip_line(signature, 3, index, bit)
    elif tamper == "wrong_key":
        public_key = minisign_public_key(KEYS[(key_index + 1) % len(KEYS)], key_id)
    elif tamper == "wrong_key_id":
        public_key = minisign_public_key(key, _flip(key_id, index, bit))
    elif tamper == "trusted_comment":
        if other_comment == comment:
            other_comment = comment + "x"
        signature = _replace_comment(signature, other_comment)
    spec = Signature(
        method="minisign",
        artifact=ARTIFACT,
        artifact_sha256=sha,
        signature_file=f"{ARTIFACT}.minisig",
        public_key=public_key,
    )
    return spec, package, signature


@given(plugin=triples, platform=triples)
def test_compatibility_matches_oracle(
    plugin: tuple[int, int, int], platform: tuple[int, int, int]
) -> None:
    """Feature: open-cloud-migration, Property 15: Plugin compatibility and signature checks.

    Same major and plugin minor <= Platform minor; the patch level never matters.

    **Validates: Requirements 4.2**
    """
    expected = plugin[0] == platform[0] and plugin[1] <= platform[1]
    result = compatibility(_semver(plugin), _semver(platform))
    assert result.ok is expected
    assert (result.reason is None) is expected


@given(
    payload=st.binary(min_size=1, max_size=256),
    key_index=st.integers(min_value=0, max_value=len(KEYS) - 1),
    key_id=key_ids,
    prehashed=st.booleans(),
    comment=comments,
    tamper=st.sampled_from(TAMPERS),
    other_comment=comments,
    index=st.integers(min_value=0, max_value=1024),
    bit=st.integers(min_value=0, max_value=7),
)
def test_signature_accepts_exactly_untampered_packages(
    payload: bytes,
    key_index: int,
    key_id: bytes,
    prehashed: bool,
    comment: str,
    tamper: Tamper,
    other_comment: str,
    index: int,
    bit: int,
) -> None:
    """Feature: open-cloud-migration, Property 15: Plugin compatibility and signature checks.

    A minisign signature (Ed or ED form) verifies exactly when nothing was tampered with.

    **Validates: Requirements 4.4**
    """
    spec, package, signature = _signed_case(
        payload,
        key_index=key_index,
        key_id=key_id,
        prehashed=prehashed,
        comment=comment,
        tamper=tamper,
        other_comment=other_comment,
        index=index,
        bit=bit,
    )
    result = verify_signature(spec, ARTIFACT, package, signature)
    assert result.ok is (tamper == "none"), result.reason


# One real plugin (wheel and report) per module; each example re-signs or strips it.
_BASE: Final = make_plugin(signed=False, suffix="prop15")

Confirmation = Literal["none", "correct", "empty", "upper", "trailing_space", "other_name"]
CONFIRMATIONS: Final[tuple[Confirmation, ...]] = (
    "none",
    "correct",
    "empty",
    "upper",
    "trailing_space",
    "other_name",
)


def _confirmation(kind: Confirmation, name: str) -> str | None:
    phrase = unsigned_confirmation_phrase(name)
    return {
        "none": None,
        "correct": phrase,
        "empty": "",
        "upper": phrase.upper(),
        "trailing_space": phrase + " ",
        "other_name": unsigned_confirmation_phrase(name + "-other"),
    }[kind]


@given(
    plugin_iv=triples,
    platform_iv=triples,
    platform_version=triples,
    signed=st.booleans(),
    tamper=st.sampled_from(TAMPERS),
    key_id=key_ids,
    prehashed=st.booleans(),
    index=st.integers(min_value=0, max_value=4096),
    bit=st.integers(min_value=0, max_value=7),
    allow_unsigned=st.booleans(),
    confirmation=st.sampled_from(CONFIRMATIONS),
    report_tampered=st.booleans(),
)
def test_evaluate_bundle_refuses_every_failing_check(
    plugin_iv: tuple[int, int, int],
    platform_iv: tuple[int, int, int],
    platform_version: tuple[int, int, int],
    signed: bool,
    tamper: Tamper,
    key_id: bytes,
    prehashed: bool,
    index: int,
    bit: int,
    allow_unsigned: bool,
    confirmation: Confirmation,
    report_tampered: bool,
) -> None:
    """Feature: open-cloud-migration, Property 15: Plugin compatibility and signature checks.

    The install decision passes exactly when every check passes, an unsigned package is
    accepted only with ``allow_unsigned`` and the exact phrase, and a signed package that
    fails verification is refused whatever ``allow_unsigned`` and the confirmation say.

    **Validates: Requirements 4.2, 4.4**
    """
    report, conformance = make_report(interface_version=_semver(plugin_iv))
    if report_tampered:
        report = report.replace(b'"passed": 14', b'"passed": 15')
    manifest = dataclasses.replace(
        _BASE.manifest, interface_version=_semver(plugin_iv), conformance=conformance
    )
    package = _BASE.wheel
    signature_file: bytes | None = None
    if signed:
        spec, package, signature_file = _signed_case(
            _BASE.wheel,
            key_index=0,
            key_id=key_id,
            prehashed=prehashed,
            comment="signed by ocm",
            tamper=tamper,
            other_comment="signed by someone else",
            index=index,
            bit=bit,
        )
        manifest = dataclasses.replace(manifest, signature=spec)
    bundle = PluginBundle(
        manifest_text=manifest.to_toml(),
        manifest=manifest,
        package_name=ARTIFACT if signed else _BASE.wheel_name,
        package=package,
        signature=signature_file,
        report=report,
    )

    verdict = evaluate_bundle(
        bundle,
        platform_interface_version=_semver(platform_iv),
        platform_version=_semver(platform_version),
        allow_unsigned=allow_unsigned,
        confirmation=_confirmation(confirmation, manifest.name),
    )

    # Oracle, in the documented check order. platform_compat is ">=0.1,<1.0".
    platform_ok = (0, 1, 0) <= platform_version < (1, 0, 0)
    interface_ok = plugin_iv[0] == platform_iv[0] and plugin_iv[1] <= platform_iv[1]
    expected: str | None
    if not (platform_ok and interface_ok):
        expected = INCOMPATIBLE
    elif signed and tamper != "none":
        expected = SIGNATURE_INVALID
    elif not signed and not (allow_unsigned and confirmation == "correct"):
        expected = UNSIGNED_NOT_CONFIRMED
    elif report_tampered:
        expected = CONFORMANCE_FAILED
    else:
        expected = None

    assert verdict.code == expected, verdict.reason
    assert verdict.ok is (expected is None)
    if verdict.ok:
        assert verdict.signature_status == ("verified" if signed else "unsigned")
    if signed and tamper != "none":
        assert not verdict.ok
