"""docker compose smoke test (Req 27.1, 27.5, 27.9).

One compose project (random name, free host port) is brought up for the module with
``docker compose up -d`` and torn down with ``docker compose down -v``. The tests run in
file order against it: ready, bootstrap secrets, migrations before ready, worker scaling.
"""

from __future__ import annotations

import secrets
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from ocm.config import DEFAULT_SECRETS_DIR

from .helpers import (
    COMPOSE_FILE,
    DOWNGRADE_ONE_REVISION,
    READY_CHECKS,
    SECRET_NAMES,
    diagnostics_on_failure,
    free_port,
    get_readyz,
    parse_ps_json,
    run,
    skip_unless_tools,
    wait_for_readyz,
    wait_until,
)

pytestmark = [pytest.mark.smoke, skip_unless_tools("docker")]

READY_TIMEOUT = 420.0


@dataclass(frozen=True)
class Compose:
    project: str
    port: int
    image: str

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def run(
        self, *args: str, check: bool = True, timeout: float = 600.0
    ) -> subprocess.CompletedProcess[str]:
        return run(
            ["docker", "compose", "-p", self.project, "-f", str(COMPOSE_FILE), *args],
            cwd=COMPOSE_FILE.parent,
            env={"OCM_IMAGE": self.image, "OCM_HTTP_PORT": str(self.port)},
            check=check,
            timeout=timeout,
        )

    def exec(self, service: str, *cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return self.run("exec", "-T", service, *cmd, check=check, timeout=180.0)

    def ps(self, service: str) -> list[dict[str, object]]:
        return parse_ps_json(self.run("ps", "-a", "--format", "json", service).stdout)

    def diagnostics(self) -> str:
        ps = self.run("ps", "-a", check=False).stdout
        logs = self.run("logs", "--no-color", "--tail", "200", check=False).stdout
        return f"--- docker compose ps -a\n{ps}\n--- docker compose logs\n{logs}"


@pytest.fixture(scope="module")
def compose(smoke_image: str) -> Iterator[Compose]:
    stack = Compose(f"ocm-smoke-{secrets.token_hex(3)}", free_port(), smoke_image)
    try:
        with diagnostics_on_failure(stack.diagnostics):
            stack.run("up", "-d", "--no-build", timeout=900.0)  # Req 27.1
            wait_for_readyz(stack.base_url, 200, timeout=READY_TIMEOUT)
        yield stack
    finally:
        stack.run("down", "--volumes", "--remove-orphans", check=False, timeout=300.0)


def test_compose_up_reaches_ready_with_schema_at_head(compose: Compose) -> None:
    with diagnostics_on_failure(compose.diagnostics):
        body = wait_for_readyz(compose.base_url, 200, timeout=60.0)
        assert body["checks"] == READY_CHECKS
        check = compose.exec("api", "python", "-m", "ocm.migrate", "--check", "--wait", "30")
        assert check.returncode == 0


def test_compose_bootstrap_generated_the_secrets(compose: Compose) -> None:
    with diagnostics_on_failure(compose.diagnostics):
        (bootstrap,) = compose.ps("bootstrap")
        assert bootstrap["State"] == "exited"
        assert bootstrap["ExitCode"] == 0
        for name in SECRET_NAMES:
            # `test -s`: the file exists and is not empty; its value is never printed.
            probe = compose.exec("api", "test", "-s", f"{DEFAULT_SECRETS_DIR}/{name}", check=False)
            assert probe.returncode == 0, f"secret file {name} is missing or empty"


def test_compose_readyz_is_503_while_schema_is_behind_until_restart_migrates(
    compose: Compose,
) -> None:
    with diagnostics_on_failure(compose.diagnostics):
        compose.exec("api", "python", "-c", DOWNGRADE_ONE_REVISION)

        body = wait_for_readyz(compose.base_url, 503, timeout=30.0)
        assert body["checks"]["migrations"] == "pending"
        assert body["checks"]["database"] == "ok"
        check = compose.exec(
            "api", "python", "-m", "ocm.migrate", "--check", "--wait", "30", check=False
        )
        assert check.returncode == 1

        # A restarted api applies the pending migration before uvicorn starts (Req 27.5).
        compose.run("restart", "api")
        body = wait_for_readyz(compose.base_url, 200, timeout=READY_TIMEOUT)
        assert body["checks"] == READY_CHECKS
        compose.exec("api", "python", "-m", "ocm.migrate", "--check", "--wait", "30")


def test_compose_scales_workers_independently(compose: Compose) -> None:
    with diagnostics_on_failure(compose.diagnostics):
        compose.run("up", "-d", "--no-build", "--scale", "worker=2")

        def two_running() -> bool:
            return sum(c.get("State") == "running" for c in compose.ps("worker")) == 2

        wait_until(two_running, timeout=180.0, what="2 running worker containers")
        assert sum(c.get("State") == "running" for c in compose.ps("api")) == 1
        assert get_readyz(compose.base_url) is not None
        wait_for_readyz(compose.base_url, 200, timeout=60.0)
