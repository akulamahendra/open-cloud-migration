"""Credential_Store: AES-256-GCM envelope encryption for Connector tokens and secrets.

Key hierarchy (Req 1.3, 30.2):

* The key-encryption key (KEK) is 32 bytes supplied, in order of precedence, by the
  ``OCM_CREDENTIAL_KEK`` environment variable, a file named by
  ``OCM_CREDENTIAL_KEK_FILE`` (Docker/Kubernetes secret mount), a pluggable
  secrets manager, or the bootstrap key file ``<OCM_SECRETS_DIR>/credential_kek``
  generated on first start (Req 27.4).
* Each Tenant has its own data-encryption key (DEK), stored in ``Tenant.dek_wrapped``
  encrypted under the KEK. The wrap AAD binds the DEK to its ``tenant_id``.
* Secrets are encrypted under the Tenant DEK. The AAD binds the ciphertext to
  ``tenant_id`` and ``connector_id``, so it decrypts only for its own Tenant and
  Connector.

Error messages never contain key material or plaintext.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ocm.db.models import Credential, Tenant

KEY_SIZE: Final = 32  # AES-256
NONCE_SIZE: Final = 12  # 96-bit GCM nonce
TAG_SIZE: Final = 16

KEK_ENV: Final = "OCM_CREDENTIAL_KEK"
KEK_FILE_ENV: Final = "OCM_CREDENTIAL_KEK_FILE"
SECRETS_DIR_ENV: Final = "OCM_SECRETS_DIR"
DEFAULT_SECRETS_DIR: Final = "/var/lib/ocm/secrets"
BOOTSTRAP_KEK_FILENAME: Final = "credential_kek"
SECRETS_MANAGER_KEK_NAME: Final = "ocm/credential-kek"

_WRAP_VERSION: Final = b"\x01"
_WRAP_AAD_PREFIX: Final = b"ocm/dek/v1\x00"
_CRED_AAD_PREFIX: Final = b"ocm/cred/v1\x00"
_WRAPPED_DEK_SIZE: Final = len(_WRAP_VERSION) + NONCE_SIZE + KEY_SIZE + TAG_SIZE


class CredentialStoreError(Exception):
    """Base error for Credential_Store failures."""


class KekNotConfiguredError(CredentialStoreError):
    """No KEK source supplied a key."""


class InvalidKeyError(CredentialStoreError):
    """A key is malformed (wrong encoding or length)."""


class DecryptionError(CredentialStoreError):
    """Ciphertext failed authentication: wrong key, wrong Tenant/Connector, or tampering."""


class SecretsManager(Protocol):
    """Minimal interface for an external secrets manager (Vault, AWS/GCP/Azure, ...)."""

    def get_secret(self, name: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class EncryptedSecret:
    ciphertext: bytes
    nonce: bytes
    aad: bytes


def generate_key() -> bytes:
    """Return a new random 256-bit key."""
    return AESGCM.generate_key(bit_length=KEY_SIZE * 8)


def encode_key(key: bytes) -> str:
    """Encode a key as URL-safe base64 for env vars and secret files."""
    _check_key(key, "key")
    return base64.urlsafe_b64encode(key).decode("ascii")


def decode_key(value: str, source: str) -> bytes:
    """Decode a base64 (standard or URL-safe) 32-byte key; ``source`` names it in errors."""
    text = value.strip()
    try:
        key = base64.b64decode(text.replace("-", "+").replace("_", "/"), validate=True)
    except (binascii.Error, ValueError):
        raise InvalidKeyError(f"KEK from {source} is not valid base64") from None
    _check_key(key, f"KEK from {source}")
    return key


def load_kek(
    environ: Mapping[str, str] | None = None,
    secrets_manager: SecretsManager | None = None,
) -> bytes:
    """Resolve the KEK from env, KEK file, secrets manager, then the bootstrap key file."""
    env = os.environ if environ is None else environ

    value = env.get(KEK_ENV)
    if value:
        return decode_key(value, KEK_ENV)

    kek_file = env.get(KEK_FILE_ENV)
    if kek_file:
        return decode_key(_read_key_file(Path(kek_file), KEK_FILE_ENV), KEK_FILE_ENV)

    if secrets_manager is not None:
        secret = secrets_manager.get_secret(SECRETS_MANAGER_KEK_NAME)
        if secret:
            return decode_key(secret, "secrets manager")

    bootstrap = Path(env.get(SECRETS_DIR_ENV) or DEFAULT_SECRETS_DIR) / BOOTSTRAP_KEK_FILENAME
    if bootstrap.is_file():
        return decode_key(_read_key_file(bootstrap, "bootstrap key file"), "bootstrap key file")

    raise KekNotConfiguredError(
        f"No Credential_Store KEK: set {KEK_ENV}, {KEK_FILE_ENV}, configure a secrets "
        f"manager, or run bootstrap to create {bootstrap}"
    )


def credential_aad(tenant_id: uuid.UUID, connector_id: uuid.UUID) -> bytes:
    """AAD binding a ciphertext to its Tenant and Connector (fixed-width, unambiguous)."""
    return _CRED_AAD_PREFIX + tenant_id.bytes + connector_id.bytes


class CredentialStore:
    """Envelope encryption of Connector secrets under per-Tenant DEKs wrapped by the KEK."""

    def __init__(self, kek: bytes) -> None:
        _check_key(kek, "KEK")
        self._kek = AESGCM(kek)

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        secrets_manager: SecretsManager | None = None,
    ) -> CredentialStore:
        return cls(load_kek(environ, secrets_manager))

    # -- DEK management -------------------------------------------------------

    def new_wrapped_dek(self, tenant_id: uuid.UUID) -> bytes:
        """Generate a DEK for ``tenant_id`` and return it wrapped by the KEK."""
        nonce = os.urandom(NONCE_SIZE)
        wrapped = self._kek.encrypt(nonce, generate_key(), _wrap_aad(tenant_id))
        return _WRAP_VERSION + nonce + wrapped

    def _unwrap_dek(self, tenant_id: uuid.UUID, dek_wrapped: bytes) -> AESGCM:
        if len(dek_wrapped) != _WRAPPED_DEK_SIZE or dek_wrapped[:1] != _WRAP_VERSION:
            raise DecryptionError("Tenant DEK has an unsupported format")
        nonce = dek_wrapped[1 : 1 + NONCE_SIZE]
        try:
            dek = self._kek.decrypt(nonce, dek_wrapped[1 + NONCE_SIZE :], _wrap_aad(tenant_id))
        except InvalidTag:
            raise DecryptionError("Tenant DEK could not be unwrapped") from None
        return AESGCM(dek)

    # -- Secret encryption ----------------------------------------------------

    def encrypt(
        self,
        tenant_id: uuid.UUID,
        dek_wrapped: bytes,
        connector_id: uuid.UUID,
        plaintext: bytes,
    ) -> EncryptedSecret:
        dek = self._unwrap_dek(tenant_id, dek_wrapped)
        nonce = os.urandom(NONCE_SIZE)
        aad = credential_aad(tenant_id, connector_id)
        return EncryptedSecret(ciphertext=dek.encrypt(nonce, plaintext, aad), nonce=nonce, aad=aad)

    def decrypt(
        self,
        tenant_id: uuid.UUID,
        dek_wrapped: bytes,
        connector_id: uuid.UUID,
        secret: EncryptedSecret,
    ) -> bytes:
        # The stored AAD is informational; authentication uses the AAD recomputed from the
        # caller's tenant_id/connector_id, so a row moved to another Tenant fails.
        expected_aad = credential_aad(tenant_id, connector_id)
        if not hmac.compare_digest(secret.aad, expected_aad):
            raise DecryptionError("Credential does not belong to this Tenant and Connector")
        if len(secret.nonce) != NONCE_SIZE:
            raise DecryptionError("Credential nonce has an invalid length")
        dek = self._unwrap_dek(tenant_id, dek_wrapped)
        try:
            return dek.decrypt(secret.nonce, secret.ciphertext, expected_aad)
        except InvalidTag:
            raise DecryptionError("Credential failed authentication") from None

    # -- ORM helpers ----------------------------------------------------------

    def ensure_tenant_dek(self, tenant: Tenant) -> bytes:
        """Create and store the Tenant's wrapped DEK if it has none; return it."""
        if tenant.id is None:
            tenant.id = uuid.uuid4()
        if tenant.dek_wrapped is None:
            tenant.dek_wrapped = self.new_wrapped_dek(tenant.id)
        return tenant.dek_wrapped

    def seal(self, tenant: Tenant, connector_id: uuid.UUID, plaintext: bytes) -> Credential:
        """Encrypt ``plaintext`` into a new, unsaved Credential row for ``tenant``."""
        dek_wrapped = self.ensure_tenant_dek(tenant)
        enc = self.encrypt(tenant.id, dek_wrapped, connector_id, plaintext)
        return Credential(
            tenant_id=tenant.id, ciphertext=enc.ciphertext, nonce=enc.nonce, aad=enc.aad
        )

    def open(self, tenant: Tenant, connector_id: uuid.UUID, credential: Credential) -> bytes:
        """Decrypt a Credential row; fails unless it belongs to ``tenant`` and ``connector_id``."""
        if credential.tenant_id != tenant.id:
            raise DecryptionError("Credential does not belong to this Tenant")
        if tenant.dek_wrapped is None:
            raise DecryptionError("Tenant has no DEK")
        secret = EncryptedSecret(
            ciphertext=credential.ciphertext, nonce=credential.nonce, aad=credential.aad
        )
        return self.decrypt(tenant.id, tenant.dek_wrapped, connector_id, secret)


def _wrap_aad(tenant_id: uuid.UUID) -> bytes:
    return _WRAP_AAD_PREFIX + tenant_id.bytes


def _check_key(key: bytes, label: str) -> None:
    if len(key) != KEY_SIZE:
        raise InvalidKeyError(f"{label} must be {KEY_SIZE} bytes, got {len(key)}")


def _read_key_file(path: Path, source: str) -> str:
    try:
        return path.read_text(encoding="ascii")
    except UnicodeDecodeError:
        raise InvalidKeyError(f"KEK from {source} is not valid base64") from None
    except OSError as exc:
        raise KekNotConfiguredError(
            f"Cannot read KEK from {source} ({path}): {exc.strerror}"
        ) from None
