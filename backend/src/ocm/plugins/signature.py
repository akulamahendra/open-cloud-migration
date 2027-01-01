"""Package signature verification for Connector plugins (Req 4.4).

:func:`verify_signature` checks that the bundled package is the artifact the manifest names
(file name and SHA-256) and then hands the bytes to the :class:`Verifier` registered for the
manifest's ``[signature].method``:

- :class:`MinisignVerifier` verifies minisign Ed25519 signatures, both the legacy ``Ed``
  form (signature over the file) and the default prehashed ``ED`` form (signature over its
  BLAKE2b-512 digest), plus the global signature over the trusted comment;
- :class:`SigstoreVerifier` refuses every package unless a verification backend is
  configured, because Sigstore needs a trust root and transparency-log access.

:func:`minisign_keypair_lines` and :func:`minisign_sign` produce the same formats, for tests
and for tooling that signs plugins.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections.abc import Callable, Mapping
from typing import Final, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ocm.plugins.checks import CheckResult
from ocm_connector_sdk.manifest import Signature

__all__ = [
    "DEFAULT_VERIFIERS",
    "MinisignVerifier",
    "SignatureError",
    "SigstoreBackend",
    "SigstoreVerifier",
    "Verifier",
    "minisign_public_key",
    "minisign_sign",
    "verify_signature",
]

_LEGACY: Final = b"Ed"  # signature over the raw file
_PREHASHED: Final = b"ED"  # signature over BLAKE2b-512 of the file
_UNTRUSTED_PREFIX: Final = "untrusted comment:"
_TRUSTED_PREFIX: Final = "trusted comment: "
_MAX_SIGNATURE_BYTES: Final = 64 * 1024


class SignatureError(Exception):
    """The signature does not verify; the message says why."""


class Verifier(Protocol):
    """Verifies ``signature`` over ``artifact`` against the manifest's ``[signature]`` table.

    Raises :class:`SignatureError` when the signature does not verify.
    """

    def verify(self, artifact: bytes, signature: bytes, spec: Signature) -> None: ...


def _b64(value: str, what: str) -> bytes:
    try:
        return base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise SignatureError(f"{what} is not valid base64") from None


def _minisign_lines(text: str) -> list[str]:
    """Splits a ``.minisig`` into lines the way minisign does: on ``\\n``, with one optional
    trailing ``\\r`` per line. :meth:`str.splitlines` would also break on characters such as
    ``\\x85`` or ``\\u2028``, which are legal inside a trusted comment."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # the newline that ends the last line
    return [line[:-1] if line.endswith("\r") else line for line in lines]


class MinisignVerifier:
    """minisign (Ed25519) verification with the manifest's ``public_key``."""

    def verify(self, artifact: bytes, signature: bytes, spec: Signature) -> None:
        if spec.public_key is None:
            raise SignatureError("the manifest has no minisign public_key")
        key = _b64(spec.public_key, "the minisign public key")
        if len(key) != 42 or key[:2] != _LEGACY:
            raise SignatureError("the minisign public key is malformed")
        key_id, public_bytes = key[2:10], key[10:]

        try:
            text = signature.decode("utf-8")
        except UnicodeDecodeError:
            raise SignatureError("the minisign signature file is not UTF-8 text") from None
        lines = _minisign_lines(text)
        if (
            len(lines) < 4
            or not lines[0].startswith(_UNTRUSTED_PREFIX)
            or not lines[2].startswith(_TRUSTED_PREFIX)
        ):
            raise SignatureError("the minisign signature file is malformed")
        sig_blob = _b64(lines[1], "the minisign signature")
        global_sig = _b64(lines[3], "the minisign global signature")
        if len(sig_blob) != 74 or len(global_sig) != 64:
            raise SignatureError("the minisign signature file is malformed")
        algorithm, sig_key_id, sig = sig_blob[:2], sig_blob[2:10], sig_blob[10:]
        if not hmac.compare_digest(sig_key_id, key_id):
            raise SignatureError("the package was signed with a different minisign key")
        if algorithm == _PREHASHED:
            message = hashlib.blake2b(artifact, digest_size=64).digest()
        elif algorithm == _LEGACY:
            message = artifact
        else:
            raise SignatureError("unknown minisign signature algorithm")

        public_key = Ed25519PublicKey.from_public_bytes(public_bytes)
        trusted_comment = lines[2][len(_TRUSTED_PREFIX) :].encode("utf-8")
        try:
            public_key.verify(sig, message)
        except InvalidSignature:
            raise SignatureError("the minisign signature does not match the package") from None
        try:
            public_key.verify(global_sig, sig + trusted_comment)
        except InvalidSignature:
            raise SignatureError("the minisign trusted comment was altered") from None


