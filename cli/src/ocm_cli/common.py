"""Shared pieces of the API commands: options, exit codes, output and error reporting.

Exit codes: 0 success, 1 API or network error, 2 usage or configuration error,
3 authentication or authorization error (HTTP 401/403).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from ocm_cli.client import ApiClient, ApiError, TransportError
from ocm_cli.config import ConfigError, Settings, resolve

__all__ = [
    "ConnectionOptions",
    "ExitCode",
    "JsonOption",
    "api_session",
    "echo_json",
    "fail",
    "format_bytes",
]


class ExitCode(IntEnum):
    OK = 0
    API_ERROR = 1
    USAGE = 2
    AUTH = 3


@dataclass(frozen=True)
class ConnectionOptions:
    api_url: str | None = None
    token: str | None = None
    ca_bundle: Path | None = None


JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON instead of text.")]

# Replaced in tests to route requests to an in-process transport.
make_client: Callable[[Settings], ApiClient] = ApiClient


def echo_json(value: Any, *, err: bool = False) -> None:
    typer.echo(json.dumps(value, indent=2, sort_keys=True), err=err)


def fail(message: str, code: ExitCode, *, as_json: bool = False) -> NoReturn:
    if as_json:
        echo_json({"code": code.name, "message": message}, err=True)
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=int(code))


def format_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    raise AssertionError("unreachable")


def _report_api_error(exc: ApiError, *, as_json: bool) -> NoReturn:
    code = ExitCode.AUTH if exc.is_auth_error else ExitCode.API_ERROR
    if as_json:
        echo_json(exc.envelope(), err=True)
        raise typer.Exit(code=int(code))
    typer.echo(f"Error: {exc.code}: {exc.message} (HTTP {exc.status})", err=True)
    if exc.details is not None:
        typer.echo(f"  details: {json.dumps(exc.details, sort_keys=True)}", err=True)
    typer.echo(f"  request_id: {exc.request_id}", err=True)
    if exc.status == 401:
        typer.echo(
            "  Check the API token (OCM_TOKEN, --token or `ocm config set-token`).", err=True
        )
    elif exc.status == 403:
        typer.echo("  The token's role does not allow this operation.", err=True)
    raise typer.Exit(code=int(code))


@contextmanager
def api_session(ctx: typer.Context, *, as_json: bool) -> Iterator[ApiClient]:
    """Yield a client for the resolved settings and turn failures into exit codes."""
    options = ctx.find_object(ConnectionOptions) or ConnectionOptions()
    try:
        settings = resolve(
            api_url=options.api_url, token=options.token, ca_bundle=options.ca_bundle
        )
    except ConfigError as exc:
        fail(str(exc), ExitCode.USAGE, as_json=as_json)
    try:
        client = make_client(settings)
    except OSError as exc:  # unreadable or invalid CA bundle (ssl.SSLError is an OSError)
        fail(f"cannot load CA bundle: {exc}", ExitCode.USAGE, as_json=as_json)
    try:
        with client:
            yield client
    except ApiError as exc:
        _report_api_error(exc, as_json=as_json)
    except TransportError as exc:
        if as_json:
            echo_json(
                {"code": "TRANSPORT_ERROR", "message": exc.message, "request_id": exc.request_id},
                err=True,
            )
        else:
            typer.echo(f"Error: {exc.message}", err=True)
            typer.echo(f"  request_id: {exc.request_id}", err=True)
        raise typer.Exit(code=int(ExitCode.API_ERROR)) from None
