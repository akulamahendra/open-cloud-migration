"""First-start secret generation for the ``bootstrap`` init container (Req 27.4).

Run as ``python -m ocm.bootstrap``. It generates any missing Platform secret and stores it
in one of two backends:

* ``file`` (docker compose): one file per secret in ``OCM_SECRETS_DIR``, created with mode
  0600 (or 0640/0400/0440) inside a 0700 directory. Each file is written to a temporary
  name, fsynced, then hard-linked into place, so readers never see a partial file and an
  existing file is never replaced, even when two bootstrap runs race.
* ``kubernetes`` (Helm): keys of one Kubernetes Secret, created if absent, or extended with
  only the missing keys using a ``resourceVersion``-guarded merge patch. The Helm chart
  mounts that Secret at ``OCM_SECRETS_DIR``, so the API and workers read the same files.

A secret that already exists is never overwritten, so a run with every secret present is
a no-op. Logs and errors name secrets but never contain their values.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import json
import os
import secrets
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

import httpx
import structlog

from ocm.config import (
    DEFAULT_SECRETS_DIR,
    POSTGRES_PASSWORD_FILE,
    REDIS_PASSWORD_FILE,
    SESSION_SECRET_FILE,
    SETUP_TOKEN_FILE,
)
from ocm.credential_store import (
    BOOTSTRAP_KEK_FILENAME,
    SECRETS_DIR_ENV,
    InvalidKeyError,
    decode_key,
    encode_key,
    generate_key,
)
from ocm.logs import configure_logging

__all__ = [
    "DEFAULT_SECRET_SPECS",
    "BootstrapError",
    "BootstrapResult",
    "FileSecretBackend",
    "InClusterSecretsApi",
    "InvalidSecretError",
    "KubeConflictError",
    "KubeSecret",
    "KubernetesSecretBackend",
    "KubernetesSecretsApi",
    "SecretBackend",
    "SecretSpec",
    "bootstrap_secrets",
    "main",
]

DEFAULT_FILE_MODE: Final = 0o600
DIR_MODE: Final = 0o700
DEFAULT_K8S_SECRET_NAME: Final = "ocm-secrets"  # noqa: S105 - resource name, not a secret
SERVICE_ACCOUNT_DIR: Final = Path("/var/run/secrets/kubernetes.io/serviceaccount")

BACKEND_ENV: Final = "OCM_BOOTSTRAP_BACKEND"
FILE_MODE_ENV: Final = "OCM_BOOTSTRAP_FILE_MODE"
K8S_NAMESPACE_ENV: Final = "OCM_BOOTSTRAP_K8S_NAMESPACE"
K8S_SECRET_ENV: Final = "OCM_BOOTSTRAP_K8S_SECRET"  # noqa: S105 - env var name

# Group/other write or execute and any "other" access are never allowed on secret files.
_FORBIDDEN_MODE_BITS: Final = 0o137
_MIN_SESSION_SECRET_BYTES: Final = 32
_MIN_PASSWORD_CHARS: Final = 16
_MAX_PATCH_ATTEMPTS: Final = 5

log = structlog.get_logger(__name__)


class BootstrapError(Exception):
    """Secret bootstrap failed. Messages never contain secret values."""


class InvalidSecretError(BootstrapError):
    """An existing secret is malformed; it is left untouched."""


# -- Secret catalogue ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SecretSpec:
    name: str
    generate: Callable[[], str]
    # Returns None when the value is acceptable, else a reason (without the value).
    validate: Callable[[str], str | None]


def _validate_kek(value: str) -> str | None:
    try:
        decode_key(value, "bootstrap")
    except InvalidKeyError:
        return "must be a base64-encoded 32-byte key"
    return None


def _validate_session_secret(value: str) -> str | None:
    if len(value.encode("utf-8")) < _MIN_SESSION_SECRET_BYTES:
        return f"must be at least {_MIN_SESSION_SECRET_BYTES} bytes"
    return None


def _validate_password(value: str) -> str | None:
    if len(value) < _MIN_PASSWORD_CHARS:
        return f"must be at least {_MIN_PASSWORD_CHARS} characters"
    return None


# URL-safe alphabets, so the passwords can be embedded in database and Redis URLs.
# Database backups are encrypted with the credential KEK (design: Deployment), so there is
# no separate backup key.
DEFAULT_SECRET_SPECS: Final[tuple[SecretSpec, ...]] = (
    SecretSpec(BOOTSTRAP_KEK_FILENAME, lambda: encode_key(generate_key()), _validate_kek),
    SecretSpec(SESSION_SECRET_FILE, lambda: secrets.token_urlsafe(48), _validate_session_secret),
    SecretSpec(POSTGRES_PASSWORD_FILE, lambda: secrets.token_urlsafe(32), _validate_password),
    SecretSpec(REDIS_PASSWORD_FILE, lambda: secrets.token_urlsafe(32), _validate_password),
    SecretSpec(SETUP_TOKEN_FILE, lambda: secrets.token_urlsafe(24), _validate_password),
)


# -- Backends --------------------------------------------------------------------------


class SecretBackend(Protocol):
    """Storage for bootstrap secrets. Implementations must never overwrite a value."""

    def load(self, names: Collection[str]) -> dict[str, str]:
        """Return the stored value for each of ``names`` that exists."""
        ...

    def add_missing(self, values: Mapping[str, str]) -> set[str]:
        """Store each value whose name is absent; return the names actually stored.

        A name that appeared concurrently (another bootstrap run) keeps its stored value.
        """
        ...


class FileSecretBackend:
    """One file per secret in a protected directory."""

    def __init__(self, directory: Path, *, file_mode: int = DEFAULT_FILE_MODE) -> None:
        if file_mode & ~0o777 or file_mode & _FORBIDDEN_MODE_BITS or not file_mode & 0o400:
            raise BootstrapError(
                f"file mode {file_mode:#o} is not allowed; use 0600, 0640, 0400, or 0440"
            )
        self.directory = directory
        self.file_mode = file_mode

    def load(self, names: Collection[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for name in names:
            path = self.directory / _check_name(name)
            if not os.path.lexists(path):
                continue
            if not path.is_file():
                raise InvalidSecretError(f"secret {name!r} at {path} is not a regular file")
            try:
                found[name] = path.read_text(encoding="utf-8").strip()
            except UnicodeDecodeError:
                raise InvalidSecretError(f"secret {name!r} is not UTF-8 text") from None
            except OSError as exc:
                raise BootstrapError(f"cannot read secret {name!r}: {exc.strerror}") from None
        return found

    def add_missing(self, values: Mapping[str, str]) -> set[str]:
        if not values:
            return set()
        try:
            self.directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        except OSError as exc:
            raise BootstrapError(
                f"cannot create secrets directory {self.directory}: {exc.strerror}"
            ) from None
        created = {name for name, value in values.items() if self._create(name, value)}
        _fsync_dir(self.directory)
        return created

    def _create(self, name: str, value: str) -> bool:
        final = self.directory / _check_name(name)
        tmp = self.directory / f".{name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(tmp, flags, self.file_mode)
            try:
                os.write(fd, value.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(tmp, self.file_mode)  # the umask may have cleared bits
            try:
                os.link(tmp, final)  # atomic, and fails instead of replacing
            except FileExistsError:
                return False
            return True
        except OSError as exc:
            raise BootstrapError(f"cannot write secret {name!r}: {exc.strerror}") from None
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _check_name(name: str) -> str:
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        raise BootstrapError(f"invalid secret name {name!r}")
    return name


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class KubeConflictError(BootstrapError):
    """The Secret already exists, or changed since it was read (HTTP 409)."""


@dataclass(frozen=True, slots=True)
class KubeSecret:
    data: dict[str, str]  # decoded values
    resource_version: str


class KubernetesSecretsApi(Protocol):
    """The three Kubernetes API calls the bootstrap needs."""

    def read_secret(self, namespace: str, name: str) -> KubeSecret | None: ...

    def create_secret(self, namespace: str, name: str, data: Mapping[str, str]) -> None:
        """Create the Secret; raise KubeConflictError if it exists."""
        ...

    def add_keys(
        self, namespace: str, name: str, data: Mapping[str, str], resource_version: str
    ) -> None:
        """Merge ``data`` into the Secret; raise KubeConflictError if it changed."""
        ...


class KubernetesSecretBackend:
    """Keys of one Kubernetes Secret (opaque)."""

    def __init__(self, api: KubernetesSecretsApi, namespace: str, name: str) -> None:
        self.api = api
        self.namespace = namespace
        self.name = name

    def load(self, names: Collection[str]) -> dict[str, str]:
        current = self.api.read_secret(self.namespace, self.name)
        if current is None:
            return {}
        return {k: v.strip() for k, v in current.data.items() if k in names}

    def add_missing(self, values: Mapping[str, str]) -> set[str]:
        if not values:
            return set()
        for _ in range(_MAX_PATCH_ATTEMPTS):
            current = self.api.read_secret(self.namespace, self.name)
            try:
                if current is None:
                    self.api.create_secret(self.namespace, self.name, values)
                    return set(values)
                todo = {k: v for k, v in values.items() if k not in current.data}
                if todo:
                    self.api.add_keys(self.namespace, self.name, todo, current.resource_version)
                return set(todo)
            except KubeConflictError:
                continue  # another run changed the Secret; re-read and retry
        raise BootstrapError(
            f"Secret {self.namespace}/{self.name} kept changing; gave up after "
            f"{_MAX_PATCH_ATTEMPTS} attempts"
        )


class InClusterSecretsApi:
    """KubernetesSecretsApi over the REST API, using the pod's service account."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    @classmethod
    def from_service_account(
        cls,
        environ: Mapping[str, str] | None = None,
        sa_dir: Path = SERVICE_ACCOUNT_DIR,
    ) -> InClusterSecretsApi:
        env = os.environ if environ is None else environ
        host = env.get("KUBERNETES_SERVICE_HOST")
        port = env.get("KUBERNETES_SERVICE_PORT", "443")
        if not host:
            raise BootstrapError("not running in a Kubernetes pod (KUBERNETES_SERVICE_HOST unset)")
        try:
            token = (sa_dir / "token").read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise BootstrapError(f"cannot read service account token: {exc.strerror}") from None
        if ":" in host:
            host = f"[{host}]"  # IPv6
        client = httpx.Client(
            base_url=f"https://{host}:{port}",
            headers={"Authorization": f"Bearer {token}"},
            verify=str(sa_dir / "ca.crt"),
            timeout=30.0,
        )
        return cls(client)

    def _path(self, namespace: str, name: str | None = None) -> str:
        base = f"/api/v1/namespaces/{namespace}/secrets"
        return base if name is None else f"{base}/{name}"

    def read_secret(self, namespace: str, name: str) -> KubeSecret | None:
        resp = self._client.get(self._path(namespace, name))
        if resp.status_code == 404:
            return None
        _raise_for_status(resp, "read", namespace, name)
        body = resp.json()
        try:
            data = {k: _b64decode(v, k) for k, v in (body.get("data") or {}).items()}
            return KubeSecret(data=data, resource_version=body["metadata"]["resourceVersion"])
        except (KeyError, TypeError, AttributeError):
            raise BootstrapError(f"unexpected Secret format for {namespace}/{name}") from None

    def create_secret(self, namespace: str, name: str, data: Mapping[str, str]) -> None:
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "labels": {"app.kubernetes.io/managed-by": "ocm-bootstrap"},
            },
            "data": {k: _b64encode(v) for k, v in data.items()},
        }
        resp = self._client.post(self._path(namespace), json=body)
        _raise_for_status(resp, "create", namespace, name)

    def add_keys(
        self, namespace: str, name: str, data: Mapping[str, str], resource_version: str
    ) -> None:
        patch = {
            "metadata": {"resourceVersion": resource_version},
            "data": {k: _b64encode(v) for k, v in data.items()},
        }
        resp = self._client.patch(
            self._path(namespace, name),
            content=json.dumps(patch).encode("utf-8"),
            headers={"Content-Type": "application/merge-patch+json"},
        )
        _raise_for_status(resp, "update", namespace, name)


