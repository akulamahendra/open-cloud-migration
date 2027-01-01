"""``/api/v1`` contract tests (task 7.3, Req 22.1, 22.2, 26.1).

Fills the gaps left by ``test_api_v1.py``: every route of the OpenAPI document is mapped to
a test, pagination edges, filter combinations, validation errors in the error envelope, the
audit entry of every mutation, tenant isolation of every resource route, and the SSE format
and termination of the progress stream.

Several tests enumerate the OpenAPI document, so a new ``/api/v1`` route fails them until
it gets a functional test, a sample body, and an audit expectation.
"""

from __future__ import annotations

import importlib
import json
import re
import uuid
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ocm.api.deps import ProgressSettings, get_progress_settings, get_session_factory
from ocm.api.plugins import get_plugin_installer
from ocm.api.runbooks import get_git_client
from ocm.audit import verify_chain
from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.automation import Remediation, RemediationStatus
from ocm.db.mapping import DirectoryKind, DirectoryRecord
from ocm.db.models import (
    ConnectorInstance,
    Credential,
    ItemStatus,
    JobStatus,
    MigrationItem,
    MigrationJob,
)
from ocm.db.saas import License, SaaSProvider
from ocm.plugins.installer import PluginInstaller
from tests.api_harness import (
    API,
    OTHER_TENANT_ID,
    PASSWORD,
    Env,
    add_items,
    build_env,
    create_connector,
    create_job,
    set_status,
)
from tests.plugin_fixtures import make_plugin, unzip_pip_runner

SECRET_VALUE = "ya29.never-echo-this-token"  # noqa: S105 - test fixture
PUBLIC_OPERATIONS: Final = frozenset({("GET", "/setup/status"), ("POST", "/setup/admin")})
READ_METHODS: Final = frozenset({"GET"})

# Each operation of the OpenAPI document and a test that exercises its behavior.
ROUTE_TESTS: Final[dict[tuple[str, str], str]] = {
    ("GET", "/connectors"): "test_api_v1.test_connector_list_is_paginated",
    ("POST", "/connectors"): "test_api_v1.test_connector_credentials_are_sealed_and_never_returned",
    ("GET", "/connectors/{connector_id}"): (
        "test_api_v1.test_connector_credentials_are_sealed_and_never_returned"
    ),
    (
        "PATCH",
        "/connectors/{connector_id}",
    ): "test_api_v1.test_update_credential_and_delete_connector",
    ("DELETE", "/connectors/{connector_id}"): (
        "test_api_v1.test_update_credential_and_delete_connector"
    ),
    ("PUT", "/connectors/{connector_id}/credential"): (
        "test_api_v1.test_update_credential_and_delete_connector"
    ),
    ("GET", "/jobs"): "test_api_v1.test_create_and_list_jobs",
    ("POST", "/jobs"): "test_api_v1.test_create_and_list_jobs",
    ("GET", "/jobs/{job_id}"): "test_api_v1.test_run_is_durable_when_enqueue_fails",
    ("GET", "/jobs/{job_id}/report"): "test_api_v1.test_report_summarizes_items",
    ("POST", "/jobs/{job_id}/run"): "test_api_v1.test_run_enqueues_after_commit_and_only_once",
    ("POST", "/jobs/{job_id}/pause"): "test_api_v1.test_pause_resume_cancel",
    ("POST", "/jobs/{job_id}/resume"): "test_api_v1.test_pause_resume_cancel",
    ("POST", "/jobs/{job_id}/cancel"): "test_api_v1.test_pause_resume_cancel",
    ("GET", "/jobs/{job_id}/items"): "test_api_v1_contract.test_item_filter_combinations",
    ("GET", "/jobs/{job_id}/items/{item_id}"): "test_api_v1.test_items_are_filtered_and_paginated",
    ("GET", "/jobs/{job_id}/batches"): "test_api_v1.test_batches_group_items_of_the_job",
    ("POST", "/jobs/{job_id}/batches"): "test_api_v1.test_batches_group_items_of_the_job",
    ("GET", "/jobs/{job_id}/batches/{batch_id}"): (
        "test_api_v1.test_batches_group_items_of_the_job"
    ),
    ("GET", "/jobs/{job_id}/progress"): "test_api_v1_contract.test_sse_wire_format",
    ("GET", "/setup/status"): "test_api_setup.test_fresh_install_needs_an_admin",
    ("POST", "/setup/admin"): "test_api_setup.test_first_admin_is_created_once_and_gets_a_session",
    ("GET", "/setup/settings"): "test_api_setup.test_admin_saves_settings_sealed_and_redacted",
    ("PUT", "/setup/settings"): "test_api_setup.test_admin_saves_settings_sealed_and_redacted",
    ("GET", "/plugins/registry"): "test_api_plugins.test_registry",
    ("GET", "/plugins"): "test_api_plugins.test_admin_installs_lists_and_uninstalls_a_plugin",
    ("POST", "/plugins"): "test_api_plugins.test_admin_installs_lists_and_uninstalls_a_plugin",
    ("DELETE", "/plugins/{plugin_id}"): (
        "test_api_plugins.test_admin_installs_lists_and_uninstalls_a_plugin"
    ),
    ("GET", "/jobs/{job_id}/mappings"): "test_api_mappings.test_manual_mapping_and_gate",
    ("PUT", "/jobs/{job_id}/mappings"): "test_api_mappings.test_manual_mapping_and_gate",
    ("DELETE", "/jobs/{job_id}/mappings/{mapping_id}"): (
        "test_api_mappings.test_manual_mapping_and_gate"
    ),
    ("POST", "/jobs/{job_id}/mappings/confirm"): (
        "test_api_mappings.test_auto_match_confirm_and_run_gate"
    ),
    ("POST", "/jobs/{job_id}/mappings/auto-match"): (
        "test_api_mappings.test_auto_match_confirm_and_run_gate"
    ),
    ("POST", "/jobs/{job_id}/mappings/validate"): (
        "test_api_mappings.test_validate_flags_missing_destination_accounts"
    ),
    ("POST", "/jobs/{job_id}/mappings/import"): "test_api_mappings.test_csv_import_and_export",
    ("GET", "/jobs/{job_id}/mappings/export"): "test_api_mappings.test_csv_import_and_export",
    ("GET", "/jobs/{job_id}/permissions"): "test_api_mappings.test_permission_report",
    (
        "POST",
        "/jobs/{job_id}/delta",
    ): "test_api_phase45.test_delta_starts_only_after_a_completed_pass",
    ("GET", "/jobs/{job_id}/batches/{batch_id}/rollback"): (
        "test_api_phase45.test_rollback_preview_confirm_execute_and_report"
    ),
    ("POST", "/jobs/{job_id}/batches/{batch_id}/rollback"): (
        "test_api_phase45.test_rollback_preview_confirm_execute_and_report"
    ),
    ("GET", "/jobs/{job_id}/batches/{batch_id}/rollback/report"): (
        "test_api_phase45.test_rollback_preview_confirm_execute_and_report"
    ),
    ("GET", "/jobs/{job_id}/schedules"): (
        "test_api_phase45.test_schedules_are_validated_listed_and_deleted"
    ),
    ("POST", "/jobs/{job_id}/schedules"): (
        "test_api_phase45.test_schedules_are_validated_listed_and_deleted"
    ),
    ("DELETE", "/jobs/{job_id}/schedules/{schedule_id}"): (
        "test_api_phase45.test_schedules_are_validated_listed_and_deleted"
    ),
    ("GET", "/jobs/{job_id}/throughput"): (
        "test_api_phase45.test_throughput_reports_the_limit_and_concurrency_changes"
    ),
    ("POST", "/jobs/{job_id}/assessment"): (
        "test_api_phase6.test_assessment_is_requested_built_and_exported"
    ),
    ("GET", "/jobs/{job_id}/assessment"): (
        "test_api_phase6.test_assessment_is_requested_built_and_exported"
    ),
    ("GET", "/jobs/{job_id}/report/items"): (
        "test_api_phase6.test_item_report_pages_and_lists_permission_actions"
    ),
    ("GET", "/jobs/{job_id}/report/export"): (
        "test_api_phase6.test_job_report_exports_csv_and_pdf"
    ),
    ("POST", "/jobs/{job_id}/validation"): (
        "test_api_phase6.test_validation_is_requested_and_reported"
    ),
    ("GET", "/jobs/{job_id}/validation"): (
        "test_api_phase6.test_validation_is_requested_and_reported"
    ),
    ("POST", "/jobs/{job_id}/estimate"): (
        "test_api_phase6.test_estimate_reports_duration_cost_and_actuals"
    ),
    ("GET", "/jobs/{job_id}/estimate"): (
        "test_api_phase6.test_estimate_reports_duration_cost_and_actuals"
    ),
    ("GET", "/audit"): "test_api_phase6.test_audit_viewer_is_admin_only_and_filters",
    ("GET", "/audit/export"): "test_api_phase6.test_audit_export_returns_the_digest_of_the_file",
    ("GET", "/residency"): "test_api_phase6.test_residency_policy_routes_and_blocks_jobs",
    ("PUT", "/residency"): "test_api_phase6.test_residency_policy_routes_and_blocks_jobs",
    ("POST", "/saas/sync"): "test_api_saas.test_sync_is_queued_for_a_tenant_connector",
    ("GET", "/saas/apps"): "test_api_saas.test_apps_licenses_prices_and_inactive_cost",
    ("GET", "/saas/licenses"): "test_api_saas.test_apps_licenses_prices_and_inactive_cost",
    ("PUT", "/saas/prices"): "test_api_saas.test_apps_licenses_prices_and_inactive_cost",
    ("GET", "/saas/summary"): "test_api_saas.test_apps_licenses_prices_and_inactive_cost",
    ("POST", "/saas/offboarding"): "test_api_saas.test_offboarding_runs_only_after_confirmation",
    ("GET", "/saas/offboarding"): "test_api_saas.test_offboarding_runs_only_after_confirmation",
    ("GET", "/saas/offboarding/{plan_id}"): (
        "test_api_saas.test_offboarding_runs_only_after_confirmation"
    ),
    ("POST", "/saas/offboarding/{plan_id}/confirm"): (
        "test_api_saas.test_offboarding_runs_only_after_confirmation"
    ),
    **{
        op: "test_api_ai_plans.test_plan_lifecycle_requires_approval_of_the_current_hash"
        for op in (
            ("GET", "/plans"),
            ("POST", "/plans"),
            ("POST", "/plans/validate"),
            ("GET", "/plans/{plan_id}"),
            ("PUT", "/plans/{plan_id}"),
            ("GET", "/plans/{plan_id}/diff"),
            ("POST", "/plans/{plan_id}/approve"),
            ("POST", "/plans/{plan_id}/apply"),
        )
    },
    ("GET", "/ai/status"): (
        "test_api_ai_plans.test_ai_unavailable_leaves_non_ai_routes_and_falls_back_to_rules"
    ),
    ("GET", "/ai/allowlist"): "test_api_ai_plans.test_allowlist_versions_and_content_refusal",
    ("PUT", "/ai/allowlist"): "test_api_ai_plans.test_allowlist_versions_and_content_refusal",
    ("GET", "/ai/providers"): (
        "test_api_ai_plans.test_external_provider_needs_a_key_and_a_confirmation_of_the_allowlist"
    ),
    ("PUT", "/ai/providers"): (
        "test_api_ai_plans.test_external_provider_needs_a_key_and_a_confirmation_of_the_allowlist"
    ),
    **{
        op: "test_api_ai_plans.test_ai_features_return_validated_proposals"
        for op in (
            ("POST", "/ai/schema-mapping"),
            ("POST", "/ai/job-draft"),
            ("POST", "/jobs/{job_id}/ai/user-mappings"),
            ("POST", "/jobs/{job_id}/ai/diagnosis"),
            ("POST", "/jobs/{job_id}/ai/schedule"),
            ("POST", "/jobs/{job_id}/ai/plan"),
        )
    },
    **{
        op: "test_api_automation.test_wizard_without_llm_builds_an_approvable_plan"
        for op in (
            ("POST", "/jobs/{job_id}/wizard/mappings"),
            ("POST", "/jobs/{job_id}/wizard/plan"),
        )
    },
    **{
        op: "test_api_automation.test_runbook_import_diff_and_export"
        for op in (
            ("GET", "/runbooks/schema"),
            ("GET", "/runbooks/builtin"),
            ("GET", "/runbooks"),
            ("POST", "/runbooks"),
            ("POST", "/runbooks/validate"),
            ("POST", "/runbooks/diff"),
            ("GET", "/runbooks/{runbook_id}"),
            ("GET", "/plans/{plan_id}/runbook"),
        )
    },
    **{
        op: "test_api_automation.test_gitops_poll_creates_a_pending_plan_per_changed_runbook"
        for op in (
            ("GET", "/runbooks/gitops"),
            ("PUT", "/runbooks/gitops"),
            ("POST", "/runbooks/gitops/poll"),
        )
    },
    **{
        op: "test_api_automation.test_remediation_allowlist_versions_and_refuses_unsafe_actions"
        for op in (("GET", "/self-healing/allowlist"), ("PUT", "/self-healing/allowlist"))
    },
    **{
        op: "test_api_automation.test_held_remediation_runs_only_after_confirmation"
        for op in (
            ("GET", "/jobs/{job_id}/remediations"),
            ("POST", "/jobs/{job_id}/remediations/{remediation_id}/confirm"),
        )
    },
    **{
        op: "test_api_automation.test_chat_assistant_runs_actions_with_the_callers_role"
        for op in (("GET", "/assistant/actions"), ("POST", "/assistant/chat"))
    },
}

