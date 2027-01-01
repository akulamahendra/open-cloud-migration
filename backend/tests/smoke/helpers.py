"""Helpers for the deployment smoke tests (task 6.6; Req 27.1, 27.2, 27.5).

The smoke tests drive real ``docker compose``, ``kind``, ``helm`` and ``kubectl`` binaries.
They are marked ``smoke``, deselected by default (``addopts`` has ``-m 'not smoke'``), run
with ``pytest -m smoke``, and skip when a required binary is not on PATH.

Commands never print secret values: Secrets are read as key names only, and the test
output contains only command output that the Platform already keeps free of secrets.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import httpx
import pytest

from ocm.bootstrap import DEFAULT_SECRET_SPECS

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
BACKEND_DIR: Final = REPO_ROOT / "backend"
SDK_DIR: Final = REPO_ROOT / "sdk"  # build context `sdk` of the backend image
COMPOSE_FILE: Final = REPO_ROOT / "deploy" / "compose" / "compose.yaml"
CHART_DIR: Final = REPO_ROOT / "deploy" / "helm" / "ocm"

# Prebuilt image to use (CI builds it once); otherwise the session builds DEFAULT_IMAGE.
IMAGE_ENV: Final = "OCM_SMOKE_IMAGE"
DEFAULT_IMAGE: Final = "ocm-backend:smoke"
# Existing kind cluster to use (helm/kind-action creates one); otherwise one is created.
KIND_CLUSTER_ENV: Final = "OCM_SMOKE_KIND_CLUSTER"
DEFAULT_KIND_CLUSTER: Final = "ocm-smoke"

SECRET_NAMES: Final = tuple(spec.name for spec in DEFAULT_SECRET_SPECS)
READY_CHECKS: Final = {"database": "ok", "migrations": "ok", "redis": "ok"}

# Run inside an app container: move the schema one revision behind head.
DOWNGRADE_ONE_REVISION: Final = (
    "from alembic import command; from ocm.migrate import alembic_config; "
    "command.downgrade(alembic_config(), '-1')"
)
# Run inside the API container: print the /readyz status code, then the body.
READYZ_IN_CONTAINER: Final = (
    "import httpx; r = httpx.get('http://127.0.0.1:8000/readyz', timeout=5); "
    "print(r.status_code); print(r.text)"
)

Readyz = tuple[int, dict[str, Any]]


def missing_tools(*names: str) -> list[str]:
    return [name for name in names if shutil.which(name) is None]


def skip_unless_tools(*names: str) -> pytest.MarkDecorator:
    missing = missing_tools(*names)
    return pytest.mark.skipif(bool(missing), reason=f"not on PATH: {', '.join(missing)}")


def run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 300.0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell; on failure raise with the tail of its output."""
    exe = shutil.which(args[0])
    if exe is None:
        raise AssertionError(f"{args[0]} is not on PATH")
    full_env = None if env is None else {**os.environ, **env}
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [exe, *args[1:]],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"`{' '.join(args)}` exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def wait_until(
    probe: Callable[[], bool], *, timeout: float, what: str, interval: float = 2.0
) -> None:
    deadline = time.monotonic() + timeout
    while not probe():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def get_readyz(base_url: str) -> Readyz | None:
    """``(status, body)`` of GET /readyz, or None when nothing answers."""
    try:
        resp = httpx.get(f"{base_url}/readyz", timeout=5.0)
    except httpx.HTTPError:
        return None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return resp.status_code, body if isinstance(body, dict) else {}


def wait_for_readyz(base_url: str, status: int, *, timeout: float) -> dict[str, Any]:
    """Poll /readyz until it returns ``status``; return that response body."""
    last: list[Readyz | None] = [None]

    def probe() -> bool:
        last[0] = get_readyz(base_url)
        return last[0] is not None and last[0][0] == status

    try:
        wait_until(probe, timeout=timeout, what=f"/readyz {status} at {base_url}")
    except AssertionError as exc:
        raise AssertionError(f"{exc}; last response: {last[0]}") from None
    result = last[0]
    assert result is not None
    return result[1]


def parse_readyz_output(stdout: str) -> Readyz:
    """Parse READYZ_IN_CONTAINER output."""
    status, _, body = stdout.strip().partition("\n")
    return int(status), json.loads(body)


def parse_ps_json(text: str) -> list[dict[str, Any]]:
    """``docker compose ps --format json`` prints an array (older) or one object per line."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        items = json.loads(text)
    else:
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    return [item for item in items if isinstance(item, dict)]


def split_image(image: str) -> tuple[str, str]:
    """``repo[:tag]`` to ``(repo, tag)``; a registry port is not mistaken for a tag."""
    name, sep, tag = image.rpartition(":")
    if not sep or "/" in tag:
        return image, "latest"
    return name, tag


@contextmanager
def diagnostics_on_failure(collect: Callable[[], str]) -> Iterator[None]:
    """On an exception, print ``collect()`` (shown in the pytest report), then re-raise."""
    try:
        yield
    except Exception:
        try:
            print(collect())
        except Exception as exc:  # diagnostics must not hide the original failure
            print(f"collecting diagnostics failed: {exc!r}")
        raise