def _raise_for_status(resp: httpx.Response, action: str, namespace: str, name: str) -> None:
    if resp.status_code == 409:
        raise KubeConflictError(f"Secret {namespace}/{name} conflict on {action}")
    if resp.is_error:
        # The body is not included: a Secret response may contain values.
        raise BootstrapError(f"cannot {action} Secret {namespace}/{name}: HTTP {resp.status_code}")


def _b64encode(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _b64decode(value: str, key: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        raise InvalidSecretError(f"secret {key!r} in the Kubernetes Secret is not valid") from None


# -- Core ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    created: tuple[str, ...]
    existing: tuple[str, ...]


def bootstrap_secrets(
    backend: SecretBackend, specs: Sequence[SecretSpec] = DEFAULT_SECRET_SPECS
) -> BootstrapResult:
    """Generate and store every secret in ``specs`` that the backend lacks.

    Existing secrets are validated and kept as they are; a malformed one raises
    InvalidSecretError rather than being replaced, since replacing a KEK or database
    password would lock the Platform out of its own data.
    """
    names = [spec.name for spec in specs]
    existing = backend.load(names)
    for spec in specs:
        if spec.name in existing:
            reason = spec.validate(existing[spec.name])
            if reason:
                raise InvalidSecretError(f"existing secret {spec.name!r} {reason}")

    missing = {spec.name: spec.generate() for spec in specs if spec.name not in existing}
    created = backend.add_missing(missing) if missing else set()

    if missing and created != set(missing):
        # Another run stored some of them first; confirm they are all present now.
        present = backend.load(names)
        absent = [name for name in names if name not in present]
        if absent:
            raise BootstrapError(f"secrets still missing after bootstrap: {', '.join(absent)}")

    return BootstrapResult(
        created=tuple(n for n in names if n in created),
        existing=tuple(n for n in names if n not in created),
    )


# -- CLI -------------------------------------------------------------------------------


def _parse_mode(text: str) -> int:
    try:
        return int(text, 8)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid octal file mode: {text!r}") from None


def _build_parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ocm.bootstrap",
        description="Generate missing Platform secrets; a no-op when they all exist.",
    )
    parser.add_argument(
        "--backend",
        choices=("file", "kubernetes"),
        default=env.get(BACKEND_ENV, "file"),
        help=f"where to store secrets (env {BACKEND_ENV}; default file)",
    )
    parser.add_argument(
        "--secrets-dir",
        type=Path,
        default=Path(env.get(SECRETS_DIR_ENV) or DEFAULT_SECRETS_DIR),
        help=f"file backend directory (env {SECRETS_DIR_ENV}; default {DEFAULT_SECRETS_DIR})",
    )
    parser.add_argument(
        "--file-mode",
        type=_parse_mode,
        default=env.get(FILE_MODE_ENV, "600"),  # argparse applies `type` to str defaults
        help=f"octal mode for secret files: 600, 640, 400, or 440 (env {FILE_MODE_ENV})",
    )
    parser.add_argument(
        "--namespace",
        default=env.get(K8S_NAMESPACE_ENV),
        help=f"Kubernetes namespace (env {K8S_NAMESPACE_ENV}; default: the pod's namespace)",
    )
    parser.add_argument(
        "--secret-name",
        default=env.get(K8S_SECRET_ENV, DEFAULT_K8S_SECRET_NAME),
        help=f"Kubernetes Secret name (env {K8S_SECRET_ENV}; default {DEFAULT_K8S_SECRET_NAME})",
    )
    return parser


def _make_backend(
    args: argparse.Namespace,
    kube_api_factory: Callable[[], KubernetesSecretsApi],
) -> tuple[SecretBackend, dict[str, str]]:
    if args.backend == "file":
        return FileSecretBackend(args.secrets_dir, file_mode=args.file_mode), {
            "directory": str(args.secrets_dir)
        }
    namespace = args.namespace
    if not namespace:
        try:
            namespace = (SERVICE_ACCOUNT_DIR / "namespace").read_text(encoding="utf-8").strip()
        except OSError:
            raise BootstrapError(
                f"Kubernetes namespace unknown; pass --namespace or set {K8S_NAMESPACE_ENV}"
            ) from None
    backend = KubernetesSecretBackend(kube_api_factory(), namespace, args.secret_name)
    return backend, {"namespace": namespace, "resource": args.secret_name}


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    kube_api_factory: Callable[[], KubernetesSecretsApi] | None = None,
) -> int:
    """CLI entry point. Returns 0 on success, 1 on failure."""
    env = os.environ if environ is None else environ
    args = _build_parser(env).parse_args(argv)
    configure_logging()
    factory = kube_api_factory or (lambda: InClusterSecretsApi.from_service_account(env))
    try:
        backend, where = _make_backend(args, factory)
        result = bootstrap_secrets(backend)
    except BootstrapError as exc:
        log.error("bootstrap_failed", backend=args.backend, reason=str(exc))
        return 1
    log.info(
        "bootstrap_complete" if result.created else "bootstrap_noop",
        backend=args.backend,
        created=list(result.created),
        kept=list(result.existing),
        **where,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