# Platform-wide resources (installed plugins), not owned by a Tenant: Admin-only and not
# tenant-scoped, so the tenant-isolation test skips them.
PLATFORM_OPERATIONS: Final = frozenset(
    {
        ("GET", "/plugins/registry"),
        ("GET", "/plugins"),
        ("POST", "/plugins"),
        ("DELETE", "/plugins/{plugin_id}"),
    }
)

# A valid body for each operation that takes one (``POST /jobs`` is filled per test).
BODIES: Final[dict[tuple[str, str], dict[str, Any]]] = {
    ("POST", "/connectors"): {"name": "probe", "type": "onedrive"},
    ("PATCH", "/connectors/{connector_id}"): {"name": "renamed"},
    ("PUT", "/connectors/{connector_id}/credential"): {"credentials": {"access_token": "x"}},
    ("POST", "/jobs/{job_id}/batches"): {"name": "probe"},
    ("PUT", "/setup/settings"): {"tls": {"mode": "self_signed"}},
    ("POST", "/plugins"): {},  # the real body is a zip bundle; access is checked first
    ("POST", "/setup/admin"): {"email": "probe@example.com", "password": PASSWORD},
    ("PUT", "/jobs/{job_id}/mappings"): {
        "source_identity": "probe@src.example",
        "dest_identity": "probe@dst.example",
    },
    ("POST", "/jobs/{job_id}/mappings/import"): {
        "csv": "source_identity,dest_identity,confirmed\r\nb@src.example,b@dst.example,true\r\n"
    },
    ("POST", "/jobs/{job_id}/mappings/confirm"): {"all": True},
    ("POST", "/jobs/{job_id}/batches/{batch_id}/rollback"): {"confirm": True},
    ("POST", "/jobs/{job_id}/schedules"): {"kind": "cron", "expr": "0 22 * * *"},
    ("POST", "/jobs/{job_id}/validation"): {},
    ("POST", "/jobs/{job_id}/estimate"): {"compute_price": 0.1, "egress_price": 0.09},
    ("PUT", "/residency"): {"enabled": False},
    ("POST", "/saas/sync"): {"connector_id": str(uuid.UUID(int=1)), "provider": "google"},
    ("PUT", "/saas/prices"): {"provider": "google", "sku": "probe", "unit_price": 1},
    ("POST", "/saas/offboarding"): {
        "connector_id": str(uuid.UUID(int=1)),
        "provider": "google",
        "user": "probe@example.com",
    },
    ("POST", "/saas/offboarding/{plan_id}/confirm"): {"confirm": True},
    ("POST", "/plans"): {"name": "probe", "actions": []},
    ("POST", "/plans/validate"): {"actions": []},
    ("PUT", "/plans/{plan_id}"): {"actions": []},
    ("POST", "/plans/{plan_id}/approve"): {"plan_hash": "0" * 64},
    ("POST", "/plans/{plan_id}/apply"): {},
    ("PUT", "/ai/allowlist"): {"fields": ["id"]},
    ("PUT", "/ai/providers"): {"provider": "ollama", "enabled": True},
    ("POST", "/ai/schema-mapping"): {
        "target_engine": "postgresql",
        "columns": [{"name": "quantity", "native_type": "int"}],
    },
    ("POST", "/ai/job-draft"): {"description": "probe"},
    ("POST", "/jobs/{job_id}/ai/user-mappings"): {},
    ("POST", "/jobs/{job_id}/ai/diagnosis"): {},
    ("POST", "/jobs/{job_id}/ai/schedule"): {},
    ("POST", "/jobs/{job_id}/ai/plan"): {},
    ("POST", "/jobs/{job_id}/wizard/mappings"): {},
    ("POST", "/jobs/{job_id}/wizard/plan"): {"use_ai": False},
    ("POST", "/runbooks"): {"yaml": "probe"},
    ("POST", "/runbooks/validate"): {"yaml": "probe"},
    ("POST", "/runbooks/diff"): {"yaml": "probe"},
    ("PUT", "/runbooks/gitops"): {"url": "https://git.example.com/runbooks.git"},
    ("POST", "/runbooks/gitops/poll"): {},
    ("PUT", "/self-healing/allowlist"): {"entries": []},
    ("POST", "/jobs/{job_id}/remediations/{remediation_id}/confirm"): {"approve": False},
    ("POST", "/assistant/chat"): {"message": "probe"},
}


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def operations(env: Env) -> set[tuple[str, str]]:
    """``(METHOD, path below /api/v1)`` of every operation in the OpenAPI document."""
    ops: set[tuple[str, str]] = set()
    for path, item in env.app.openapi()["paths"].items():
        if path.startswith(API + "/"):
            ops |= {(method.upper(), path.removeprefix(API)) for method in item}
    return ops


