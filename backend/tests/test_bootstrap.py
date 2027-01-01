"""Unit tests for first-start secret generation (Req 27.4) and secret-file settings."""

from __future__ import annotations

import base64
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest

from ocm.bootstrap import (
    DEFAULT_SECRET_SPECS,
    BootstrapError,
    FileSecretBackend,
    InClusterSecretsApi,
    InvalidSecretError,
    KubeConflictError,
    KubernetesSecretBackend,
    KubeSecret,
    bootstrap_secrets,
    main,
)
from ocm.config import Settings
from ocm.credential_store import KEY_SIZE, load_kek

NAMES = [spec.name for spec in DEFAULT_SECRET_SPECS]
EXPECTED = {
    "credential_kek",
    "session_secret",
    "postgres_password",
    "redis_password",
    "setup_token",
}
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def read_all(directory: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in directory.iterdir()}


# -- File backend ----------------------------------------------------------------------


def test_first_run_generates_every_secret(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    result = bootstrap_secrets(FileSecretBackend(secrets_dir))

    assert set(result.created) == EXPECTED and result.existing == ()
    values = read_all(secrets_dir)
    assert set(values) == EXPECTED  # no temporary files left behind
    assert len(set(values.values())) == len(values)
    assert len(load_kek({"OCM_SECRETS_DIR": str(secrets_dir)})) == KEY_SIZE


@POSIX
def test_files_and_directory_are_protected(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    bootstrap_secrets(FileSecretBackend(secrets_dir))

    assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
    for path in secrets_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_second_run_is_a_noop(tmp_path: Path) -> None:
    backend = FileSecretBackend(tmp_path)
    bootstrap_secrets(backend)
    before = read_all(tmp_path)

    result = bootstrap_secrets(backend)

    assert result.created == () and set(result.existing) == EXPECTED
    assert read_all(tmp_path) == before


def test_only_missing_secrets_are_generated(tmp_path: Path) -> None:
    existing = "s" * 40
    (tmp_path / "session_secret").write_text(existing + "\n", encoding="utf-8")

    result = bootstrap_secrets(FileSecretBackend(tmp_path))

    assert result.existing == ("session_secret",)
    assert set(result.created) == EXPECTED - {"session_secret"}
    assert (tmp_path / "session_secret").read_text(encoding="utf-8") == existing + "\n"


def test_invalid_existing_secret_is_kept_and_reported_without_value(tmp_path: Path) -> None:
    bad = "not-a-valid-kek-value"
    (tmp_path / "credential_kek").write_text(bad, encoding="utf-8")

    with pytest.raises(InvalidSecretError) as info:
        bootstrap_secrets(FileSecretBackend(tmp_path))

    assert "credential_kek" in str(info.value) and bad not in str(info.value)
    assert read_all(tmp_path) == {"credential_kek": bad}


def test_add_missing_never_replaces_a_file_that_appeared(tmp_path: Path) -> None:
    (tmp_path / "redis_password").write_text("written-by-other-run", encoding="utf-8")
    backend = FileSecretBackend(tmp_path)

    created = backend.add_missing({"redis_password": "x" * 32, "postgres_password": "y" * 32})

    assert created == {"postgres_password"}
    assert read_all(tmp_path) == {
        "redis_password": "written-by-other-run",
        "postgres_password": "y" * 32,
    }


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o700, 0o200, 0o1600])
def test_unsafe_file_modes_are_rejected(tmp_path: Path, mode: int) -> None:
    with pytest.raises(BootstrapError):
        FileSecretBackend(tmp_path, file_mode=mode)


# -- Kubernetes backend ----------------------------------------------------------------


class MemorySecretsApi:
    """In-memory Kubernetes Secret store with resourceVersion checks."""

    def __init__(self) -> None:
        self.secrets: dict[tuple[str, str], KubeSecret] = {}
        self.conflicts_to_inject = 0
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
        if self.conflicts_to_inject:
            self.conflicts_to_inject -= 1
            # Simulate a concurrent writer bumping the version.
            current = KubeSecret(current.data, str(int(current.resource_version) + 1))
            self.secrets[(namespace, name)] = current
        if current.resource_version != resource_version:
            raise KubeConflictError("changed")
        self.writes += 1
        merged = {**current.data, **data}
        self.secrets[(namespace, name)] = KubeSecret(merged, str(int(resource_version) + 1))


def test_kubernetes_backend_creates_then_noops() -> None:
    api = MemorySecretsApi()
    backend = KubernetesSecretBackend(api, "ocm", "ocm-secrets")

    first = bootstrap_secrets(backend)
    stored = dict(api.secrets[("ocm", "ocm-secrets")].data)
    second = bootstrap_secrets(backend)

    assert set(first.created) == EXPECTED and second.created == ()
    assert api.secrets[("ocm", "ocm-secrets")].data == stored and api.writes == 1


def test_kubernetes_backend_adds_only_missing_keys_after_conflict() -> None:
    api = MemorySecretsApi()
    api.secrets[("ocm", "s")] = KubeSecret({"session_secret": "k" * 40, "other": "x"}, "7")
    api.conflicts_to_inject = 2

    result = bootstrap_secrets(KubernetesSecretBackend(api, "ocm", "s"))

    data = api.secrets[("ocm", "s")].data
    assert result.existing == ("session_secret",)
    assert data["session_secret"] == "k" * 40 and data["other"] == "x"
    assert set(data) == EXPECTED | {"other"}


