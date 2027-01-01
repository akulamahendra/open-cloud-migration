"""``ocm backup``: list and restore encrypted database backups (Req 27.8).

Restore runs locally, not through the REST API. It needs the backup volume, the
PostgreSQL client tools, the KEK, and database owner access, and it replaces the
database the API is serving from, so it is an operator action inside the deployment
rather than an HTTP endpoint (which would also give any leaked Admin token a way to
overwrite the database). When the ``ocm`` backend package is installed, as in the
backend image, these commands call ``python -m ocm.backup`` in-process. Elsewhere they
print the single command to run in the ``beat`` container.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Callable
from typing import Annotated, cast

import typer

app = typer.Typer(name="backup", help="List and restore encrypted database backups.")

_EXEC_HINT = (
    "The backup tools run where the backups are stored, in the beat container:\n"
    "  docker compose exec beat python -m ocm.backup {args}\n"
    "  kubectl exec deploy/ocm-beat -- python -m ocm.backup {args}"
)


def _backend_main() -> Callable[[list[str]], int] | None:
    """``ocm.backup.__main__.main`` when the backend package is installed, else None."""
    try:
        if importlib.util.find_spec("ocm.backup") is None:
            return None
    except ModuleNotFoundError:  # no top-level `ocm` package
        return None
    module = importlib.import_module("ocm.backup.__main__")
    return cast(Callable[[list[str]], int], module.main)


def _run(args: list[str]) -> None:
    backend = _backend_main()
    if backend is None:
        typer.echo(_EXEC_HINT.format(args=" ".join(args)), err=True)
        raise typer.Exit(code=2)
    code = backend(args)
    if code:
        raise typer.Exit(code=code)


@app.command("list")
def list_command(
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """List backups, newest first."""
    _run(["list", "--json"] if as_json else ["list"])


@app.command("restore")
def restore_command(
    backup_id: Annotated[str, typer.Argument(help="Backup id shown by `ocm backup list`.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
) -> None:
    """Replace the database contents with backup BACKUP_ID in one transaction.

    Stop the api and worker services first; start them again afterwards so pending
    migrations are applied.
    """
    if not yes:
        typer.confirm(
            f"Restore backup {backup_id}? This overwrites the current database.", abort=True
        )
    _run(["restore", backup_id, "--yes"])