@pytest.fixture
def resources(env: Env) -> dict[str, Any]:
    """Tenant-A resources: a job with two connectors, one item, and one batch."""
    headers = env.headers()
    job = create_job(env, headers)
    (item_id,) = add_items(env, job["id"], [ItemStatus.PENDING])
    batch = env.client.post(
        f"{API}/jobs/{job['id']}/batches",
        json={"name": "wave", "item_ids": [str(item_id)]},
        headers=headers,
    ).json()
    mapping = env.client.put(
        f"{API}/jobs/{job['id']}/mappings",
        json={"source_identity": "a@src.example", "dest_identity": "a@dst.example"},
        headers=headers,
    ).json()
    schedule = env.client.post(
        f"{API}/jobs/{job['id']}/schedules",
        json={"kind": "cron", "expr": "0 22 * * *"},
        headers=headers,
    ).json()
    plan = env.client.post(
        f"{API}/saas/offboarding",
        json={"connector_id": job["source_conn"], "provider": "google", "user": "a@src.example"},
        headers=env.headers(Role.ADMIN),
    ).json()
    return {
        "headers": headers,
        "job": job,
        "ids": {
            "connector_id": job["source_conn"],
            "job_id": job["id"],
            "item_id": str(item_id),
            "batch_id": batch["id"],
            "mapping_id": mapping["id"],
            "schedule_id": schedule["id"],
            "plan_id": plan["id"],
            "plugin_id": str(uuid.uuid4()),
            "runbook_id": str(uuid.uuid4()),
            "remediation_id": str(uuid.uuid4()),
        },
    }


def _body(op: tuple[str, str], resources: dict[str, Any]) -> dict[str, Any] | None:
    if op == ("POST", "/jobs"):
        job = resources["job"]
        return {"source_conn": job["source_conn"], "dest_conn": job["dest_conn"]}
    if (
        op[0] in READ_METHODS
        or op[0] == "DELETE"
        or op[1].rsplit("/", 1)[-1]
        in {
            "run",
            "pause",
            "resume",
            "cancel",
            "auto-match",
            "validate",
            "delta",
            "assessment",
        }
    ):
        return None
    return BODIES[op]


