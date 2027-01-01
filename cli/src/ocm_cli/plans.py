"""``ocm plan create|validate|diff|apply``: Migration_Plans (Req 20.2, 21.7, 21.8, 22.2).

A plan file is JSON or YAML: ``{"name": ..., "actions": [...]}`` or a bare list of actions
(``-`` reads standard input). A Runbook (``apiVersion: ocm/v1``, ``kind: Runbook``) is accepted
too: ``create`` imports it (the server stores it and creates its plan) and ``validate`` checks
it against the Runbook schema; see also ``ocm runbook``. ``validate`` prints each problem
with its path and exits 1 when there is one. ``diff`` compares a stored plan with its previous
version, another version (``--against``) or a plan file (``--file``). ``apply`` shows the plan
and its hash, asks for confirmation, optionally approves it (``--approve``, Administrator tokens
only; the approval names the hash shown) and applies it. The server refuses to apply a plan
without an approval of its current hash.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from ocm_cli.client import ApiClient
from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json, fail

__all__ = [
    "app",
    "diff_actions",
    "format_diff",
    "format_plan",
    "is_runbook",
    "load_plan_file",
    "read_source",
]

app = typer.Typer(name="plan", help="Create, validate, diff and apply migration plans.")

PlanId = Annotated[uuid.UUID, typer.Argument(help="Plan id.", metavar="PLAN_ID")]
PlanFile = Annotated[
    str,
    typer.Argument(help="Plan file (JSON or YAML), or - for standard input.", metavar="FILE"),
]


@app.callback()
def plan() -> None:
    """Create, validate, diff and apply migration plans."""


def read_source(source: str, *, as_json: bool = False) -> str:
    """The text of a file, or of standard input for ``-`` (exit code 2 when unreadable)."""
    try:
        return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except OSError as exc:
        fail(f"cannot read {source}: {exc.strerror}", ExitCode.USAGE, as_json=as_json)


def is_runbook(data: Any) -> bool:
    return isinstance(data, dict) and data.get("kind") == "Runbook" and "apiVersion" in data


def _parse(source: str, text: str, *, as_json: bool) -> Any:
    yaml_file = source.lower().endswith((".yaml", ".yml"))
    if not yaml_file:
        try:
            return json.loads(text)
        except ValueError as exc:
            if source != "-":
                fail(f"{source} is not valid JSON: {exc}", ExitCode.USAGE, as_json=as_json)
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        fail(f"{source} is not valid JSON or YAML: {exc}", ExitCode.USAGE, as_json=as_json)


def load_plan_file(source: str, *, as_json: bool = False) -> dict[str, Any]:
    """``{"name", "actions", ...}`` from a plan file (exit code 2 when unreadable).

    A Runbook comes back as ``{"runbook": <YAML text>, "name": ...}``.
    """
    text = read_source(source, as_json=as_json)
    data = _parse(source, text, as_json=as_json)
    if is_runbook(data):
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        return {"runbook": text, "name": str(metadata.get("name") or "runbook"), "actions": []}
    if isinstance(data, list):
        data = {"actions": data}
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        fail(f"{source} must hold a list of actions", ExitCode.USAGE, as_json=as_json)
    if "name" not in data:
        data["name"] = "plan" if source == "-" else Path(source).stem
    return data


def format_plan(p: dict[str, Any]) -> str:
    lines = [
        f"Plan:     {p.get('id')} (version {p.get('version')}, {p.get('status')})",
        f"Name:     {p.get('name')}",
        f"Hash:     {p.get('plan_hash')}",
        f"Approved: {'yes' if p.get('approved') else 'no'}",
        f"Actions:  {len(p.get('actions') or [])} "
        f"({p.get('destructive_actions', 0)} destructive, "
        f"{p.get('ai_proposed_actions', 0)} AI-proposed)",
    ]
    for action in p.get("actions") or []:
        target = action.get("job") or action.get("ref") or ""
        flags = " [destructive]" if action.get("type") == "database_overwrite" else ""
        flags += " [AI]" if action.get("ai_proposed") else ""
        lines.append(f"  {action.get('id')}: {action.get('type')} {target}{flags}")
    return "\n".join(lines)


def diff_actions(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, Any]:
    """Added, removed and changed actions by id (the server's rule, for local files)."""
    old = {str(a.get("id")): a for a in before}
    new = {str(a.get("id")): a for a in after}
    return {
        "added": [a for k, a in new.items() if k not in old],
        "removed": [a for k, a in old.items() if k not in new],
        "changed": [
            {"id": k, "before": old[k], "after": a}
            for k, a in new.items()
            if k in old and json.dumps(old[k], sort_keys=True) != json.dumps(a, sort_keys=True)
        ],
    }


def format_diff(d: dict[str, Any]) -> str:
    lines = []
    for action in d.get("added") or []:
        lines.append(f"+ {action.get('id')}: {action.get('type')}")
    for action in d.get("removed") or []:
        lines.append(f"- {action.get('id')}: {action.get('type')}")
    for change in d.get("changed") or []:
        before, after = change.get("before") or {}, change.get("after") or {}
        fields = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        lines.append(f"~ {change.get('id')}: {', '.join(fields)}")
    return "\n".join(lines) if lines else "No changes."


def _validate(client: ApiClient, actions: list[Any]) -> dict[str, Any]:
    result: dict[str, Any] = client.post("plans/validate", json={"actions": actions})
    return result


@app.command("create")
def create_command(
    ctx: typer.Context,
    file: PlanFile,
    name: Annotated[str | None, typer.Option("--name", help="Plan name.")] = None,
    as_json: JsonOption = False,
) -> None:
    """Store the plan in FILE for review and approval."""
    data = load_plan_file(file, as_json=as_json)
    if "runbook" in data:
        if name is not None:
            fail("--name does not apply to a Runbook (set metadata.name)", ExitCode.USAGE,
                 as_json=as_json)  # fmt: skip
        with api_session(ctx, as_json=as_json) as client:
            created = client.post("runbooks", json={"yaml": data["runbook"]})["plan"]
        if as_json:
            echo_json(created)
        else:
            typer.echo(format_plan(created))
        return
    body = {"name": name or data["name"], "actions": data["actions"]}
    for key in ("origin", "source_ref"):
        if key in data:
            body[key] = data[key]
    with api_session(ctx, as_json=as_json) as client:
        created = client.post("plans", json=body)
    if as_json:
        echo_json(created)
    else:
        typer.echo(format_plan(created))


@app.command("validate")
def validate_command(ctx: typer.Context, file: PlanFile, as_json: JsonOption = False) -> None:
    """Check FILE against the schema and the Platform's jobs and connectors."""
    data = load_plan_file(file, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        if "runbook" in data:
            result = client.post("runbooks/validate", json={"yaml": data["runbook"]})
        else:
            result = _validate(client, data["actions"])
    if as_json:
        echo_json(result)
    elif result.get("valid") and "runbook" in data:
        actions = len(result.get("actions") or [])
        typer.echo(f"Valid Runbook {result.get('name')}: {actions} actions")
    elif result.get("valid"):
        typer.echo(
            f"Valid: {len(result.get('actions') or [])} actions, hash {result.get('plan_hash')}"
        )
    else:
        typer.echo("Invalid plan:")
        for error in result.get("errors") or []:
            typer.echo(f"  {error.get('path')}: {error.get('message')}")
    if not result.get("valid"):
        raise typer.Exit(code=int(ExitCode.API_ERROR))


@app.command("diff")
def diff_command(
    ctx: typer.Context,
    plan_id: PlanId,
    against: Annotated[
        uuid.UUID | None, typer.Option("--against", help="Compare with this plan version.")
    ] = None,
    file: Annotated[
        str | None, typer.Option("--file", help="Compare with the actions in this plan file.")
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Show what changes from the previous version (or --against, or --file) to PLAN_ID."""
    if against is not None and file is not None:
        fail("use either --against or --file", ExitCode.USAGE, as_json=as_json)
    data = load_plan_file(file, as_json=as_json) if file is not None else None
    if data is not None and "runbook" in data:
        fail(f"{file} is a Runbook: use `ocm runbook diff`", ExitCode.USAGE, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        if data is None:
            query = f"?against={against}" if against is not None else ""
            diff: dict[str, Any] = client.get(f"plans/{plan_id}/diff{query}")
        else:
            stored = client.get(f"plans/{plan_id}")
            checked = _validate(client, data["actions"])
            if not checked.get("valid"):
                for error in checked.get("errors") or []:
                    typer.echo(f"  {error.get('path')}: {error.get('message')}", err=True)
                fail(f"{file} is not a valid plan", ExitCode.API_ERROR, as_json=as_json)
            diff = diff_actions(stored.get("actions") or [], checked.get("actions") or [])
    if as_json:
        echo_json(diff)
    else:
        typer.echo(format_diff(diff))


@app.command("apply")
def apply_command(
    ctx: typer.Context,
    plan_id: PlanId,
    approve: Annotated[
        bool, typer.Option("--approve", help="Approve the plan first (Administrator token).")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Apply PLAN_ID: create its jobs, Batches, mappings and schedules.

    The plan must have an approval of its current hash; --approve records one for the
    hash shown before applying.
    """
    with api_session(ctx, as_json=as_json) as client:
        current = client.get(f"plans/{plan_id}")
        if not as_json:
            typer.echo(format_plan(current))
        if not yes:
            if as_json:
                fail(
                    "--json needs --yes (no interactive confirmation)", ExitCode.USAGE, as_json=True
                )
            if not typer.confirm("Apply this plan?", default=False):
                typer.echo("Apply cancelled.")
                raise typer.Exit(code=int(ExitCode.OK))
        if approve and not current.get("approved"):
            client.post(f"plans/{plan_id}/approve", json={"plan_hash": current.get("plan_hash")})
        result = client.post(f"plans/{plan_id}/apply")
    if as_json:
        echo_json(result)
        return
    jobs = result.get("jobs") or {}
    typer.echo(
        f"Applied plan {plan_id} version {result['plan'].get('version')}: "
        f"{len(jobs)} jobs, {len(result.get('batches') or [])} batches, "
        f"{len(result.get('schedules') or [])} schedules, {result.get('mappings', 0)} mappings"
    )
    for ref, job_id in sorted(jobs.items()):
        typer.echo(f"  job {ref}: {job_id}")