def test_in_cluster_api_speaks_the_kubernetes_rest_api() -> None:
    seen: list[httpx.Request] = []
    store: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = "/api/v1/namespaces/ns/secrets"
        if request.method == "GET":
            if not store:
                return httpx.Response(404, json={"kind": "Status"})
            return httpx.Response(200, json={"data": store, "metadata": {"resourceVersion": "3"}})
        body = json.loads(request.content)
        if request.method == "POST" and request.url.path == path:
            if store:
                return httpx.Response(409, json={"kind": "Status"})
            store.update(body["data"])
            return httpx.Response(201, json=body)
        if request.method == "PATCH" and request.url.path == f"{path}/s":
            if body["metadata"]["resourceVersion"] != "3":
                return httpx.Response(409, json={"kind": "Status"})
            store.update(body["data"])
            return httpx.Response(200, json={})
        return httpx.Response(500)

    client = httpx.Client(base_url="https://k8s", transport=httpx.MockTransport(handler))
    api = InClusterSecretsApi(client)

    assert api.read_secret("ns", "s") is None
    api.create_secret("ns", "s", {"a": "1"})
    assert base64.b64decode(store["a"]) == b"1"
    with pytest.raises(KubeConflictError):
        api.create_secret("ns", "s", {"a": "2"})
    api.add_keys("ns", "s", {"b": "2"}, "3")
    with pytest.raises(KubeConflictError):
        api.add_keys("ns", "s", {"c": "3"}, "2")
    assert api.read_secret("ns", "s") == KubeSecret({"a": "1", "b": "2"}, "3")
    patch = next(r for r in seen if r.method == "PATCH")
    assert patch.headers["content-type"] == "application/merge-patch+json"


def test_in_cluster_api_errors_omit_response_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="forbidden-detail")

    api = InClusterSecretsApi(
        httpx.Client(base_url="https://k8s", transport=httpx.MockTransport(handler))
    )
    with pytest.raises(BootstrapError) as info:
        api.read_secret("ns", "s")
    assert "403" in str(info.value) and "forbidden-detail" not in str(info.value)


# -- CLI -------------------------------------------------------------------------------


def test_cli_generates_secrets_without_logging_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"OCM_SECRETS_DIR": str(tmp_path)}

    assert main([], environ=env) == 0
    assert main([], environ=env) == 0

    output = capsys.readouterr().err
    assert "bootstrap_complete" in output and "bootstrap_noop" in output
    for value in read_all(tmp_path).values():
        assert value not in output


def test_cli_kubernetes_backend_uses_injected_api() -> None:
    api = MemorySecretsApi()

    code = main(
        ["--backend", "kubernetes", "--namespace", "ocm"],
        environ={},
        kube_api_factory=lambda: api,
    )

    assert code == 0 and set(api.secrets[("ocm", "ocm-secrets")].data) == EXPECTED


def test_cli_reports_failure(tmp_path: Path) -> None:
    (tmp_path / "postgres_password").write_text("short", encoding="utf-8")
    assert main(["--secrets-dir", str(tmp_path)], environ={}) == 1


# -- Settings read the secrets dir -----------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "OCM_SESSION_SECRET",
        "OCM_DATABASE_URL",
        "OCM_REDIS_URL",
        "OCM_DATABASE_PASSWORD",
        "OCM_REDIS_PASSWORD",
        "OCM_SECRETS_DIR",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.usefixtures("clean_env")
def test_settings_read_generated_secrets(tmp_path: Path) -> None:
    bootstrap_secrets(FileSecretBackend(tmp_path))
    values = read_all(tmp_path)

    settings = Settings(secrets_dir=tmp_path)

    assert settings.session_secret is not None
    assert settings.session_secret.get_secret_value() == values["session_secret"]
    assert settings.database_url == (
        f"postgresql+psycopg://ocm:{values['postgres_password']}@localhost:5432/ocm"
    )
    assert settings.redis_url == f"redis://:{values['redis_password']}@localhost:6379/0"


@pytest.mark.usefixtures("clean_env")
def test_settings_env_and_explicit_url_passwords_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_secrets(FileSecretBackend(tmp_path))
    monkeypatch.setenv("OCM_SESSION_SECRET", "e" * 40)
    monkeypatch.setenv("OCM_DATABASE_URL", "postgresql+psycopg://u:own@db/ocm")
    monkeypatch.setenv("OCM_REDIS_URL", "redis://cache:6379/1")
    monkeypatch.setenv("OCM_SECRETS_DIR", str(tmp_path))

    settings = Settings()

    assert settings.session_secret is not None
    assert settings.session_secret.get_secret_value() == "e" * 40
    assert settings.database_url == "postgresql+psycopg://u:own@db/ocm"
    redis_password = read_all(tmp_path)["redis_password"]
    assert settings.redis_url == f"redis://:{redis_password}@cache:6379/1"


@pytest.mark.usefixtures("clean_env")
def test_settings_without_secret_files_keep_defaults(tmp_path: Path) -> None:
    settings = Settings(secrets_dir=tmp_path / "absent")

    assert settings.session_secret is None
    assert settings.database_url == "postgresql+psycopg://ocm:ocm@localhost:5432/ocm"
    assert settings.redis_url == "redis://localhost:6379/0"
