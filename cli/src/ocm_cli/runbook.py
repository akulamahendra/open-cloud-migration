"""``ocm runbook validate|diff|apply|export|list|builtin``: Runbooks (Req 22.3-22.6, 22.8).

A Runbook is YAML (``apiVersion: ocm/v1``, ``kind: Runbook``) that names connectors and
secrets by name only. ``validate`` prints each problem with its YAML path and line.
``apply`` shows the diff between the Runbook and the Platform state, asks for confirmation,
and imports it: the server stores it and creates a Migration_Plan that waits for a
Plan_Approval (``--approve`` approves and applies it too, with an Administrator token).
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Annotated, Any

import typer

from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json, fail
from ocm_cli.plans import format_plan, read_source

__all__ = ["app", "format_operations", "format_problems"]

app = typer.Typer(name="runbook", help="Validate, diff, apply and export Runbooks (YAML).")

RunbookFile = Annotated[
    str, typer.Argument(help="Runbook file (YAML), or - for standard input.", metavar="FILE")
]


@app.callback()
def runbook() -> None:
    """Validate, diff, apply and export Runbooks (YAML)."""


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def format_operations(operations: list[dict[str, Any]]) -> str:
    lines = []
    for op in operations:
        if op.get("op") == "add":
            lines.append(f"+ {op.get('path')}: {_short(op.get('value'))}")
        elif op.get("op") == "remove":
            lines.append(f"- {op.get('path')}: {_short(op.get('before'))}")
        else:
            lines.append(
                f"~ {op.get('path')}: {_short(op.get('before'))} -> {_short(op.get('value'))}"
            )
    return "\n".join(lines) if lines else "No changes."


def format_problems(errors: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"  {e.get('path')}"
        + (f" (line {e['line']})" if e.get("line") else "")
        + f": {e.get('message')}"
        for e in errors
    )


@app.command("validate")
def validate_command(ctx: typer.Context, file: RunbookFile, as_json: JsonOption = False) -> None:
    """Check FILE against the Runbook schema and the Platform's connectors."""
    text = read_source(file, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        result: dict[str, Any] = client.post("runbooks/validate", json={"yaml": text})
    if as_json:
        echo_json(result)
    elif result.get("valid"):
        typer.echo(
            f"Valid Runbook {result.get('name')}: {len(result.get('actions') or [])} actions"
        )
    else:
        typer.echo("Invalid Runbook:")
        typer.echo(format_problems(result.get("errors") or []))
    if not result.get("valid"):
        raise typer.Exit(code=int(ExitCode.API_ERROR))


@app.command("diff")
def diff_command(ctx: typer.Context, file: RunbookFile, as_json: JsonOption = False) -> None:
    """Show what FILE changes compared with the Platform state."""
    text = read_source(file, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        result: dict[str, Any] = client.post("runbooks/diff", json={"yaml": text})
    if as_json:
        echo_json(result)
        return
    base = result.get("from_version")
    typer.echo(
        f"Runbook {result.get('name')}: "
        + (f"changes from version {base}" if base else "new (nothing stored yet)")
    )
    typer.echo(format_operations(result.get("operations") or []))


@app.command("apply")
def apply_command(
    ctx: typer.Context,
    file: RunbookFile,
    approve: Annotated[
        bool,
        typer.Option("--approve", help="Approve and apply the plan (Administrator token)."),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Show the diff, then import FILE as a Migration_Plan awaiting approval."""
    text = read_source(file, as_json=as_json)
    if as_json and not yes:
        fail("--json needs --yes (no interactive confirmation)", ExitCode.USAGE, as_json=True)
    with api_session(ctx, as_json=as_json) as client:
        diff: dict[str, Any] = client.post("runbooks/diff", json={"yaml": text})
        if not as_json:
            typer.echo(format_operations(diff.get("operations") or []))
        if not yes and not typer.confirm("Apply this Runbook?", default=False):
            typer.echo("Apply cancelled.")
            raise typer.Exit(code=int(ExitCode.OK))
        imported: dict[str, Any] = client.post("runbooks", json={"yaml": text})
        plan = imported["plan"]
        applied = None
        if approve:
            client.post(f"plans/{plan['id']}/approve", json={"plan_hash": plan["plan_hash"]})
            applied = client.post(f"plans/{plan['id']}/apply")
    if as_json:
        echo_json({**imported, "applied": applied})
        return
    runbook_row = imported["runbook"]
    typer.echo(f"Stored Runbook {runbook_row['name']} version {runbook_row['version']}.")
    if applied is not None:
        typer.echo(format_plan(applied["plan"]))
    else:
        typer.echo(format_plan(plan))
        typer.echo(f"Approve it, then run: ocm plan apply {plan['id']}")


@app.command("export")
def export_command(
    ctx: typer.Context,
    plan_id: Annotated[uuid.UUID, typer.Argument(help="Plan id.", metavar="PLAN_ID")],
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write the YAML to this file.")
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Export PLAN_ID as Runbook YAML."""
    with api_session(ctx, as_json=as_json) as client:
        result: dict[str, Any] = client.get(f"plans/{plan_id}/runbook")
    if as_json:
        echo_json(result)
    elif output is not None:
        output.write_text(result["yaml"], encoding="utf-8")
        typer.echo(f"Wrote {output}")
    else:
        typer.echo(result["yaml"], nl=False)


@app.command("list")
def list_command(ctx: typer.Context, as_json: JsonOption = False) -> None:
    """List the stored Runbook versions."""
    with api_session(ctx, as_json=as_json) as client:
        page: dict[str, Any] = client.get("runbooks?limit=200")
    if as_json:
        echo_json(page)
        return
    for row in page.get("items") or []:
        typer.echo(f"{row['name']}  v{row['version']}  {row['source']}  {row['id']}")


@app.command("builtin")
def builtin_command(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Argument(help="Print this built-in Runbook.")] = None,
    as_json: JsonOption = False,
) -> None:
    """List the built-in Runbooks, or print one as YAML."""
    with api_session(ctx, as_json=as_json) as client:
        builtin: list[dict[str, Any]] = client.get("runbooks/builtin")
    if name is not None:
        match = next((b for b in builtin if b["name"] == name), None)
        if match is None:
            fail(f"no built-in Runbook named {name}", ExitCode.USAGE, as_json=as_json)
        if as_json:
            echo_json(match)
        else:
            typer.echo(match["yaml"], nl=False)
        return
    if as_json:
        echo_json(builtin)
        return
    for b in builtin:
        typer.echo(f"{b['name']}  {b.get('description') or ''}".rstrip())