def _assert_envelope(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body: dict[str, Any] = response.json()
    assert set(body) == {"code", "message", "details", "request_id"}, body
    assert body["code"] == code
    assert body["request_id"] == response.headers["X-Request-ID"]
    return body


def _audit_rows(env: Env) -> list[AuditEntry]:
    with Session(env.engine) as session:
        return list(session.scalars(select(AuditEntry).order_by(AuditEntry.id)))


def _non_login_audit(env: Env, tenant_id: uuid.UUID) -> list[str]:
    return [
        row.action
        for row in _audit_rows(env)
        if row.tenant_id == tenant_id and row.action != "user.created"
    ]


# ----- route coverage ---------------------------------------------------------------------


def test_every_openapi_route_has_a_test(env: Env) -> None:
    documented = operations(env)
    missing = sorted(documented - set(ROUTE_TESTS))
    assert not missing, f"/api/v1 operations without a test in ROUTE_TESTS: {missing}"
    stale = sorted(set(ROUTE_TESTS) - documented)
    assert not stale, f"ROUTE_TESTS names operations that no longer exist: {stale}"
    for op, ref in ROUTE_TESTS.items():
        module_name, test_name = ref.rsplit(".", 1)
        module = importlib.import_module(f"tests.{module_name}")
        assert callable(getattr(module, test_name, None)), f"{op}: {ref} does not exist"


def test_every_protected_route_requires_authentication(env: Env, resources: dict[str, Any]) -> None:
    for op in sorted(operations(env) - PUBLIC_OPERATIONS):
        method, path = op
        url = API + path.format(**resources["ids"])
        response = env.client.request(method, url, json=_body(op, resources))
        _assert_envelope(response, 401, "UNAUTHENTICATED")


def test_viewer_is_refused_every_mutation_without_audit(
    env: Env, resources: dict[str, Any]
) -> None:
    viewer = env.headers(Role.VIEWER)
    before = _non_login_audit(env, DEFAULT_TENANT_ID)
    for op in sorted(operations(env) - PUBLIC_OPERATIONS):
        method, path = op
        if method in READ_METHODS:
            continue
        url = API + path.format(**resources["ids"])
        response = env.client.request(method, url, json=_body(op, resources), headers=viewer)
        _assert_envelope(response, 403, "FORBIDDEN")
    assert _non_login_audit(env, DEFAULT_TENANT_ID) == before


# ----- pagination -------------------------------------------------------------------------


@pytest.fixture
def seeded(env: Env) -> dict[str, Any]:
    """5 jobs (10 connectors); the first job has 5 items and 5 batches."""
    headers = env.headers()
    jobs = [create_job(env, headers) for _ in range(5)]
    first = jobs[0]["id"]
    add_items(env, first, [ItemStatus.PENDING] * 5)
    for n in range(5):
        response = env.client.post(
            f"{API}/jobs/{first}/batches", json={"name": f"b{n}"}, headers=headers
        )
        assert response.status_code == 201
    return {
        "headers": headers,
        "urls": {
            "connectors": (f"{API}/connectors", 10),
            "jobs": (f"{API}/jobs", 5),
            "items": (f"{API}/jobs/{first}/items", 5),
            "batches": (f"{API}/jobs/{first}/batches", 5),
        },
    }


@pytest.mark.parametrize("resource", ["connectors", "jobs", "items", "batches"])
def test_pages_partition_the_full_list(env: Env, seeded: dict[str, Any], resource: str) -> None:
    url, total = seeded["urls"][resource]
    headers = seeded["headers"]
    full = env.client.get(f"{url}?limit=200", headers=headers).json()
    assert full["total"] == total and len(full["items"]) == total
    assert full["limit"] == 200 and full["offset"] == 0

    walked: list[str] = []
    for offset in range(0, total + 2, 2):
        page = env.client.get(f"{url}?limit=2&offset={offset}", headers=headers).json()
        assert page["total"] == total
        assert (page["limit"], page["offset"]) == (2, offset)
        assert len(page["items"]) == min(2, max(total - offset, 0))
        walked += [i["id"] for i in page["items"]]
    assert walked == [i["id"] for i in full["items"]]  # stable order, no gaps, no repeats

    default = env.client.get(url, headers=headers).json()
    assert default["limit"] == 50 and default["offset"] == 0
    for offset in (total, 10_000_000):
        beyond = env.client.get(f"{url}?offset={offset}", headers=headers)
        assert beyond.status_code == 200
        assert beyond.json()["items"] == [] and beyond.json()["total"] == total


@pytest.mark.parametrize("resource", ["connectors", "jobs", "items", "batches"])
@pytest.mark.parametrize(
    ("query", "field", "error_type"),
    [
        ("limit=0", "limit", "greater_than_equal"),
        ("limit=201", "limit", "less_than_equal"),
        ("limit=-1", "limit", "greater_than_equal"),
        ("limit=ten", "limit", "int_parsing"),
        ("offset=-1", "offset", "greater_than_equal"),
        ("offset=10000001", "offset", "less_than_equal"),
        ("offset=1.5", "offset", "int_parsing"),
    ],
)
def test_bad_page_parameters_are_validation_envelopes(
    env: Env, seeded: dict[str, Any], resource: str, query: str, field: str, error_type: str
) -> None:
    url, _ = seeded["urls"][resource]
    response = env.client.get(f"{url}?{query}", headers=seeded["headers"])
    body = _assert_envelope(response, 422, "VALIDATION_ERROR")
    assert body["message"] == "errors.validation"
    assert body["details"] == [
        {"loc": ["query", field], "msg": body["details"][0]["msg"], "type": error_type}
    ]


# ----- filters ----------------------------------------------------------------------------

_FILTER_ITEMS: Final = [
    (ItemStatus.DONE, None),
    (ItemStatus.FAILED, "PATH_TOO_LONG"),
    (ItemStatus.FAILED, "QUOTA_EXCEEDED"),
    (ItemStatus.FAILED, "PATH_TOO_LONG"),
    (ItemStatus.PENDING, None),
    (ItemStatus.SKIPPED, None),
]
_IN_BATCH: Final = frozenset({1, 2, 4})


def test_item_filter_combinations(env: Env) -> None:
    """Every combination of status, error_code and batch_id matches a reference filter."""
    headers = env.headers()
    job = create_job(env, headers)
    ids = add_items(
        env,
        job["id"],
        [status for status, _ in _FILTER_ITEMS],
        error_codes=[code for _, code in _FILTER_ITEMS],
    )
    batch = env.client.post(
        f"{API}/jobs/{job['id']}/batches",
        json={"name": "subset", "item_ids": [str(ids[n]) for n in sorted(_IN_BATCH)]},
        headers=headers,
    ).json()
    url = f"{API}/jobs/{job['id']}/items"

    for status in (None, *ItemStatus):
        for code in (None, "PATH_TOO_LONG", "QUOTA_EXCEEDED", "NOPE"):
            for batch_id in (None, batch["id"], str(uuid.uuid4())):
                params = {
                    k: v
                    for k, v in {"status": status, "error_code": code, "batch_id": batch_id}.items()
                    if v is not None
                }
                expected = [
                    str(ids[n])
                    for n, (s, c) in enumerate(_FILTER_ITEMS)
                    if (status is None or s == status)
                    and (code is None or c == code)
                    and (batch_id is None or (batch_id == batch["id"] and n in _IN_BATCH))
                ]
                page = env.client.get(url, params=params, headers=headers).json()
                assert [i["id"] for i in page["items"]] == expected, params
                assert page["total"] == len(expected), params

    paged = env.client.get(
        url, params={"status": "failed", "limit": 1, "offset": 1}, headers=headers
    ).json()
    assert paged["total"] == 3 and [i["id"] for i in paged["items"]] == [str(ids[2])]


def test_job_and_connector_filters_combine_with_pagination(env: Env) -> None:
    headers = env.headers()
    jobs = [create_job(env, headers) for _ in range(3)]
    set_status(env, jobs[0]["id"], JobStatus.RUNNING)
    set_status(env, jobs[2]["id"], JobStatus.RUNNING)
    running = env.client.get(f"{API}/jobs?status=running&limit=1", headers=headers).json()
    second = env.client.get(f"{API}/jobs?status=running&limit=1&offset=1", headers=headers).json()
    assert running["total"] == second["total"] == 2
    assert {running["items"][0]["id"], second["items"][0]["id"]} == {
        jobs[0]["id"],
        jobs[2]["id"],
    }
    assert env.client.get(f"{API}/jobs?status=paused", headers=headers).json()["total"] == 0

    create_connector(env, headers, "od-a", type="onedrive")
    create_connector(env, headers, "od-b", type="onedrive")
    onedrive = env.client.get(f"{API}/connectors?type=onedrive&limit=1", headers=headers).json()
    assert onedrive["total"] == 2 and [c["name"] for c in onedrive["items"]] == ["od-a"]
    gdrive = env.client.get(f"{API}/connectors?type=google_drive", headers=headers).json()
    assert gdrive["total"] == 6  # the job connectors
    assert env.client.get(f"{API}/connectors?type=box", headers=headers).json()["total"] == 0


@pytest.mark.parametrize(
    ("path", "field", "error_type"),
    [
        ("/jobs?status=bogus", "status", "enum"),
        ("/jobs/{job}/items?status=bogus", "status", "enum"),
        ("/jobs/{job}/items?batch_id=not-a-uuid", "batch_id", "uuid_parsing"),
        ("/jobs/{job}/items?error_code=" + "E" * 65, "error_code", "string_too_long"),
        ("/connectors?type=" + "t" * 101, "type", "string_too_long"),
    ],
)
def test_bad_filters_are_validation_envelopes(
    env: Env, path: str, field: str, error_type: str
) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    response = env.client.get(API + path.format(job=job["id"]), headers=headers)
    body = _assert_envelope(response, 422, "VALIDATION_ERROR")
    assert [(d["loc"], d["type"]) for d in body["details"]] == [(["query", field], error_type)]


# ----- validation envelopes ---------------------------------------------------------------


def _job_body(env: Env, headers: dict[str, str], **extra: Any) -> dict[str, Any]:
    src = create_connector(env, headers, f"s-{uuid.uuid4().hex[:6]}")
    dst = create_connector(env, headers, f"d-{uuid.uuid4().hex[:6]}")
    return {"source_conn": src["id"], "dest_conn": dst["id"], **extra}


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            "missing_fields",
            [(["body", "source_conn"], "missing"), (["body", "dest_conn"], "missing")],
        ),
        ("extra_field", [(["body", "bogus"], "extra_forbidden")]),
        ("concurrency", [(["body"], "value_error")]),
        ("retries", [(["body", "max_retries"], "less_than_equal")]),
        ("kind", [(["body", "kind"], "enum")]),
        ("not_json", [(["body", 1], "json_invalid")]),
        ("path_id", [(["path", "job_id"], "uuid_parsing")]),
    ],
)
def test_job_validation_errors_use_the_envelope(
    env: Env, case: str, expected: list[tuple[list[Any], str]]
) -> None:
    headers = env.headers()
    before = len(_audit_rows(env))
    if case == "path_id":
        response = env.client.post(f"{API}/jobs/not-a-uuid/pause", headers=headers)
    elif case == "not_json":
        response = env.client.post(
            f"{API}/jobs",
            content=b"{not json",
            headers={**headers, "Content-Type": "application/json"},
        )
    else:
        body = {
            "missing_fields": {},
            "extra_field": _job_body(env, headers, bogus=1),
            "concurrency": _job_body(env, headers, concurrency_min=5, concurrency_max=2),
            "retries": _job_body(env, headers, max_retries=21),
            "kind": _job_body(env, headers, kind="teleport"),
        }[case]
        before = len(_audit_rows(env))
        response = env.client.post(f"{API}/jobs", json=body, headers=headers)
    result = _assert_envelope(response, 422, "VALIDATION_ERROR")
    assert [(d["loc"], d["type"]) for d in result["details"]] == expected
    assert all(set(d) == {"loc", "msg", "type"} for d in result["details"])
    assert len(_audit_rows(env)) == before
    with Session(env.engine) as session:
        assert session.scalar(select(func.count()).select_from(MigrationJob)) == 0


