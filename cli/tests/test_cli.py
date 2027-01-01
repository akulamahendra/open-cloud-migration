"""Scaffolding smoke tests for the `ocm` CLI."""

from __future__ import annotations

from typer.testing import CliRunner

from ocm_cli import __version__
from ocm_cli.main import app

runner = CliRunner()


def test_version_prints_package_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_help_names_the_ocm_command() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "version" in result.stdout
