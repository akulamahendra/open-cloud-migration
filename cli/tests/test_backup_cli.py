"""`ocm backup` delegates to the backend's `python -m ocm.backup` (Req 27.8)."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from ocm_cli import backup
from ocm_cli.main import app

runner = CliRunner()


def test_restore_asks_for_confirmation_then_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_main(args: list[str]) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(backup, "_backend_main", lambda: fake_main)

    declined = runner.invoke(app, ["backup", "restore", "20260101T030000Z-abcdef"], input="n\n")
    assert declined.exit_code == 1 and calls == []

    result = runner.invoke(app, ["backup", "restore", "20260101T030000Z-abcdef", "--yes"])
    assert result.exit_code == 0
    assert calls == [["restore", "20260101T030000Z-abcdef", "--yes"]]


def test_failure_exit_code_is_propagated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "_backend_main", lambda: lambda args: 1)
    assert runner.invoke(app, ["backup", "list"]).exit_code == 1


def test_without_backend_prints_the_container_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "_backend_main", lambda: None)
    result = runner.invoke(app, ["backup", "restore", "20260101T030000Z-abcdef", "-y"])
    assert result.exit_code == 2
    assert (
        "docker compose exec beat python -m ocm.backup restore 20260101T030000Z-abcdef --yes"
        in result.output
    )