@pytest.mark.parametrize(
    ("method", "path", "body", "loc", "error_type"),
    [
        (
            "POST",
            "/connectors",
            {"name": "   ", "type": "onedrive"},
            ["body", "name"],
            "string_too_short",
        ),
        (
            "POST",
            "/connectors",
            {"name": "x", "type": "Bad Type"},
            ["body", "type"],
            "string_pattern_mismatch",
        ),
        ("PATCH", "/connectors/{conn}", {"name": ""}, ["body", "name"], "string_too_short"),
        (
            "PUT",
            "/connectors/{conn}/credential",
            {"credentials": {}},
            ["body", "credentials"],
            "too_short",
        ),
        (
            "POST",
            "/jobs/{job}/batches",
            {"name": "b", "item_ids": ["x"]},
            ["body", "item_ids", 0],
            "uuid_parsing",
        ),
        ("GET", "/jobs/{job}/items/not-a-uuid", None, ["path", "item_id"], "uuid_parsing"),
        ("GET", "/connectors/42", None, ["path", "connector_id"], "uuid_parsing"),
    ],
)
def test_resource_validation_errors_use_the_envelope(
    env: Env,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    loc: list[Any],
    error_type: str,
) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    url = API + path.format(conn=job["source_conn"], job=job["id"])
    response = env.client.request(method, url, json=body, headers=headers)
    result = _assert_envelope(response, 422, "VALIDATION_ERROR")
    assert [(d["loc"], d["type"]) for d in result["details"]] == [(loc, error_type)]


def test_validation_errors_never_echo_submitted_secrets(env: Env) -> None:
    headers = env.headers()
    for body in (
        {"name": "x", "type": "Bad Type", "credentials": {"access_token": SECRET_VALUE}},
        {
            "name": "x",
            "type": "onedrive",
            "credentials": {"t": SECRET_VALUE},
            "bogus": SECRET_VALUE,
        },
        {"name": "x", "type": "onedrive", "config": {"password": SECRET_VALUE}},
    ):
        response = env.client.post(f"{API}/connectors", json=body, headers=headers)
        _assert_envelope(response, 422, "VALIDATION_ERROR")
        assert SECRET_VALUE not in response.text
    with Session(env.engine) as session:
        assert session.scalars(select(Credential)).all() == []


def test_client_request_id_is_echoed_in_the_envelope(env: Env) -> None:
    response = env.client.get(
        f"{API}/jobs?limit=0", headers={**env.headers(), "X-Request-ID": "cli-req.42"}
    )
    assert _assert_envelope(response, 422, "VALIDATION_ERROR")["request_id"] == "cli-req.42"
    unsafe = env.client.get(
        f"{API}/jobs?limit=0", headers={**env.headers(), "X-Request-ID": "bad id!"}
    )
    assert _assert_envelope(unsafe, 422, "VALIDATION_ERROR")["request_id"] != "bad id!"


# ----- audit ------------------------------------------------------------------------------