SigstoreBackend = Callable[[bytes, bytes, Signature], None]
"""Verifies a Sigstore bundle (``signature``) for ``artifact`` with ``identity``/``issuer``."""


class SigstoreVerifier:
    """Sigstore verification through a configured backend; refuses everything without one."""

    def __init__(self, backend: SigstoreBackend | None = None) -> None:
        self._backend = backend

    def verify(self, artifact: bytes, signature: bytes, spec: Signature) -> None:
        if self._backend is None:
            raise SignatureError("Sigstore verification is not configured on this Platform")
        self._backend(artifact, signature, spec)


DEFAULT_VERIFIERS: Final[Mapping[str, Verifier]] = {
    "minisign": MinisignVerifier(),
    "sigstore": SigstoreVerifier(),
}


def verify_signature(
    spec: Signature,
    artifact_name: str,
    artifact: bytes,
    signature: bytes | None,
    verifiers: Mapping[str, Verifier] = DEFAULT_VERIFIERS,
) -> CheckResult:
    """Checks a signed package. An unsigned manifest (``method = "none"``) never passes."""
    if not spec.signed:
        return CheckResult(False, "the package is not signed")
    if spec.artifact is None or spec.artifact_sha256 is None:
        return CheckResult(False, "the manifest does not name the signed artifact")
    if artifact_name != spec.artifact:
        return CheckResult(
            False, f"the bundled package {artifact_name!r} is not the signed {spec.artifact!r}"
        )
    digest = hashlib.sha256(artifact).hexdigest()
    if not hmac.compare_digest(digest, spec.artifact_sha256):
        return CheckResult(False, "the package SHA-256 does not match the manifest")
    if signature is None:
        return CheckResult(False, f"the bundle has no signature file {spec.signature_file!r}")
    if len(signature) > _MAX_SIGNATURE_BYTES:
        return CheckResult(False, "the signature file is too large")
    verifier = verifiers.get(spec.method)
    if verifier is None:
        return CheckResult(False, f"no verifier for signature method {spec.method!r}")
    try:
        verifier.verify(artifact, signature, spec)
    except SignatureError as exc:
        return CheckResult(False, str(exc))
    return CheckResult(True)


# ----- signing (tests and tooling) ------------------------------------------------------


def minisign_public_key(private_key: Ed25519PrivateKey, key_id: bytes) -> str:
    """The base64 public-key line (``RWQ...``) for ``[signature].public_key``."""
    if len(key_id) != 8:
        raise ValueError("a minisign key id is 8 bytes")
    raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(_LEGACY + key_id + raw).decode("ascii")


def minisign_sign(
    private_key: Ed25519PrivateKey,
    key_id: bytes,
    data: bytes,
    *,
    prehashed: bool = True,
    trusted_comment: str = "signed by ocm",
) -> bytes:
    """A ``.minisig`` file for ``data``, in the format ``minisign -S`` writes."""
    if len(key_id) != 8:
        raise ValueError("a minisign key id is 8 bytes")
    if "\n" in trusted_comment or "\r" in trusted_comment:
        raise ValueError("the trusted comment must be one line")
    algorithm = _PREHASHED if prehashed else _LEGACY
    message = hashlib.blake2b(data, digest_size=64).digest() if prehashed else data
    sig = private_key.sign(message)
    global_sig = private_key.sign(sig + trusted_comment.encode("utf-8"))
    lines = [
        f"{_UNTRUSTED_PREFIX} signature from ocm",
        base64.b64encode(algorithm + key_id + sig).decode("ascii"),
        f"{_TRUSTED_PREFIX}{trusted_comment}",
        base64.b64encode(global_sig).decode("ascii"),
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")
