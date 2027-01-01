"""Property tests for first-start secret generation (Req 27.4).

Feature: open-cloud-migration, Property 50: Bootstrap secrets idempotent.
"""

from __future__ import annotations

import string
import tempfile
from collections.abc import Mapping
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from ocm.bootstrap import (
    DEFAULT_SECRET_SPECS,
    FileSecretBackend,
    KubeConflictError,
    KubernetesSecretBackend,
    KubeSecret,
    bootstrap_secrets,
)
from ocm.credential_store import BOOTSTRAP_KEK_FILENAME, KEY_SIZE, encode_key

NAMES = tuple(spec.name for spec in DEFAULT_SECRET_SPECS)
NAMESPACE = "ocm"
SECRET = "ocm-secrets"  # noqa: S105 - resource name, not a secret

_SAFE = string.ascii_letters + string.digits + "-_"


def _valid_value(name: str) -> st.SearchStrategy[str]:
    """A value that passes the validator for ``name``."""
    if name == BOOTSTRAP_KEK_FILENAME:
        return st.binary(min_size=KEY_SIZE, max_size=KEY_SIZE).map(encode_key)
    min_size = 32 if name == "session_secret" else 16
    return st.text(alphabet=_SAFE, min_size=min_size, max_size=64)


@st.composite
def preexisting(draw: st.DrawFn) -> dict[str, str]:
    """A random subset of the Platform secrets, each with a valid value."""
    subset = draw(st.sets(st.sampled_from(NAMES)))
    return {name: draw(_valid_value(name)) for name in sorted(subset)}


runs = st.integers(min_value=2, max_value=5)


class MemorySecretsApi:
    """In-memory Kubernetes Secret store with resourceVersion checks."""

    def __init__(self) -> None:
        self.secrets: dict[tuple[str, str], KubeSecret] = {}
        self.writes = 0

    def read_secret(self, namespace: str, name: str) -> KubeSecret | None:
        return self.secrets.get((namespace, name))

    def create_secret(self, namespace: str, name: str, data: Mapping[str, str]) -> None:
        if (namespace, name) in self.secrets:
            raise KubeConflictError("exists")
        self.writes += 1
        self.secrets[(namespace, name)] = KubeSecret(dict(data), "1")

    def add_keys(
        self, namespace: str, name: str, data: Mapping[str, str], resource_version: str
    ) -> None:
        current = self.secrets[(namespace, name)]
        if current.resource_version != resource_version:
            raise KubeConflictError("changed")
        self.writes += 1
        self.secrets[(namespace, name)] = KubeSecret(
            {**current.data, **data}, str(int(resource_version) + 1)
        )


def _read_dir(directory: Path) -> dict[str, str]:
    if not directory.exists():
        return {}
    return {p.name: p.read_text(encoding="utf-8") for p in directory.iterdir()}


# Feature: open-cloud-migration, Property 50: Bootstrap secrets idempotent
@given(seed=preexisting(), n_runs=runs, trailing_newline=st.booleans())
def test_file_backend_bootstrap_is_idempotent(
    seed: dict[str, str], n_runs: int, trailing_newline: bool
) -> None:
    """**Validates: Requirements 27.4**"""
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "secrets"
        if seed:
            directory.mkdir()
            for name, value in seed.items():
                (directory / name).write_text(
                    value + ("\n" if trailing_newline else ""), encoding="utf-8"
                )
        before = _read_dir(directory)
        backend = FileSecretBackend(directory)

        first = bootstrap_secrets(backend)
        after_first = _read_dir(directory)

        # First start: only missing secrets are generated; pre-existing files are untouched.
        assert set(first.created) == set(NAMES) - set(seed)
        assert set(first.existing) == set(seed)
        assert set(after_first) == set(NAMES)  # no temporary files left behind
        assert {name: after_first[name] for name in seed} == before

        # Every later start reuses the stored secrets unchanged.
        for _ in range(n_runs - 1):
            again = bootstrap_secrets(backend)
            assert again.created == ()
            assert set(again.existing) == set(NAMES)
            assert _read_dir(directory) == after_first


# Feature: open-cloud-migration, Property 50: Bootstrap secrets idempotent
@given(
    seed=preexisting(),
    extra=st.dictionaries(
        st.sampled_from(["other", "tls.crt", "custom_key"]), st.text(_SAFE, max_size=20)
    ),
    n_runs=runs,
)
def test_kubernetes_backend_bootstrap_is_idempotent(
    seed: dict[str, str], extra: dict[str, str], n_runs: int
) -> None:
    """**Validates: Requirements 27.4**"""
    api = MemorySecretsApi()
    initial = {**extra, **seed}
    if initial:
        api.secrets[(NAMESPACE, SECRET)] = KubeSecret(dict(initial), "7")
    backend = KubernetesSecretBackend(api, NAMESPACE, SECRET)

    first = bootstrap_secrets(backend)
    stored = api.secrets[(NAMESPACE, SECRET)]
    writes_after_first = api.writes

    assert set(first.created) == set(NAMES) - set(seed)
    assert set(first.existing) == set(seed)
    assert set(stored.data) == set(NAMES) | set(extra)
    assert {k: stored.data[k] for k in initial} == initial  # nothing overwritten
    assert writes_after_first == (1 if first.created else 0)

    for _ in range(n_runs - 1):
        again = bootstrap_secrets(backend)
        assert again.created == ()
        assert set(again.existing) == set(NAMES)
        assert api.secrets[(NAMESPACE, SECRET)] == stored
        assert api.writes == writes_after_first