def test_every_mutation_writes_one_attributed_audit_entry(env: Env, tmp_path: Path) -> None:
    done: set[tuple[str, str]] = set()

    def expect(
        op: tuple[str, str],
        call: Callable[[], Any],
        actions: list[str],
        actor: str,
        **details: Any,
    ) -> Any:
        before = len(_audit_rows(env))
        response = call()
        assert response.status_code < 300, response.text
        new = _audit_rows(env)[before:]
        assert [row.action for row in new] == actions, op
        for row in new:
            assert row.actor == actor and row.tenant_id == DEFAULT_TENANT_ID, op
        for key, value in details.items():
            assert new[-1].details_json[key] == value, (op, key)
        done.add(op)
        return response.json() if response.status_code != 204 else None

    c = env.client
    admin = expect(
        ("POST", "/setup/admin"),
        lambda: c.post(
            f"{API}/setup/admin", json={"email": "root@example.com", "password": PASSWORD}
        ),
        ["user.created"],
        "setup",
        role=Role.ADMIN.value,
    )
    actor = "root@example.com"
    h = {"Authorization": f"Bearer {admin['access_token']}"}
    expect(
        ("PUT", "/setup/settings"),
        lambda: c.put(f"{API}/setup/settings", json={"tls": {"mode": "self_signed"}}, headers=h),
        ["settings.updated"],
        actor,
        tls_mode="self_signed",
    )
    src = expect(
        ("POST", "/connectors"),
        lambda: c.post(
            f"{API}/connectors",
            json={"name": "src", "type": "box", "credentials": {"access_token": SECRET_VALUE}},
            headers=h,
        ),
        ["connector.created"],
        actor,
        name="src",
        has_credential=True,
    )
    dst = c.post(f"{API}/connectors", json={"name": "dst", "type": "onedrive"}, headers=h).json()
    expect(
        ("PATCH", "/connectors/{connector_id}"),
        lambda: c.patch(f"{API}/connectors/{dst['id']}", json={"name": "dst2"}, headers=h),
        ["connector.updated"],
        actor,
        connector_id=dst["id"],
        fields=["name"],
    )
    credential_op = ("PUT", "/connectors/{connector_id}/credential")
    for action in ("connector.credential_set", "connector.credential_replaced"):
        expect(
            credential_op,
            lambda: c.put(
                f"{API}/connectors/{dst['id']}/credential",
                json={"credentials": {"access_token": "x"}},
                headers=h,
            ),
            [action],
            actor,
            connector_id=dst["id"],
        )
    job = expect(
        ("POST", "/jobs"),
        lambda: c.post(
            f"{API}/jobs", json={"source_conn": src["id"], "dest_conn": dst["id"]}, headers=h
        ),
        ["job.created"],
        actor,
        source_conn=src["id"],
        dest_conn=dst["id"],
    )
    (item_id,) = add_items(env, job["id"], [ItemStatus.PENDING])
    expect(
        ("POST", "/jobs/{job_id}/batches"),
        lambda: c.post(
            f"{API}/jobs/{job['id']}/batches",
            json={"name": "w1", "item_ids": [str(item_id)]},
            headers=h,
        ),
        ["batch.created"],
        actor,
        job_id=job["id"],
        item_count=1,
    )
    expect(
        ("POST", "/jobs/{job_id}/run"),
        lambda: c.post(f"{API}/jobs/{job['id']}/run", headers=h),
        ["job.run"],
        actor,
        job_id=job["id"],
    )
    mappings = f"{API}/jobs/{job['id']}/mappings"
    mapping = expect(
        ("PUT", "/jobs/{job_id}/mappings"),
        lambda: c.put(
            mappings,
            json={"source_identity": "a@src.example", "dest_identity": "a@dst.example"},
            headers=h,
        ),
        ["user_mapping.set"],
        actor,
        job_id=job["id"],
    )
    expect(
        ("POST", "/jobs/{job_id}/mappings/import"),
        lambda: c.post(
            f"{mappings}/import",
            json={
                "csv": "source_identity,dest_identity,confirmed\n"
                "b@src.example,b@dst.example,false\n"
            },
            headers=h,
        ),
        ["user_mapping.csv_import"],
        actor,
        created=1,
    )
    expect(
        ("POST", "/jobs/{job_id}/mappings/auto-match"),
        lambda: c.post(f"{mappings}/auto-match", headers=h),
        ["user_mapping.auto_email"],
        actor,
        matched=0,
    )
    expect(
        ("POST", "/jobs/{job_id}/mappings/confirm"),
        lambda: c.post(f"{mappings}/confirm", json={"all": True}, headers=h),
        ["user_mapping.confirm"],
        actor,
        source_identities=["b@src.example"],
    )
    with Session(env.engine) as session:
        session.add(
            DirectoryRecord(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=uuid.UUID(dst["id"]),
                kind=DirectoryKind.USER,
                principal_id="a",
                email="a@dst.example",
                email_key="a@dst.example",
            )
        )
        session.commit()
    expect(
        ("POST", "/jobs/{job_id}/mappings/validate"),
        lambda: c.post(f"{mappings}/validate", headers=h),
        ["user_mapping.validate"],
        actor,
        valid=1,
        invalid=1,
    )
    expect(
        ("DELETE", "/jobs/{job_id}/mappings/{mapping_id}"),
        lambda: c.delete(f"{mappings}/{mapping['id']}", headers=h),
        ["user_mapping.unset"],
        actor,
        source_identity="a@src.example",
    )
    set_status(env, job["id"], JobStatus.RUNNING)
    for command, previous in (("pause", "running"), ("resume", "paused"), ("cancel", "running")):
        expect(
            ("POST", f"/jobs/{{job_id}}/{command}"),
            partial(c.post, f"{API}/jobs/{job['id']}/{command}", headers=h),
            [f"job.{command}"],
            actor,
            job_id=job["id"],
            previous_status=previous,
        )
    batch = c.get(f"{API}/jobs/{job['id']}/batches", headers=h).json()["items"][0]
    expect(
        ("POST", "/jobs/{job_id}/batches/{batch_id}/rollback"),
        lambda: c.post(
            f"{API}/jobs/{job['id']}/batches/{batch['id']}/rollback",
            json={"confirm": True},
            headers=h,
        ),
        ["batch.rollback_requested"],
        actor,
        batch_id=batch["id"],
    )
    schedule = expect(
        ("POST", "/jobs/{job_id}/schedules"),
        lambda: c.post(
            f"{API}/jobs/{job['id']}/schedules",
            json={"kind": "window", "expr": "*", "window_start": "22:00", "window_end": "06:00"},
            headers=h,
        ),
        ["schedule.created"],
        actor,
        kind="window",
    )
    expect(
        ("DELETE", "/jobs/{job_id}/schedules/{schedule_id}"),
        lambda: c.delete(f"{API}/jobs/{job['id']}/schedules/{schedule['id']}", headers=h),
        ["schedule.deleted"],
        actor,
        schedule_id=schedule["id"],
    )
    with Session(env.engine) as session:
        completed = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert completed is not None
        completed.status = JobStatus.COMPLETED
        completed.last_pass_at = completed.created_at
        session.commit()
    expect(
        ("POST", "/jobs/{job_id}/delta"),
        lambda: c.post(f"{API}/jobs/{job['id']}/delta", headers=h),
        ["job.delta"],
        actor,
        job_id=job["id"],
    )
    expect(
        ("POST", "/jobs/{job_id}/assessment"),
        lambda: c.post(f"{API}/jobs/{job['id']}/assessment", headers=h),
        ["assessment.requested"],
        actor,
        job_id=job["id"],
    )
    expect(
        ("POST", "/jobs/{job_id}/validation"),
        lambda: c.post(f"{API}/jobs/{job['id']}/validation", json={}, headers=h),
        ["validation.requested"],
        actor,
        job_id=job["id"],
    )
    expect(
        ("POST", "/jobs/{job_id}/estimate"),
        lambda: c.post(
            f"{API}/jobs/{job['id']}/estimate",
            json={"compute_price": 0.5, "egress_price": 0.09, "currency": "USD"},
            headers=h,
        ),
        ["cost.estimated"],
        actor,
        job_id=job["id"],
        currency="USD",
    )
    expect(
        ("PUT", "/residency"),
        lambda: c.put(
            f"{API}/residency", json={"enabled": True, "allowed_regions": ["eu"]}, headers=h
        ),
        ["residency.updated"],
        actor,
        enabled=True,
        allowed_regions=["eu"],
    )
    expect(
        ("POST", "/saas/sync"),
        lambda: c.post(
            f"{API}/saas/sync", json={"connector_id": dst["id"], "provider": "google"}, headers=h
        ),
        ["saas.sync_requested"],
        actor,
        connector_id=dst["id"],
    )
    with Session(env.engine) as session:
        session.add(
            License(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=uuid.UUID(dst["id"]),
                provider=SaaSProvider.GOOGLE,
                sku="1010020027",
                user="a@dst.example",
            )
        )
        session.commit()
    expect(
        ("PUT", "/saas/prices"),
        lambda: c.put(
            f"{API}/saas/prices",
            json={"provider": "google", "sku": "1010020027", "unit_price": "6.00"},
            headers=h,
        ),
        ["saas.price_set"],
        actor,
        sku="1010020027",
        licenses=1,
    )
    plan = expect(
        ("POST", "/saas/offboarding"),
        lambda: c.post(
            f"{API}/saas/offboarding",
            json={"connector_id": dst["id"], "provider": "google", "user": "a@dst.example"},
            headers=h,
        ),
        ["saas.offboarding_planned"],
        actor,
        steps=["remove_licenses", "suspend"],
    )
    expect(
        ("POST", "/saas/offboarding/{plan_id}/confirm"),
        lambda: c.post(
            f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": True}, headers=h
        ),
        ["saas.offboarding_confirmed"],
        actor,
        plan_id=plan["id"],
    )
    # ----- Migration_Plans and the AI_Assistant (Phase 10) -----
    plan_actions = [
        {
            "type": "create_job",
            "ref": "j",
            "source_conn": src["id"],
            "dest_conn": dst["id"],
        },
        {"type": "schedule", "job": "j", "kind": "cron", "action": "delta", "expr": "0 1 * * *"},
    ]
    expect(
        ("POST", "/plans/validate"),
        lambda: c.post(f"{API}/plans/validate", json={"actions": plan_actions}, headers=h),
        ["plan.validated"],
        actor,
        valid=True,
    )
    plan_v1 = expect(
        ("POST", "/plans"),
        lambda: c.post(f"{API}/plans", json={"name": "p", "actions": plan_actions}, headers=h),
        ["plan.created"],
        actor,
        version=1,
    )
    plan_v2 = expect(
        ("PUT", "/plans/{plan_id}"),
        lambda: c.put(
            f"{API}/plans/{plan_v1['id']}", json={"actions": plan_actions[:1]}, headers=h
        ),
        ["plan.edited"],
        actor,
        previous_plan_id=plan_v1["id"],
        version=2,
    )
    expect(
        ("POST", "/plans/{plan_id}/approve"),
        lambda: c.post(
            f"{API}/plans/{plan_v2['id']}/approve",
            json={"plan_hash": plan_v2["plan_hash"]},
            headers=h,
        ),
        ["plan.approved"],
        actor,
        plan_hash=plan_v2["plan_hash"],
    )
    expect(
        ("POST", "/plans/{plan_id}/apply"),
        lambda: c.post(f"{API}/plans/{plan_v2['id']}/apply", headers=h),
        ["plan.applied"],
        actor,
        version=2,
        plan_hash=plan_v2["plan_hash"],
    )
    allowlist = c.get(f"{API}/ai/allowlist", headers=h).json()["fields"]
    expect(
        ("PUT", "/ai/allowlist"),
        lambda: c.put(f"{API}/ai/allowlist", json={"fields": allowlist}, headers=h),
        ["ai.allowlist_updated"],
        actor,
        version=1,
    )
    # The Residency_Policy above permits "eu" only, so label the Ollama server there.
    expect(
        ("PUT", "/ai/providers"),
        lambda: c.put(
            f"{API}/ai/providers",
            json={"provider": "ollama", "enabled": True, "region": "eu"},
            headers=h,
        ),
        ["ai.provider_updated"],
        actor,
        provider="ollama",
        region="eu",
    )
    with Session(env.engine) as session:
        session.add(
            DirectoryRecord(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=uuid.UUID(src["id"]),
                kind=DirectoryKind.USER,
                principal_id="ai-unmatched",
                email="nobody@elsewhere.example",
                email_key="nobody@elsewhere.example",
            )
        )
        session.add(
            MigrationItem(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=uuid.UUID(job["id"]),
                source_id="ai-failed",
                source_path="/ai/failed.txt",
                type="file",
                status=ItemStatus.FAILED,
                error_code="PATH_TOO_LONG",
            )
        )
        session.commit()
    env.llm.replies += [
        {"proposals": []},
        {"groups": []},
        {"windows": [{"start": "20:00", "end": "06:00"}], "concurrency_min": 1,
         "concurrency_max": 4},
        {"source_conn": src["id"], "dest_conn": dst["id"]},
        {"batches": []},
    ]  # fmt: skip
    for path, task in (
        ("user-mappings", "propose_user_mappings"),
        ("diagnosis", "diagnose_failures"),
        ("schedule", "optimize_schedule"),
    ):
        expect(
            ("POST", f"/jobs/{{job_id}}/ai/{path}"),
            partial(c.post, f"{API}/jobs/{job['id']}/ai/{path}", json={}, headers=h),
            ["ai.request"],
            actor,
            task=task,
            provider="ollama",
        )
    env.llm.replies.insert(0, {"mappings": {"quantity": "integer"}})
    expect(
        ("POST", "/ai/schema-mapping"),
        lambda: c.post(
            f"{API}/ai/schema-mapping",
            json={
                "target_engine": "postgresql",
                "columns": [{"name": "quantity", "native_type": "int"}],
            },
            headers=h,
        ),
        ["ai.request"],
        actor,
        task="schema_mapping",
    )
    expect(
        ("POST", "/ai/job-draft"),
        lambda: c.post(f"{API}/ai/job-draft", json={"description": "Copy files"}, headers=h),
        ["ai.request"],
        actor,
        task="draft_job_from_text",
    )
    expect(
        ("POST", "/jobs/{job_id}/ai/plan"),
        lambda: c.post(f"{API}/jobs/{job['id']}/ai/plan", json={}, headers=h),
        ["ai.request", "plan.created"],
        actor,
        origin="ai",
    )

    # ----- Migration_Wizard, Runbooks, GitOps, self-healing, Chat_Assistant (Phase 10) -----
    env.llm.replies.append({"proposals": []})
    expect(
        ("POST", "/jobs/{job_id}/wizard/mappings"),
        lambda: c.post(f"{API}/jobs/{job['id']}/wizard/mappings", headers=h),
        ["ai.request", "wizard.mappings_proposed"],
        actor,
        job_id=job["id"],
        provider="ollama",
    )
    expect(
        ("POST", "/jobs/{job_id}/wizard/plan"),
        lambda: c.post(f"{API}/jobs/{job['id']}/wizard/plan", json={"use_ai": False}, headers=h),
        ["plan.created"],
        actor,
        origin="wizard",
    )
    runbook_yaml = (
        "apiVersion: ocm/v1\nkind: Runbook\nmetadata: {name: contract}\n"
        "spec:\n  source: {connectorRef: src}\n  destination: {connectorRef: dst2}\n"
    )
    expect(
        ("POST", "/runbooks/validate"),
        lambda: c.post(f"{API}/runbooks/validate", json={"yaml": runbook_yaml}, headers=h),
        ["runbook.validated"],
        actor,
        valid=True,
    )
    expect(
        ("POST", "/runbooks/diff"),
        lambda: c.post(f"{API}/runbooks/diff", json={"yaml": runbook_yaml}, headers=h),
        ["runbook.diffed"],
        actor,
        name="contract",
    )
    expect(
        ("POST", "/runbooks"),
        lambda: c.post(f"{API}/runbooks", json={"yaml": runbook_yaml}, headers=h),
        ["runbook.imported", "plan.created"],
        actor,
        origin="runbook",
    )
    expect(
        ("PUT", "/runbooks/gitops"),
        lambda: c.put(
            f"{API}/runbooks/gitops",
            json={"url": "https://git.example.com/runbooks.git", "deploy_key": SECRET_VALUE},
            headers=h,
        ),
        ["gitops.updated"],
        actor,
        deploy_key_changed=True,
    )

    class _NoCommits:
        def head(self, url: str, branch: str, deploy_key: str | None) -> str:
            return "a" * 40

        def files(self, *args: Any) -> dict[str, str]:
            return {}

    env.app.dependency_overrides[get_git_client] = _NoCommits
    expect(
        ("POST", "/runbooks/gitops/poll"),
        lambda: c.post(f"{API}/runbooks/gitops/poll", headers=h),
        ["gitops.polled"],
        actor,
        commit="a" * 40,
    )
    expect(
        ("PUT", "/self-healing/allowlist"),
        lambda: c.put(
            f"{API}/self-healing/allowlist",
            json={"entries": [{"error_class": "throttled", "action": "requeue_with_backoff"}]},
            headers=h,
        ),
        ["self_healing.allowlist_updated"],
        actor,
        version=1,
    )
    with Session(env.engine) as session:
        failed_item = session.scalar(
            select(MigrationItem).where(MigrationItem.source_id == "ai-failed")
        )
        assert failed_item is not None
        held = Remediation(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=failed_item.job_id,
            item_id=failed_item.id,
            error_class="path_too_long",
            classified_by="rules",
            action="shorten_path",
            allowlist_version=1,
            status=RemediationStatus.HELD,
            attempts=0,
        )
        session.add(held)
        session.commit()
        held_id = held.id
    expect(
        ("POST", "/jobs/{job_id}/remediations/{remediation_id}/confirm"),
        lambda: c.post(
            f"{API}/jobs/{job['id']}/remediations/{held_id}/confirm",
            json={"approve": True},
            headers=h,
        ),
        ["remediation.confirmed"],
        actor,
        action="shorten_path",
    )
    env.llm.replies.append({"action": "list_jobs", "params": {}})
    expect(
        ("POST", "/assistant/chat"),
        lambda: c.post(f"{API}/assistant/chat", json={"message": "list jobs"}, headers=h),
        ["ai.request", "assistant.action"],
        actor,
        action="list_jobs",
        outcome="executed",
    )

    spare = c.post(f"{API}/connectors", json={"name": "spare", "type": "box"}, headers=h).json()
    expect(
        ("DELETE", "/connectors/{connector_id}"),
        lambda: c.delete(f"{API}/connectors/{spare['id']}", headers=h),
        ["connector.deleted"],
        actor,
        connector_id=spare["id"],
        name="spare",
    )
    env.app.dependency_overrides[get_plugin_installer] = lambda: PluginInstaller(
        tmp_path / "plugins", pip=unzip_pip_runner()
    )
    plugin = make_plugin()
    installed = expect(
        ("POST", "/plugins"),
        lambda: c.post(
            f"{API}/plugins",
            content=plugin.zip(),
            headers={**h, "Content-Type": "application/zip"},
        ),
        ["plugin.installed"],
        actor,
        name=plugin.manifest.name,
        signature_status="verified",
    )
    expect(
        ("DELETE", "/plugins/{plugin_id}"),
        lambda: c.delete(f"{API}/plugins/{installed['id']}", headers=h),
        ["plugin.uninstalled"],
        actor,
        plugin_id=installed["id"],
    )

    mutations = {op for op in operations(env) if op[0] not in READ_METHODS}
    assert done == mutations, f"mutations without an audit check: {sorted(mutations - done)}"
    assert all(SECRET_VALUE not in json.dumps(row.details_json) for row in _audit_rows(env))

    # Rejected mutations leave no entry.
    before = len(_audit_rows(env))
    assert c.post(f"{API}/jobs/{job['id']}/run", headers=h).status_code == 409
    assert c.delete(f"{API}/connectors/{src['id']}", headers=h).status_code == 409
    assert c.post(f"{API}/jobs", json={}, headers=h).status_code == 422
    assert c.patch(f"{API}/connectors/{uuid.uuid4()}", json={}, headers=h).status_code == 404
    assert len(_audit_rows(env)) == before
    with Session(env.engine) as session:
        assert verify_chain(session, DEFAULT_TENANT_ID).ok


