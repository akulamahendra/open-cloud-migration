"""Property tests for the Credential_Store.

Feature: open-cloud-migration, Property 1: Credential encryption round trip and tenant binding
"""

from __future__ import annotations

import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ocm.credential_store import KEY_SIZE, CredentialStore, DecryptionError
from ocm.db.models import Tenant

keys = st.binary(min_size=KEY_SIZE, max_size=KEY_SIZE)
uuids = st.uuids()
# At least 8 bytes so "ciphertext does not contain plaintext" cannot hold by chance
# (a 1-byte secret appears in random ciphertext with high probability).
secrets = st.binary(min_size=8, max_size=2048)
distinct_tenants = st.tuples(uuids, uuids).filter(lambda pair: pair[0] != pair[1])


@given(kek=keys, tenants=distinct_tenants, connector_id=uuids, secret=secrets)
def test_property_1_round_trip_and_tenant_binding(
    kek: bytes,
    tenants: tuple[uuid.UUID, uuid.UUID],
    connector_id: uuid.UUID,
    secret: bytes,
) -> None:
    """Property 1 through CredentialStore.encrypt and decrypt.

    Feature: open-cloud-migration, Property 1: Credential encryption round trip and tenant binding

    **Validates: Requirements 1.3, 30.2**
    """
    store = CredentialStore(kek)
    tenant_a, tenant_b = tenants
    dek_a = store.new_wrapped_dek(tenant_a)
    dek_b = store.new_wrapped_dek(tenant_b)

    enc = store.encrypt(tenant_a, dek_a, connector_id, secret)

    # Round trip under Tenant A's key.
    assert store.decrypt(tenant_a, dek_a, connector_id, enc) == secret
    # Ciphertext does not reveal the plaintext.
    assert secret not in enc.ciphertext
    # Decryption under Tenant B fails: B's identity with B's key, B's identity with
    # A's wrapped key, and A's identity with B's key.
    for tenant_id, dek in ((tenant_b, dek_b), (tenant_b, dek_a), (tenant_a, dek_b)):
        with pytest.raises(DecryptionError):
            store.decrypt(tenant_id, dek, connector_id, enc)


@given(kek=keys, tenants=distinct_tenants, connector_id=uuids, secret=secrets)
def test_property_1_seal_open_tenant_binding(
    kek: bytes,
    tenants: tuple[uuid.UUID, uuid.UUID],
    connector_id: uuid.UUID,
    secret: bytes,
) -> None:
    """Property 1 through CredentialStore.seal and open.

    Feature: open-cloud-migration, Property 1: Credential encryption round trip and tenant binding

    Same property through the ORM helpers, including a Credential row re-labelled
    with Tenant B's id (row moved between Tenants).

    **Validates: Requirements 1.3, 30.2**
    """
    store = CredentialStore(kek)
    tenant_a = Tenant(id=tenants[0], name="a", slug="a")
    tenant_b = Tenant(id=tenants[1], name="b", slug="b")
    store.ensure_tenant_dek(tenant_b)

    credential = store.seal(tenant_a, connector_id, secret)

    assert store.open(tenant_a, connector_id, credential) == secret
    assert secret not in credential.ciphertext
    with pytest.raises(DecryptionError):
        store.open(tenant_b, connector_id, credential)
    credential.tenant_id = tenant_b.id
    with pytest.raises(DecryptionError):
        store.open(tenant_b, connector_id, credential)
