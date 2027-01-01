"""``ocm batch rollback``: undo a migration Batch (Req 8.2-8.5, 22.2).

The command first prints the rollback preview (reversible and irreversible item counts and
why items cannot be reversed) and asks for confirmation; ``--yes`` skips the question for
scripts. ``--wait`` follows the rollback report until the worker finishes and exits 0 only
when no reversal failed.
"""

from __future__ import annotations

import time
import uuid
from typing import Annotated, Any, Final

import typer

from ocm_cli.client import ApiClient
from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json

__all__ = ["app", "format_preview", "format_rollback", "wait_for_rollback"]

POLL_SECONDS: Final = 2.0
FINISHED: Final = frozenset({"completed", "failed"})

app = typer.Typer(name="batch", help="Roll back migration batches.")

JobId = Annotated[uuid.UUID, typer.Argument(help="Job id.", metavar="JOB_ID")]
BatchId = Annotated[uuid.UUID, typer.Argument(help="Batch id.", metavar="BATCH_ID")]


@app.callback()
def batch() -> None:
    """Roll back migration batches."""


def format_preview(p: dict[str, Any]) -> str:
    lines = [
        f"Batch:        {p.get('batch_id')}",
        f"Items:        {p.get('total', 0)}",
        f"Reversible:   {p.get('reversible', 0)}",
        f"Irreversible: {p.get('irreversible', 0)}",
    ]
    reasons: dict[str, int] = p.get("reasons") or {}
    lines += [f"  {code:<24} {count}" for code, count in sorted(reasons.items())]
    irreversible = [i for i in p.get("items") or [] if not i.get("reversible")]
    if irreversible:
        lines.append("Irreversible items:")
        lines += [
            f"  {i.get('source_path')}  ({', '.join(i.get('reasons') or [])})"
            for i in irreversible[:20]
        ]
        if len(irreversible) > 20:
            lines.append(f"  ... and {len(irreversible) - 20} more")
    return "\n".join(lines)


def format_rollback(r: dict[str, Any]) -> str:
    return (
        f"Rollback {r.get('id')}: {r.get('status')}, {r.get('reversed', 0)} reversed, "
        f"{r.get('irreversible', 0)} irreversible, {r.get('failed', 0)} failed"
    )


def wait_for_rollback(
    client: ApiClient, path: str, *, poll: float = POLL_SECONDS, timeout: float = 3600.0
) -> dict[str, Any]:
    """Poll the rollback report until the rollback is completed or failed."""
    deadline = time.monotonic() + timeout
    while True:
        report: dict[str, Any] = client.get(f"{path}/report")
        if report.get("status") in FINISHED or time.monotonic() >= deadline:
            return report
        time.sleep(poll)


@app.command("rollback")
def rollback_command(
    ctx: typer.Context,
    job_id: JobId,
    batch_id: BatchId,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    wait: Annotated[bool, typer.Option("--wait", help="Wait until the rollback finishes.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Undo batch BATCH_ID of job JOB_ID: delete what it created, restore what it overwrote.

    Shows the preview first. Items that cannot be reversed (an overwrite on a provider
    without versions, a sent notification) are listed and left as they are.
    """
    path = f"jobs/{job_id}/batches/{batch_id}/rollback"
    with api_session(ctx, as_json=as_json) as client:
        preview = client.get(path)
        if not as_json:
            typer.echo(format_preview(preview))
        if not yes:
            if as_json:
                typer.echo("Error: --json needs --yes (no interactive confirmation)", err=True)
                raise typer.Exit(code=int(ExitCode.USAGE))
            if not typer.confirm("Roll back this batch? This cannot be undone.", default=False):
                typer.echo("Rollback cancelled.")
                raise typer.Exit(code=int(ExitCode.OK))
        result = client.post(path, json={"confirm": True})
        if wait:
            result = wait_for_rollback(client, path)
    if as_json:
        echo_json({"preview": preview, "rollback": result})
    else:
        typer.echo(format_rollback(result))
    if wait and (result.get("status") != "completed" or result.get("failed")):
        raise typer.Exit(code=int(ExitCode.API_ERROR))
