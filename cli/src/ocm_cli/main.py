"""Typer entry point for the `ocm` command.

``job``, ``batch``, ``report`` and ``audit`` call the REST API with an API token; ``backup`` runs
inside the deployment; ``config`` manages the saved connection settings; ``plan`` creates,
validates, diffs and applies Migration_Plans; ``runbook`` validates, diffs, applies and exports
Runbooks (YAML).

Exit codes: 0 success, 1 API or network error, 2 usage or configuration error,
3 authentication or authorization error.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from ocm_cli import __version__
from ocm_cli.audit import app as audit_app
from ocm_cli.backup import app as backup_app
from ocm_cli.batch import app as batch_app
from ocm_cli.common import ConnectionOptions
from ocm_cli.config_cmd import app as config_app
from ocm_cli.jobs import app as job_app
from ocm_cli.plans import app as plan_app
from ocm_cli.report import app as report_app
from ocm_cli.runbook import app as runbook_app

app = typer.Typer(
    name="ocm",
    help="Open Cloud Migration command-line client.",
    no_args_is_help=True,
)
app.add_typer(job_app)
app.add_typer(plan_app)
app.add_typer(runbook_app)
app.add_typer(batch_app)
app.add_typer(report_app)
app.add_typer(audit_app)
app.add_typer(backup_app)
app.add_typer(config_app)


@app.callback()
def main(
    ctx: typer.Context,
    api_url: Annotated[
        str | None,
        typer.Option(
            "--api-url",
            help="Platform URL, e.g. https://ocm.example.com. Default: OCM_API_URL, then the "
            "config file.",
        ),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option(
            "--token",
            help="API token (ocm_pat_...). Default: OCM_TOKEN, then the config file. Prefer "
            "those: other local users can see command-line flags.",
            show_default=False,
        ),
    ] = None,
    ca_bundle: Annotated[
        Path | None,
        typer.Option(
            "--ca-bundle",
            help="PEM file of CA certificates to trust. Default: OCM_CA_BUNDLE, then the "
            "config file, then the system trust store.",
        ),
    ] = None,
) -> None:
    """Operate an Open Cloud Migration Platform through its REST API."""
    ctx.obj = ConnectionOptions(api_url=api_url, token=token, ca_bundle=ca_bundle)


@app.command()
def version() -> None:
    """Print the CLI version."""
    typer.echo(__version__)


if __name__ == "__main__":
    app()
