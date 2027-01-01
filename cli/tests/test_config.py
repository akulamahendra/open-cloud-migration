"""Connection settings resolution and SSE parsing."""

# ruff: noqa: S105, S106 - fake tokens

from __future__ import annotations

from pathlib import Path

import pytest

from ocm_cli.client import ServerSentEvent, parse_sse
from ocm_cli.config import ConfigError, normalize_api_url, resolve, save_file

TOKEN = "ocm_pat_abc"


def test_flags_override_env_which_overrides_file(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    save_file(config, {"api_url": "https://file.example", "token": "ocm_pat_file"})
    env = {"OCM_CONFIG": str(config), "OCM_TOKEN": "ocm_pat_env"}

    from_file_and_env = resolve(env=env)
    assert from_file_and_env.api_url == "https://file.example/api/v1"
    assert from_file_and_env.token == "ocm_pat_env"

    flagged = resolve(api_url="https://flag.example", token="ocm_pat_flag", env=env)
    assert (flagged.api_url, flagged.token) == ("https://flag.example/api/v1", "ocm_pat_flag")
    assert "ocm_pat_flag" not in repr(flagged)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://ocm.example.com", "https://ocm.example.com/api/v1"),
        ("https://ocm.example.com/api/v1/", "https://ocm.example.com/api/v1"),
        ("https://h:8443/ocm", "https://h:8443/ocm/api/v1"),
        ("http://localhost:8000", "http://localhost:8000/api/v1"),
        ("http://127.0.0.1", "http://127.0.0.1/api/v1"),
    ],
)
def test_normalize_api_url(url: str, expected: str) -> None:
    assert normalize_api_url(url) == expected


@pytest.mark.parametrize(
    "url",
    ["ocm.example.com", "ftp://h", "http://ocm.example.com", "https://u:p@h", "https://h/?a=1"],
)
def test_normalize_api_url_rejects(url: str) -> None:
    with pytest.raises(ConfigError):
        normalize_api_url(url)


def test_missing_ca_bundle_and_bad_token_are_config_errors(tmp_path: Path) -> None:
    env = {"OCM_CONFIG": str(tmp_path / "none.json")}
    with pytest.raises(ConfigError, match="CA bundle"):
        resolve(api_url="https://h", token=TOKEN, ca_bundle=tmp_path / "missing.pem", env=env)
    with pytest.raises(ConfigError, match="whitespace"):
        resolve(api_url="https://h", token="ocm_pat_a b", env=env)


def test_parse_sse_handles_comments_multiline_data_and_default_event() -> None:
    lines = [": hi", "event: progress", 'data: {"a":', "data: 1}", "", "data: x", ""]
    assert list(parse_sse(lines)) == [
        ServerSentEvent("progress", '{"a":\n1}'),
        ServerSentEvent("message", "x"),
    ]