# ----- tenant isolation -------------------------------------------------------------------


def test_every_resource_route_is_tenant_scoped(env: Env, resources: dict[str, Any]) -> None:
    """Tenant B gets 404 on every route that names a tenant-A resource, and changes nothing."""
    # An Administrator, so Admin-only routes (SaaS offboarding) reach the tenant check.
    theirs = env.headers(Role.ADMIN, tenant_id=OTHER_TENANT_ID)
    scoped = sorted(op for op in operations(env) if "{" in op[1] and op not in PLATFORM_OPERATIONS)
    assert scoped, "no resource routes found"
    for op in scoped:
        method, path = op
        url = API + path.format(**resources["ids"])
        response = env.client.request(method, url, json=_body(op, resources), headers=theirs)
        assert response.status_code == 404, (op, response.text)
        assert response.json()["code"].endswith("_NOT_FOUND"), (op, response.text)

    ids = resources["ids"]
    with Session(env.engine) as session:
        job = session.get(MigrationJob, uuid.UUID(ids["job_id"]))
        conn = session.get(ConnectorInstance, uuid.UUID(ids["connector_id"]))
        item = session.get(MigrationItem, uuid.UUID(ids["item_id"]))
        assert job is not None and job.status is JobStatus.PENDING
        assert conn is not None and conn.name.startswith("src-")
        assert conn.credential_id is None
        assert item is not None and str(item.batch_id) == ids["batch_id"]
    assert env.dispatcher.started == [] and env.store.get_flag(uuid.UUID(ids["job_id"])) is None
    assert _non_login_audit(env, OTHER_TENANT_ID) == []


