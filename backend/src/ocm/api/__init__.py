"""Versioned REST API ``/api/v1`` (Req 22.1).

Every route declares its permission with :func:`ocm.auth.registry.requires`, every query is
scoped to the caller's Tenant, and every mutation writes an Audit_Log entry in the same
transaction.
"""

from __future__ import annotations

from fastapi import APIRouter

from ocm.api import (
    ai,
    assistant,
    compliance,
    connectors,
    items,
    jobs,
    mappings,
    plans,
    plugins,
    progress,
    reports,
    rollback,
    runbooks,
    saas,
    schedules,
    self_healing,
    setup,
    wizard,
)

__all__ = ["API_PREFIX", "router"]

API_PREFIX = "/api/v1"

router = APIRouter(prefix=API_PREFIX)
router.include_router(connectors.router)
router.include_router(jobs.router)
router.include_router(items.router)
router.include_router(mappings.router)
router.include_router(rollback.router)
router.include_router(schedules.router)
router.include_router(progress.router)
router.include_router(setup.router)
router.include_router(plugins.router)
router.include_router(reports.router)
router.include_router(compliance.audit_router)
router.include_router(compliance.residency_router)
router.include_router(saas.router)
router.include_router(plans.router)
router.include_router(ai.router)
router.include_router(ai.job_router)
router.include_router(wizard.router)
router.include_router(runbooks.router)
router.include_router(runbooks.plan_router)
router.include_router(self_healing.router)
router.include_router(self_healing.job_router)
router.include_router(assistant.router)
