"""Helm on kind smoke test (Req 27.2, 27.5, 27.9).

Uses the kind cluster named by ``$OCM_SMOKE_KIND_CLUSTER`` (CI creates it with
helm/kind-action), or creates ``ocm-smoke`` and deletes it afterwards. The backend image is
loaded into the cluster, and the chart is installed with one ``helm install`` into a fresh
namespace with ``worker.replicas=2``. The tests run in file order against that release.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from .helpers import (
    CHART_DIR,
    DEFAULT_KIND_CLUSTER,
    DOWNGRADE_ONE_REVISION,
    KIND_CLUSTER_ENV,
    READY_CHECKS,
    READYZ_IN_CONTAINER,
    SECRET_NAMES,
    diagnostics_on_failure,
    free_port,
    get_readyz,
    parse_readyz_output,
    run,
    skip_unless_tools,
    split_image,
    wait_for_readyz,
    wait_until,
)

pytestmark = [pytest.mark.smoke, skip_unless_tools("docker", "kind", "helm", "kubectl")]

RELEASE = "ocm"  # contains the chart name, so the resource prefix is "ocm"
WORKER_REPLICAS = 2
INSTALL_TIMEOUT = "15m"


@dataclass(frozen=True)
class Release:
    cluster: str
    namespace: str
    name: str = RELEASE

    @property
    def context(self) -> str:
        return f"kind-{self.cluster}"

    def selector(self, component: str) -> str:
        return f"app.kubernetes.io/instance={self.name},app.kubernetes.io/component={component}"

    def kubectl(
        self, *args: str, check: bool = True, timeout: float = 300.0
    ) -> subprocess.CompletedProcess[str]:
        return run(
            ["kubectl", "--context", self.context, "-n", self.namespace, *args],
            check=check,
            timeout=timeout,
        )

    def helm(self, *args: str, timeout: float = 1200.0) -> subprocess.CompletedProcess[str]:
        return run(
            ["helm", "--kube-context", self.context, "-n", self.namespace, *args],
            timeout=timeout,
        )

    def api_exec(self, *cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return self.kubectl(
            "exec", f"deploy/{self.name}-api", "-c", "api", "--", *cmd, check=check, timeout=180.0
        )

    def pods(self, component: str) -> list[dict[str, Any]]:
        """Pods of a component that are not being deleted (pod JSON holds no secret values)."""
        out = self.kubectl("get", "pods", "-l", self.selector(component), "-o", "json").stdout
        items: list[dict[str, Any]] = json.loads(out)["items"]
        return [pod for pod in items if not pod["metadata"].get("deletionTimestamp")]

    def diagnostics(self) -> str:
        parts = [
            self.kubectl("get", "all,pvc,jobs", "-o", "wide", check=False).stdout,
            self.kubectl("get", "events", "--sort-by=.lastTimestamp", check=False).stdout,
            self.kubectl(
                "logs",
                "-l",
                f"app.kubernetes.io/instance={self.name}",
                "--all-containers",
                "--prefix",
                "--tail",
                "200",
                check=False,
            ).stdout,
        ]
        return "\n--- kubectl\n".join(parts)


@contextmanager
def port_forward(release: Release, target: str, remote_port: int = 8000) -> Iterator[str]:
    """``kubectl port-forward`` in the background; yields the local base URL."""
    exe = shutil.which("kubectl")
    assert exe is not None
    port = free_port()
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [
            exe,
            "--context",
            release.context,
            "-n",
            release.namespace,
            "port-forward",
            target,
            f"{port}:{remote_port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        wait_until(
            lambda: proc.poll() is not None or get_readyz(base_url) is not None,
            timeout=60.0,
            what=f"port-forward to {target}",
        )
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"kubectl port-forward exited {proc.returncode}: {stderr}")
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture(scope="module")
def kind_cluster(smoke_image: str) -> Iterator[str]:
    cluster = os.environ.get(KIND_CLUSTER_ENV, "")
    created = False
    if not cluster:
        cluster = DEFAULT_KIND_CLUSTER
        if cluster not in run(["kind", "get", "clusters"]).stdout.split():
            run(["kind", "create", "cluster", "--name", cluster, "--wait", "180s"], timeout=900.0)
            created = True
    try:
        run(["kind", "load", "docker-image", smoke_image, "--name", cluster], timeout=900.0)
        yield cluster
    finally:
        if created:
            run(["kind", "delete", "cluster", "--name", cluster], check=False, timeout=300.0)


@pytest.fixture(scope="module")
def release(kind_cluster: str, smoke_image: str) -> Iterator[Release]:
    rel = Release(kind_cluster, f"ocm-smoke-{secrets.token_hex(3)}")
    repository, tag = split_image(smoke_image)
    try:
        with diagnostics_on_failure(rel.diagnostics):
            # The single install command of Req 27.2; the overrides only point the chart at
            # the locally loaded image and keep the volumes small.
            rel.helm(
                "install",
                rel.name,
                str(CHART_DIR),
                "--create-namespace",
                "--set",
                f"image.repository={repository}",
                "--set",
                f"image.tag={tag}",
                "--set",
                "image.pullPolicy=Never",
                "--set",
                # Only the backend image is loaded into kind.
                "frontend.enabled=false",
                "--set",
                f"worker.replicas={WORKER_REPLICAS}",
                "--set",
                "postgresql.storage=1Gi",
                "--set",
                "redis.storage=1Gi",
                "--set",
                "backup.storage=1Gi",
                "--wait",
                "--timeout",
                INSTALL_TIMEOUT,
            )
            for component in ("api", "worker", "beat"):
                rel.kubectl("rollout", "status", f"deploy/{rel.name}-{component}", "--timeout=5m")
        yield rel
    finally:
        run(
            ["helm", "--kube-context", rel.context, "-n", rel.namespace, "uninstall", rel.name],
            check=False,
            timeout=300.0,
        )
        run(
            ["kubectl", "--context", rel.context, "delete", "namespace", rel.namespace],
            check=False,
            timeout=300.0,
        )


def _api_readyz(release: Release) -> tuple[int, dict[str, Any]]:
    return parse_readyz_output(release.api_exec("python", "-c", READYZ_IN_CONTAINER).stdout)


def _ready_api_pod(release: Release) -> dict[str, Any]:
    def ready(pod: dict[str, Any]) -> bool:
        conditions = pod["status"].get("conditions") or []
        return any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)

    pods = [pod for pod in release.pods("api") if ready(pod)]
    assert len(pods) == 1, f"expected one ready api pod, found {len(pods)}"
    return pods[0]


def _assert_migrated_before_api_started(release: Release, pod: dict[str, Any]) -> None:
    status = pod["status"]
    (migrate,) = [s for s in status["initContainerStatuses"] if s["name"] == "migrate"]
    finished = migrate["state"]["terminated"]
    assert finished["exitCode"] == 0
    (api,) = [s for s in status["containerStatuses"] if s["name"] == "api"]
    started = api["state"]["running"]["startedAt"]
    assert datetime.fromisoformat(finished["finishedAt"]) <= datetime.fromisoformat(started)
    logs = release.kubectl("logs", pod["metadata"]["name"], "-c", "migrate").stdout
    assert "migration_complete" in logs or "migration_noop" in logs


def test_helm_install_reaches_ready_through_port_forward(release: Release) -> None:
    with diagnostics_on_failure(release.diagnostics):
        with port_forward(release, f"svc/{release.name}-api") as base_url:
            body = wait_for_readyz(base_url, 200, timeout=120.0)
        assert body["checks"] == READY_CHECKS
        release.api_exec("python", "-m", "ocm.migrate", "--check", "--wait", "30")


def test_helm_bootstrap_created_the_secret(release: Release) -> None:
    with diagnostics_on_failure(release.diagnostics):
        # Key names only; the values are never read into the test output.
        keys = release.kubectl(
            "get",
            "secret",
            f"{release.name}-secrets",
            "-o",
            'go-template={{range $k, $v := .data}}{{$k}}{{"\\n"}}{{end}}',
        ).stdout.split()
        assert set(SECRET_NAMES) <= set(keys)


def test_helm_runs_two_workers(release: Release) -> None:
    with diagnostics_on_failure(release.diagnostics):
        ready = release.kubectl(
            "get", "deploy", f"{release.name}-worker", "-o", "jsonpath={.status.readyReplicas}"
        ).stdout.strip()
        assert ready == str(WORKER_REPLICAS)
        assert len(release.pods("worker")) == WORKER_REPLICAS
        assert len(release.pods("beat")) == 1


def test_helm_api_container_starts_only_after_migrations(release: Release) -> None:
    with diagnostics_on_failure(release.diagnostics):
        _assert_migrated_before_api_started(release, _ready_api_pod(release))


def test_helm_api_is_not_ready_while_schema_is_behind(release: Release) -> None:
    with diagnostics_on_failure(release.diagnostics):
        old_pod = _ready_api_pod(release)["metadata"]["name"]
        release.api_exec("python", "-c", DOWNGRADE_ONE_REVISION)

        status, body = _api_readyz(release)
        assert status == 503
        assert body["checks"]["migrations"] == "pending"
        check = release.api_exec(
            "python", "-m", "ocm.migrate", "--check", "--wait", "30", check=False
        )
        assert check.returncode == 1
        # The readiness probe takes the pod out of the Service.
        release.kubectl("wait", f"pod/{old_pod}", "--for=condition=Ready=false", "--timeout=120s")

        # A new pod (as on an upgrade) runs the migrate init container, then becomes ready.
        release.kubectl("rollout", "restart", f"deploy/{release.name}-api")
        release.kubectl("rollout", "status", f"deploy/{release.name}-api", "--timeout=5m")
        new_pod = _ready_api_pod(release)
        assert new_pod["metadata"]["name"] != old_pod
        _assert_migrated_before_api_started(release, new_pod)
        logs = release.kubectl("logs", new_pod["metadata"]["name"], "-c", "migrate").stdout
        assert "migration_complete" in logs

        with port_forward(release, f"svc/{release.name}-api") as base_url:
            body = wait_for_readyz(base_url, 200, timeout=120.0)
        assert body["checks"] == READY_CHECKS
        release.api_exec("python", "-m", "ocm.migrate", "--check", "--wait", "30")
