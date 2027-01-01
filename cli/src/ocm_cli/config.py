"""Connection settings: API URL, API token and CA bundle.

Each setting comes from the first source that has it: a command-line flag, then an
environment variable (``OCM_API_URL``, ``OCM_TOKEN``, ``OCM_CA_BUNDLE``), then the config
file. The config file is ``config.json`` in the user config directory (``%APPDATA%\\ocm``
on Windows, ``~/.config/ocm`` on Linux, ``~/Library/Application Support/ocm`` on macOS),
or the path in ``OCM_CONFIG``. It is written with mode 0600 where the OS supports it.

The token is a secret: nothing in this module prints it, and :class:`Settings` hides it
from ``repr``.
"""

from __future__ import annotations

import ipaddress
import json
import os
import stat
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit, urlunsplit

import typer

__all__ = [
    "API_PATH",
    "ENV_API_URL",
    "ENV_CA_BUNDLE",
    "ENV_CONFIG",
    "ENV_TOKEN",
    "ConfigError",
    "Settings",
    "config_path",
    "load_file",
    "normalize_api_url",
    "resolve",
    "save_file",
    "validate_token",
]

API_PATH: Final = "/api/v1"
ENV_API_URL: Final = "OCM_API_URL"
ENV_TOKEN: Final = "OCM_TOKEN"  # noqa: S105 - environment variable name, not a secret
ENV_CA_BUNDLE: Final = "OCM_CA_BUNDLE"
ENV_CONFIG: Final = "OCM_CONFIG"
_KEYS: Final = frozenset({"api_url", "token", "ca_bundle"})
_MAX_TOKEN_LENGTH: Final = 4096  # the API rejects longer bearer credentials


class ConfigError(Exception):
    """Missing or invalid configuration (exit code 2)."""


@dataclass(frozen=True)
class Settings:
    api_url: str  # normalized, ends with /api/v1
    token: str = field(repr=False)
    ca_bundle: Path | None = None


def config_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    override = env.get(ENV_CONFIG)
    if override:
        return Path(override)
    return Path(typer.get_app_dir("ocm")) / "config.json"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_api_url(url: str) -> str:
    """Return ``scheme://host[:port][/prefix]/api/v1`` for a Platform URL.

    ``https`` is required; plain ``http`` is accepted only for loopback hosts, so a token is
    never sent unencrypted over a network.
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise ConfigError(f"API URL must be an https:// URL with a host, got {url!r}")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("API URL must not contain a user name or password")
    if parts.query or parts.fragment:
        raise ConfigError("API URL must not contain a query or fragment")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ConfigError("API URL must use https:// (http:// is allowed only for localhost)")
    try:
        parts.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError as exc:
        raise ConfigError(f"API URL has an invalid port: {url!r}") from exc
    path = parts.path.rstrip("/")
    if not path.endswith(API_PATH):
        path += API_PATH
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def validate_token(token: str) -> str:
    token = token.strip()
    if not token:
        raise ConfigError("API token is empty")
    if len(token) > _MAX_TOKEN_LENGTH or not token.isascii() or not token.isprintable():
        raise ConfigError("API token contains invalid characters")
    if any(ch.isspace() for ch in token):
        raise ConfigError("API token must not contain whitespace")
    return token


def load_file(path: Path) -> dict[str, str]:
    """Read the config file; a missing file is an empty config."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file {path} is not valid JSON (line {exc.lineno})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"config file {path} must contain a JSON object")
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        raise ConfigError(f"config file {path} has unknown keys: {', '.join(unknown)}")
    if not all(isinstance(v, str) for v in data.values()):
        raise ConfigError(f"config file {path} values must be strings")
    if "token" in data and sys.platform != "win32":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            typer.echo(
                f"Warning: {path} holds a token and is readable by other users; "
                f"run: chmod 600 {path}",
                err=True,
            )
    return dict(data)


def save_file(path: Path, data: Mapping[str, str]) -> None:
    """Write the config atomically with mode 0600 (owner read/write) where supported."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    # mkstemp creates the file with mode 0600, so the token is never world-readable.
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(sorted(data.items())), fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    if sys.platform != "win32":
        os.chmod(path, 0o600)


def resolve(
    *,
    api_url: str | None = None,
    token: str | None = None,
    ca_bundle: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Merge flags, environment and config file into validated :class:`Settings`."""
    env = os.environ if env is None else env
    path = config_path(env)
    file = load_file(path)

    url = api_url or env.get(ENV_API_URL) or file.get("api_url")
    if not url:
        raise ConfigError(
            f"no API URL: pass --api-url, set {ENV_API_URL}, or run `ocm config set --api-url`"
        )
    secret = token or env.get(ENV_TOKEN) or file.get("token")
    if not secret:
        raise ConfigError(
            f"no API token: set {ENV_TOKEN}, pass --token, or run `ocm config set-token`"
        )
    ca = ca_bundle or env.get(ENV_CA_BUNDLE) or file.get("ca_bundle")
    ca_path = Path(ca).expanduser() if ca else None
    if ca_path is not None and not ca_path.is_file():
        raise ConfigError(f"CA bundle {ca_path} does not exist")
    return Settings(api_url=normalize_api_url(url), token=validate_token(secret), ca_bundle=ca_path)
