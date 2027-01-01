"""``ocm config``: store the API URL, CA bundle and token in the user config file.

The token is read from a hidden prompt or from standard input, never from a command-line
argument here, and is never printed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated

import typer

from ocm_cli.common import ExitCode, JsonOption, echo_json, fail
from ocm_cli.config import (
    ENV_API_URL,
    ENV_CA_BUNDLE,
    ENV_TOKEN,
    ConfigError,
    config_path,
    load_file,
    normalize_api_url,
    save_file,
    validate_token,
)

__all__ = ["app"]

API_TOKEN_PREFIX = "ocm_pat_"  # noqa: S105 - public prefix, not a secret

app = typer.Typer(name="config", help="Show and change the saved connection settings.")


def _load() -> tuple[Path, dict[str, str]]:
    path = config_path()
    try:
        return path, load_file(path)
    except ConfigError as exc:
        fail(str(exc), ExitCode.USAGE)


def _save(path: Path, data: dict[str, str]) -> None:
    try:
        save_file(path, data)
    except OSError as exc:
        fail(f"cannot write {path}: {exc.strerror}", ExitCode.USAGE)


@app.command("set")
def set_command(
    api_url: Annotated[
        str | None, typer.Option("--api-url", help="Platform URL, e.g. https://ocm.example.com")
    ] = None,
    ca_bundle: Annotated[
        Path | None,
        typer.Option("--ca-bundle", help="PEM file of CA certificates to trust for the API."),
    ] = None,
) -> None:
    """Save the API URL and/or CA bundle."""
    if api_url is None and ca_bundle is None:
        fail("nothing to set: pass --api-url and/or --ca-bundle", ExitCode.USAGE)
    path, data = _load()
    if api_url is not None:
        try:
            data["api_url"] = normalize_api_url(api_url)
        except ConfigError as exc:
            fail(str(exc), ExitCode.USAGE)
    if ca_bundle is not None:
        resolved = ca_bundle.expanduser().resolve()
        if not resolved.is_file():
            fail(f"CA bundle {resolved} does not exist", ExitCode.USAGE)
        data["ca_bundle"] = str(resolved)
    _save(path, data)
    typer.echo(f"Saved to {path}")


@app.command("set-token")
def set_token_command(
    stdin: Annotated[
        bool, typer.Option("--stdin", help="Read the token from standard input.")
    ] = False,
) -> None:
    """Save an API token (ocm_pat_...) to the config file, readable only by you."""
    raw = sys.stdin.readline() if stdin else typer.prompt("API token", hide_input=True)
    try:
        token = validate_token(raw)
    except ConfigError as exc:
        fail(str(exc), ExitCode.USAGE)
    if not token.startswith(API_TOKEN_PREFIX):
        typer.echo(
            f"Warning: API tokens start with {API_TOKEN_PREFIX}; a session token expires.",
            err=True,
        )
    path, data = _load()
    data["token"] = token
    _save(path, data)
    typer.echo(f"Token saved to {path}")


@app.command("unset-token")
def unset_token_command() -> None:
    """Remove the saved token from the config file."""
    path, data = _load()
    if data.pop("token", None) is None:
        typer.echo("No token saved")
        return
    _save(path, data)
    typer.echo(f"Token removed from {path}")


def _source(env_name: str, key: str, data: dict[str, str]) -> str | None:
    if os.environ.get(env_name):
        return f"env {env_name}"
    if data.get(key):
        return "config file"
    return None


@app.command("show")
def show_command(as_json: JsonOption = False) -> None:
    """Show the settings and where each comes from. The token itself is never shown."""
    path, data = _load()
    api_url = os.environ.get(ENV_API_URL) or data.get("api_url")
    ca_bundle = os.environ.get(ENV_CA_BUNDLE) or data.get("ca_bundle")
    token_source = _source(ENV_TOKEN, "token", data)
    if as_json:
        echo_json(
            {
                "config_file": str(path),
                "api_url": api_url,
                "api_url_source": _source(ENV_API_URL, "api_url", data),
                "ca_bundle": ca_bundle,
                "token_set": token_source is not None,
                "token_source": token_source,
            }
        )
        return
    typer.echo(f"Config file: {path}")
    typer.echo(f"API URL:     {api_url or '(not set)'}")
    typer.echo(f"CA bundle:   {ca_bundle or '(system trust store)'}")
    typer.echo(f"Token:       {'set (' + token_source + ')' if token_source else '(not set)'}")
