"""Static checks of the compose file and Helm chart (Req 27.1, 27.2, 27.5, 27.9).

Docker and Helm are not needed: compose.yaml and values.yaml are parsed as YAML, and each
Helm template is parsed after its template actions are stripped. Rendering and installing
on kind is covered by the deployment smoke tests (task 6.6).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
COMPOSE = DEPLOY / "compose" / "compose.yaml"
CHART = DEPLOY / "helm" / "ocm"

pytestmark = pytest.mark.skipif(not DEPLOY.is_dir(), reason="deploy/ is not in this checkout")

_ACTION = re.compile(r"\{\{-?.*?-?\}\}")
_ACTION_ONLY_LINE = re.compile(r"^\s*(\{\{-?.*?-?\}\}\s*)+$")


def _compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _strip_template(text: str) -> str:
    """Drop lines that are only template actions; replace inline actions with a scalar."""
    lines = [line for line in text.splitlines() if not _ACTION_ONLY_LINE.match(line)]
    return "\n".join(_ACTION.sub("X", line) for line in lines)


def _templates() -> list[Path]:
    return sorted((CHART / "templates").glob("*.yaml"))


def _documents(path: Path) -> list[dict[str, Any]]:
    docs = list(yaml.safe_load_all(_strip_template(path.read_text(encoding="utf-8"))))
    return [doc for doc in docs if doc]


def test_compose_defines_the_seven_services() -> None:
    assert set(_compose()["services"]) == {
        "frontend",
        "api",
        "worker",
        "beat",
        "postgres",
        "redis",
        "bootstrap",
    }
    web = _compose()["services"]["frontend"]
    assert web["depends_on"]["api"]["condition"] == "service_healthy"
    assert web["build"] == "../../frontend"


def test_compose_bootstrap_runs_first_and_api_waits_for_its_dependencies() -> None:
    services = _compose()["services"]
    assert services["bootstrap"]["command"] == ["python", "-m", "ocm.bootstrap"]
    for name in ("postgres", "redis", "api"):
        assert services[name]["depends_on"]["bootstrap"] == {
            "condition": "service_completed_successfully"
        }
    api_deps = services["api"]["depends_on"]
    assert api_deps["postgres"]["condition"] == "service_healthy"
    assert api_deps["redis"]["condition"] == "service_healthy"
    for name in ("worker", "beat"):
        assert services[name]["depends_on"] == {"api": {"condition": "service_healthy"}}


def test_compose_api_migrates_before_serving_and_is_ready_on_readyz() -> None:
    api = _compose()["services"]["api"]
    script = api["command"][-1]
    assert script.index("python -m ocm.migrate") < script.index("uvicorn ocm.main:app")
    assert "&&" in script  # uvicorn never starts when the migration fails
    assert any("/readyz" in part for part in api["healthcheck"]["test"])


def test_compose_worker_can_scale() -> None:
    worker = _compose()["services"]["worker"]
    assert "container_name" not in worker
    assert "ports" not in worker
    assert "celery" in " ".join(worker["command"]) and "worker" in " ".join(worker["command"])


def test_compose_secrets_come_from_the_volume_not_the_file() -> None:
    services = _compose()["services"]
    for name in ("api", "worker", "beat"):
        env = services[name]["environment"]
        assert "@postgres:5432" in env["OCM_DATABASE_URL"]
        assert ":" not in env["OCM_DATABASE_URL"].split("//", 1)[1].split("@", 1)[0]
        assert env["OCM_SECRETS_DIR"] == "/var/lib/ocm/secrets"
        assert "secrets:/var/lib/ocm/secrets:ro" in services[name]["volumes"]
    assert "secrets:/var/lib/ocm/secrets" in services["bootstrap"]["volumes"]
    assert (
        services["postgres"]["environment"]["POSTGRES_PASSWORD_FILE"]
        == "/run/secrets/ocm/postgres_password"  # noqa: S105 - file path
    )
    text = COMPOSE.read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD:" not in text


def test_chart_metadata_and_worker_replicas_value() -> None:
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2" and chart["name"] == "ocm"
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert values["worker"]["replicas"] == 1
    assert values["api"]["replicas"] == 1


@pytest.mark.parametrize("path", _templates(), ids=lambda p: p.name)
def test_helm_template_is_yaml_with_balanced_blocks(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    opens = len(re.findall(r"\{\{-?\s*(?:if|range|with|define)\b", text))
    ends = len(re.findall(r"\{\{-?\s*end\b", text))
    assert opens == ends, f"{path.name}: {opens} block openers, {ends} ends"
    for doc in _documents(path):
        assert {"apiVersion", "kind", "metadata"} <= doc.keys(), path.name


def test_helm_api_runs_migrations_in_an_init_container_and_probes_readyz() -> None:
    api = next(
        doc for doc in _documents(CHART / "templates" / "api.yaml") if doc["kind"] == "Deployment"
    )
    pod = api["spec"]["template"]["spec"]
    (init,) = pod["initContainers"]
    assert init["command"][:3] == ["python", "-m", "ocm.migrate"]
    (container,) = pod["containers"]
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"


def test_helm_worker_replicas_come_from_values() -> None:
    text = (CHART / "templates" / "worker.yaml").read_text(encoding="utf-8")
    assert "replicas: {{ .Values.worker.replicas }}" in text


def test_helm_bootstrap_hook_has_least_privilege_rbac() -> None:
    docs = {doc["kind"]: doc for doc in _documents(CHART / "templates" / "bootstrap.yaml")}
    assert set(docs) == {"ServiceAccount", "Role", "RoleBinding", "Job"}
    for doc in docs.values():
        assert doc["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    verbs = sorted(verb for rule in docs["Role"]["rules"] for verb in rule["verbs"])
    assert verbs == ["create", "get", "patch"]
    named = [rule for rule in docs["Role"]["rules"] if "get" in rule["verbs"]]
    assert all(rule.get("resourceNames") for rule in named)
    (container,) = docs["Job"]["spec"]["template"]["spec"]["containers"]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["OCM_BOOTSTRAP_BACKEND"] == "kubernetes"
