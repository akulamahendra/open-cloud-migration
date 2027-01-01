"""``ocm audit export``: download the Audit_Log for a time range (Req 14.6).

The Platform returns the entries as JSON Lines or CSV with the SHA-256 of the file in the
``X-Content-SHA256`` header. The command writes the file, recomputes the digest, prints it,
and exits 1 when the two differ (a corrupted or altered download).
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json, fail

__all__ = ["app"]

DIGEST_HEADER = "X-Content-SHA256"
ENTRIES_HEADER = "X-Audit-Entries"

app = typer.Typer(name="audit", help="Export the audit log.")


class AuditFormat(StrEnum):
    JSONL = "jsonl"
    CSV = "csv"


def _instant(value: str | None, name: str, *, as_json: bool) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        fail(f"--{name} is not an ISO 8601 date-time", ExitCode.USAGE, as_json=as_json)
    if parsed.tzinfo is None:
        fail(
            f"--{name} needs a UTC offset, e.g. 2026-01-01T00:00:00+00:00",
            ExitCode.USAGE,
            as_json=as_json,
        )
    return parsed.isoformat()


@app.callback()
def audit() -> None:
    """Export the audit log."""


@app.command("export")
def export_command(
    ctx: typer.Context,
    output: Annotated[Path, typer.Option("--output", "-o", help="File to write.")],
    since: Annotated[
        str | None,
        typer.Option(help="Start of the range, inclusive (ISO 8601 with a UTC offset)."),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(help="End of the range, exclusive (ISO 8601 with a UTC offset)."),
    ] = None,
    fmt: Annotated[AuditFormat, typer.Option("--format", help="jsonl or csv.")] = (
        AuditFormat.JSONL
    ),
    as_json: JsonOption = False,
) -> None:
    """Write the Audit_Log entries of [--since, --until) to --output and print the SHA-256."""
    params = {"format": fmt.value}
    for name, value in (("since", since), ("until", until)):
        text = _instant(value, name, as_json=as_json)
        if text is not None:
            params[name] = text
    with api_session(ctx, as_json=as_json) as client:
        content, headers = client.download("audit/export", params=params)
    digest = hashlib.sha256(content).hexdigest()
    reported = headers.get(DIGEST_HEADER, "")
    output.write_bytes(content)
    result = {
        "output": str(output),
        "entries": int(headers.get(ENTRIES_HEADER, "0") or 0),
        "sha256": digest,
        "verified": digest == reported,
    }
    if as_json:
        echo_json(result)
    else:
        typer.echo(f"Wrote {result['entries']} entries to {output}")
        typer.echo(f"SHA-256: {digest}")
    if digest != reported:
        fail(
            f"digest mismatch: the server reported {reported or 'none'}",
            ExitCode.API_ERROR,
            as_json=as_json,
        )
