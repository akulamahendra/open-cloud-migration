"""Unit tests for the smoke-test helpers; these run without Docker, Helm, or kind."""

from __future__ import annotations

import pytest

from .helpers import (
    SECRET_NAMES,
    missing_tools,
    parse_ps_json,
    parse_readyz_output,
    split_image,
)


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("ocm-backend:smoke", ("ocm-backend", "smoke")),
        ("ocm-backend", ("ocm-backend", "latest")),
        ("localhost:5000/ocm-backend", ("localhost:5000/ocm-backend", "latest")),
        ("localhost:5000/ocm-backend:0.1.0", ("localhost:5000/ocm-backend", "0.1.0")),
    ],
)
def test_split_image(image: str, expected: tuple[str, str]) -> None:
    assert split_image(image) == expected


def test_parse_ps_json_accepts_array_and_lines() -> None:
    assert parse_ps_json("") == []
    assert parse_ps_json('[{"State": "running"}]') == [{"State": "running"}]
    assert parse_ps_json('{"State": "running"}\n{"State": "exited"}\n') == [
        {"State": "running"},
        {"State": "exited"},
    ]


def test_parse_readyz_output() -> None:
    status, body = parse_readyz_output('503\n{"status": "not_ready", "checks": {}}\n')
    assert status == 503
    assert body["status"] == "not_ready"


def test_missing_tools_reports_only_absent_binaries() -> None:
    assert missing_tools("ocm-no-such-binary-for-smoke") == ["ocm-no-such-binary-for-smoke"]
    assert missing_tools() == []


def test_secret_names_match_the_bootstrap_catalogue() -> None:
    assert set(SECRET_NAMES) == {
        "credential_kek",
        "session_secret",
        "postgres_password",
        "redis_password",
        "setup_token",
    }
