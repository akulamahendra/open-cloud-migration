"""Celery task of the self-healing loop (design: Self-healing loop).

The engine's failure hand-off sends ``ocm.healing.remediate`` for every item that ends
``failed``; the task runs :class:`~ocm.healing.controller.SelfHealingController` and, when
an action re-queued the item, asks the dispatcher to claim it.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy.orm import Session

from ocm.ai.gateway import AIGateway
from ocm.ai.router import LLMRouter, build_provider
from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.credential_store import CredentialStore, CredentialStoreError
from ocm.db.session import get_engine
from ocm.engine.retry import HandoffEvent
from ocm.healing.classifier import ErrorClassifier
from ocm.healing.controller import SelfHealingController

__all__ = ["remediate"]

_log = structlog.get_logger(__name__)


def _credential_store() -> CredentialStore | None:
    try:
        return CredentialStore.from_environment()
    except CredentialStoreError:
        return None


@celery_app.task(name="ocm.healing.remediate")
def remediate(
    tenant_id: str, job_id: str, item_id: str, attempt: int, error_code: str | None
) -> dict[str, object]:
    event = HandoffEvent(
        uuid.UUID(tenant_id), uuid.UUID(job_id), uuid.UUID(item_id), attempt, error_code
    )
    with Session(get_engine()) as session:
        gateway = None
        if get_settings().ai_enabled:
            gateway = AIGateway(session, LLMRouter(session, _credential_store(), build_provider))
        outcome = SelfHealingController(session, ErrorClassifier(gateway)).handle(event)
        session.commit()
    if outcome.status == "executed":
        celery_app.send_task("ocm.engine.dispatch", args=(job_id,))
    _log.info(
        "self_healing",
        job_id=job_id,
        item_id=item_id,
        status=outcome.status,
        reason=outcome.reason,
        action=outcome.action,
    )
    return {"status": outcome.status, "reason": outcome.reason, "action": outcome.action}
