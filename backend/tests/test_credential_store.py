"""Unit tests for the Credential_Store (Req 1.2, 1.3, 30.2)."""

from __future__ import annotations

import base64
import dataclasses
import uuid
from pathlib import Path

import pytest

from ocm.credential_store import (
    BOOTSTRAP_KEK_FILENAME,
    KEK_ENV,
    KEK_FILE_ENV,
    SECRETS_DIR_ENV,
    SECRETS_MANAGER_KEK_NAME,
    CredentialStore,
    DecryptionError,
    InvalidKeyError,
    KekNotConfiguredError,
    credential_aad,
    encode_key,
    generate_key,
    load_kek,
)
from ocm.db.models import Tenant

SECRET = b'{"access_token":"ya29.super-secret","refresh_token":"1//refresh"}'


class FakeSecretsManager:
    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets

    def get_secret(self, name: str) -> str | None:
        return self.secrets.get(name)


@pytest.fixture
def store() -> CredentialStore:
    return CredentialStore(generate_key())


def _tenant() -> Tenant:
    return Tenant(id=uuid.uuid4(), name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")


# -- KEK sources --------------------------------------------------------------


def test_kek_from_env_var(tmp_path: Path) -> None:
    kek = generate_key()
    env = {KEK_ENV: encode_key(kek), SECRETS_DIR_ENV: str(tmp_path)}
    assert load_kek(env) == kek


def test_kek_env_accepts_standard_base64(tmp_path: Path) -> None:
    kek = generate_key()
    env = {KEK_ENV: base64.b64encode(kek).decode(), SECRETS_DIR_ENV: str(tmp_path)}
    assert load_kek(env) == kek


def test_kek_from_file_env(tmp_path: Path) -> None:
    kek = generate_key()
    path = tmp_path / "kek"
    path.write_text(encode_key(kek) + "\n", encoding="ascii")
    assert load_kek({KEK_FILE_ENV: str(path), SECRETS_DIR_ENV: str(tmp_path)}) == kek


def test_kek_from_secrets_manager(tmp_path: Path) -> None:
    kek = generate_key()
    manager = FakeSecretsManager({SECRETS_MANAGER_KEK_NAME: encode_key(kek)})
    assert load_kek({SECRETS_DIR_ENV: str(tmp_path)}, manager) == kek


def test_kek_from_bootstrap_file(tmp_path: Path) -> None:
    kek = generate_key()
    (tmp_path / BOOTSTRAP_KEK_FILENAME).write_text(encode_key(kek), encoding="ascii")
    assert load_kek({SECRETS_DIR_ENV: str(tmp_path)}) == kek


def test_env_var_takes_precedence(tmp_path: Path) -> None:
    env_kek, boot_kek = generate_key(), generate_key()
    (tmp_path / BOOTSTRAP_KEK_FILENAME).write_text(encode_key(boot_kek), encoding="ascii")
    manager = FakeSecretsManager({SECRETS_MANAGER_KEK_NAME: encode_key(generate_key())})
    env = {KEK_ENV: encode_key(env_kek), SECRETS_DIR_ENV: str(tmp_path)}
    assert load_kek(env, manager) == env_kek


def test_missing_kek_raises(tmp_path: Path) -> None:
    with pytest.raises(KekNotConfiguredError):
        load_kek({SECRETS_DIR_ENV: str(tmp_path)})


@pytest.mark.parametrize(
    "value",
    ["not base64!!", base64.b64encode(b"short").decode(), base64.b64encode(b"x" * 33).decode()],
)
def test_malformed_kek_rejected_without_echoing_value(tmp_path: Path, value: str) -> None:
    with pytest.raises(InvalidKeyError) as exc:
        load_kek({KEK_ENV: value, SECRETS_DIR_ENV: str(tmp_path)})
    assert value not in str(exc.value)


def test_store_rejects_wrong_kek_length() -> None:
    with pytest.raises(InvalidKeyError):
        CredentialStore(b"\x00" * 16)


def test_from_environment(tmp_path: Path) -> None:
    kek = generate_key()
    a = CredentialStore.from_environment({KEK_ENV: encode_key(kek), SECRETS_DIR_ENV: str(tmp_path)})
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = a.new_wrapped_dek(tenant_id)
    enc = a.encrypt(tenant_id, wrapped, connector_id, SECRET)
    assert CredentialStore(kek).decrypt(tenant_id, wrapped, connector_id, enc) == SECRET


# -- Envelope encryption ------------------------------------------------------


def test_round_trip_and_no_plaintext_at_rest(store: CredentialStore) -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    enc = store.encrypt(tenant_id, wrapped, connector_id, SECRET)
    assert SECRET not in enc.ciphertext
    assert b"super-secret" not in enc.ciphertext
    assert enc.aad == credential_aad(tenant_id, connector_id)
    assert store.decrypt(tenant_id, wrapped, connector_id, enc) == SECRET


def test_aad_contains_tenant_and_connector_ids() -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    aad = credential_aad(tenant_id, connector_id)
    assert tenant_id.bytes in aad
    assert connector_id.bytes in aad


def test_nonces_are_unique(store: CredentialStore) -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    a = store.encrypt(tenant_id, wrapped, connector_id, SECRET)
    b = store.encrypt(tenant_id, wrapped, connector_id, SECRET)
    assert a.nonce != b.nonce
    assert a.ciphertext != b.ciphertext


def test_each_tenant_gets_distinct_dek(store: CredentialStore) -> None:
    tenant_id = uuid.uuid4()
    assert store.new_wrapped_dek(tenant_id) != store.new_wrapped_dek(tenant_id)


def test_other_tenant_key_cannot_decrypt(store: CredentialStore) -> None:
    tenant_a, tenant_b, connector_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dek_a, dek_b = store.new_wrapped_dek(tenant_a), store.new_wrapped_dek(tenant_b)
    enc = store.encrypt(tenant_a, dek_a, connector_id, SECRET)
    # Tenant B's own DEK and identity.
    with pytest.raises(DecryptionError):
        store.decrypt(tenant_b, dek_b, connector_id, enc)
    # Tenant B's DEK with an AAD forged to claim Tenant A.
    with pytest.raises(DecryptionError):
        store.decrypt(tenant_a, dek_b, connector_id, enc)


def test_wrapped_dek_bound_to_tenant(store: CredentialStore) -> None:
    tenant_a, tenant_b, connector_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dek_a = store.new_wrapped_dek(tenant_a)
    # Copying Tenant A's wrapped DEK to Tenant B does not let B use it.
    with pytest.raises(DecryptionError):
        store.encrypt(tenant_b, dek_a, connector_id, SECRET)


def test_wrong_connector_cannot_decrypt(store: CredentialStore) -> None:
    tenant_id = uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    enc = store.encrypt(tenant_id, wrapped, uuid.uuid4(), SECRET)
    with pytest.raises(DecryptionError):
        store.decrypt(tenant_id, wrapped, uuid.uuid4(), enc)


def test_different_kek_cannot_unwrap(store: CredentialStore) -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    enc = store.encrypt(tenant_id, wrapped, connector_id, SECRET)
    with pytest.raises(DecryptionError):
        CredentialStore(generate_key()).decrypt(tenant_id, wrapped, connector_id, enc)


@pytest.mark.parametrize("field", ["ciphertext", "nonce"])
def test_tampering_detected(store: CredentialStore, field: str) -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    enc = store.encrypt(tenant_id, wrapped, connector_id, SECRET)
    original: bytes = getattr(enc, field)
    tampered = dataclasses.replace(enc, **{field: bytes([original[0] ^ 0x01]) + original[1:]})
    with pytest.raises(DecryptionError):
        store.decrypt(tenant_id, wrapped, connector_id, tampered)


def test_corrupt_wrapped_dek_rejected(store: CredentialStore) -> None:
    tenant_id = uuid.uuid4()
    with pytest.raises(DecryptionError):
        store.encrypt(tenant_id, b"\x01" + b"\x00" * 10, uuid.uuid4(), SECRET)


def test_empty_secret_round_trips(store: CredentialStore) -> None:
    tenant_id, connector_id = uuid.uuid4(), uuid.uuid4()
    wrapped = store.new_wrapped_dek(tenant_id)
    enc = store.encrypt(tenant_id, wrapped, connector_id, b"")
    assert store.decrypt(tenant_id, wrapped, connector_id, enc) == b""


# -- ORM helpers ----------------------------------------------------------------


def test_seal_and_open_with_models(store: CredentialStore) -> None:
    tenant = _tenant()
    connector_id = uuid.uuid4()
    credential = store.seal(tenant, connector_id, SECRET)
    assert tenant.dek_wrapped is not None
    assert credential.tenant_id == tenant.id
    assert SECRET not in credential.ciphertext
    assert store.open(tenant, connector_id, credential) == SECRET


def test_ensure_tenant_dek_is_stable(store: CredentialStore) -> None:
    tenant = _tenant()
    first = store.ensure_tenant_dek(tenant)
    assert store.ensure_tenant_dek(tenant) == first


def test_open_rejects_credential_from_other_tenant(store: CredentialStore) -> None:
    tenant_a, tenant_b = _tenant(), _tenant()
    connector_id = uuid.uuid4()
    credential = store.seal(tenant_a, connector_id, SECRET)
    store.ensure_tenant_dek(tenant_b)
    with pytest.raises(DecryptionError):
        store.open(tenant_b, connector_id, credential)
    # Re-labelling the row's tenant_id does not help either.
    credential.tenant_id = tenant_b.id
    with pytest.raises(DecryptionError):
        store.open(tenant_b, connector_id, credential)