def test_lists_and_cross_tenant_references_are_scoped(env: Env, resources: dict[str, Any]) -> None:
    theirs = env.headers(tenant_id=OTHER_TENANT_ID)
    their_job = create_job(env, theirs)
    (their_item,) = add_items(env, their_job["id"], [ItemStatus.DONE], tenant_id=OTHER_TENANT_ID)
    ids = resources["ids"]

    for url, total in ((f"{API}/connectors", 2), (f"{API}/jobs", 1)):
        page = env.client.get(url, headers=theirs).json()
        assert page["total"] == total
        assert ids["connector_id"] not in json.dumps(page) and ids["job_id"] not in json.dumps(page)

    base = f"{API}/jobs/{their_job['id']}"
    # Tenant-A ids under tenant B's own job.
    assert env.client.get(f"{base}/items/{ids['item_id']}", headers=theirs).status_code == 404
    assert env.client.get(f"{base}/batches/{ids['batch_id']}", headers=theirs).status_code == 404
    filtered = env.client.get(f"{base}/items?batch_id={ids['batch_id']}", headers=theirs).json()
    assert filtered["total"] == 0
    grab = env.client.post(
        f"{base}/batches", json={"name": "grab", "item_ids": [ids["item_id"]]}, headers=theirs
    )
    assert _assert_envelope(grab, 404, "ITEM_NOT_FOUND")["details"]["item_ids"] == [ids["item_id"]]

    cross = env.client.post(
        f"{API}/jobs",
        json={"source_conn": their_job["source_conn"], "dest_conn": resources["job"]["dest_conn"]},
        headers=theirs,
    )
    assert _assert_envelope(cross, 403, "TENANT_MISMATCH")["details"] == {"field": "dest_conn"}

    # And the other way round: tenant A cannot see tenant B's item or report.
    mine = resources["headers"]
    assert env.client.get(f"{base}/items/{their_item}", headers=mine).status_code == 404
    report = env.client.get(f"{API}/jobs/{ids['job_id']}/report", headers=mine).json()
    assert report["total_items"] == 1


def test_platform_settings_are_per_tenant(env: Env) -> None:
    mine = env.headers(Role.ADMIN)
    theirs = env.headers(Role.ADMIN, tenant_id=OTHER_TENANT_ID)
    saved = env.client.put(f"{API}/setup/settings", json={"tls": {"mode": "proxy"}}, headers=mine)
    assert saved.status_code == 200, saved.text
    other = env.client.get(f"{API}/setup/settings", headers=theirs).json()
    assert other["configured"] is False and other["tls"]["mode"] == "self_signed"
    assert env.client.get(f"{API}/setup/settings", headers=mine).json()["tls"]["mode"] == "proxy"


# ----- progress stream (SSE) --------------------------------------------------------------

_SSE_BODY: Final = re.compile(r"(?:event: (?:progress|gone)\ndata: \{[^\n]*\}\n\n)+")
_PROGRESS_KEYS: Final = {"job_id", "status", "counts", "total_items", "bytes_total", "bytes_done"}


def _stream(env: Env, job_id: str, headers: dict[str, str]) -> tuple[Any, list[tuple[str, Any]]]:
    with env.client.stream("GET", f"{API}/jobs/{job_id}/progress", headers=headers) as resp:
        text = resp.read().decode("utf-8")
    assert resp.status_code == 200, text
    assert _SSE_BODY.fullmatch(text), repr(text)
    events = []
    for block in text.removesuffix("\n\n").split("\n\n"):
        event_line, data_line = block.split("\n")
        events.append((event_line.removeprefix("event: "), json.loads(data_line[len("data: ") :])))
    return resp, events


def _use_progress(
    env: Env, *, max_events: int | None, on_poll: Callable[[int], None] | None = None
) -> None:
    env.app.dependency_overrides[get_progress_settings] = lambda: ProgressSettings(
        interval=0, max_events=max_events
    )
    if on_poll is None:
        return
    calls = 0

    def factory() -> Session:
        nonlocal calls
        calls += 1
        on_poll(calls)
        return env.factory()

    env.app.dependency_overrides[get_session_factory] = lambda: factory


def test_sse_wire_format(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = create_job(env, env.headers())
    add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.HELD, ItemStatus.SKIPPED])
    set_status(env, job["id"], JobStatus.RUNNING)
    resp, events = _stream(env, job["id"], headers)
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["x-request-id"]
    assert len(events) == 3
    for name, data in events:
        assert name == "progress" and set(data) == _PROGRESS_KEYS
        assert data["job_id"] == job["id"] and data["status"] == "running"
        assert set(data["counts"]) == {s.value for s in ItemStatus}
        assert data["counts"]["held"] == 1 and data["total_items"] == 3
        assert (data["bytes_total"], data["bytes_done"]) == (60, 10)


@pytest.mark.parametrize("status", list(JobStatus))
def test_stream_ends_after_a_terminal_status_or_the_event_limit(
    env: Env, status: JobStatus
) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    set_status(env, job["id"], status)
    _use_progress(env, max_events=4)
    _, events = _stream(env, job["id"], headers)
    terminal = status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
    assert len(events) == (1 if terminal else 4)
    assert all(data["status"] == status.value for _, data in events)


def test_stream_ends_when_the_job_turns_terminal(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    set_status(env, job["id"], JobStatus.RUNNING)

    def finish_on_third_poll(call: int) -> None:
        if call == 3:
            set_status(env, job["id"], JobStatus.COMPLETED)

    _use_progress(env, max_events=None, on_poll=finish_on_third_poll)
    _, events = _stream(env, job["id"], headers)
    assert [data["status"] for _, data in events] == ["running", "running", "completed"]


def test_stream_sends_gone_when_the_job_disappears(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    add_items(env, job["id"], [ItemStatus.PENDING])
    set_status(env, job["id"], JobStatus.RUNNING)
    job_id = uuid.UUID(job["id"])

    def delete_on_second_poll(call: int) -> None:
        if call == 2:
            with Session(env.engine) as session:
                session.execute(delete(MigrationItem).where(MigrationItem.job_id == job_id))
                session.execute(delete(MigrationJob).where(MigrationJob.id == job_id))
                session.commit()

    _use_progress(env, max_events=None, on_poll=delete_on_second_poll)
    _, events = _stream(env, job["id"], headers)
    assert [name for name, _ in events] == ["progress", "gone"]
    assert events[1][1] == {"job_id": job["id"]}


def test_stream_errors_are_json_envelopes_before_streaming(env: Env) -> None:
    headers = env.headers()
    missing = env.client.get(f"{API}/jobs/{uuid.uuid4()}/progress", headers=headers)
    assert missing.headers["content-type"].startswith("application/json")
    _assert_envelope(missing, 404, "JOB_NOT_FOUND")
    bad = env.client.get(f"{API}/jobs/nope/progress", headers=headers)
    _assert_envelope(bad, 422, "VALIDATION_ERROR")


def test_spa_openapi_operations_match_live_app(env: Env) -> None:
    """TypeScript checks the generated client. CI checks its routes against FastAPI."""
    path = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))

    def methods(doc: dict[str, Any]) -> set[tuple[str, str]]:
        return {
            (method, route)
            for route, operations in doc["paths"].items()
            for method in operations
            if method in {"get", "post", "put", "patch", "delete"}
        }

    assert methods(snapshot) == methods(env.app.openapi())
