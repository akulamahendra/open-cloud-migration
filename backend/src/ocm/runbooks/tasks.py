"""Celery task of the GitOpsPoller (Req 22.7): polls every repository that is due."""

from __future__ import annotations

import json

import structlog
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.credential_store import CredentialStore, CredentialStoreError
from ocm.db.automation import GitOpsRepository
from ocm.db.models import Credential, Tenant
from ocm.db.session import get_engine
from ocm.engine.retry import utcnow
from ocm.runbooks.gitops import GitOpsPoller, SubprocessGitClient, due_repositories

__all__ = ["deploy_key", "gitops_poll"]

_log = structlog.get_logger(__name__)


def deploy_key(
    session: Session, repo: GitOpsRepository, store: CredentialStore | None
) -> str | None:
    """The repository's deploy key from the Credential_Store (None without one)."""
    if repo.credential_id is None or store is None:
        return None
    credential = session.get(Credential, repo.credential_id)
    tenant = session.get(Tenant, repo.tenant_id)
    if credential is None or tenant is None:
        return None
    data = json.loads(store.open(tenant, repo.id, credential).decode("utf-8"))
    key = data.get("deploy_key")
    return key if isinstance(key, str) else None


@celery_app.task(name="ocm.runbooks.gitops_poll")
def gitops_poll() -> int:
    try:
        store: CredentialStore | None = CredentialStore.from_environment()
    except CredentialStoreError:
        store = None
    polled = 0
    with Session(get_engine()) as session:
        for repo in due_repositories(session, utcnow()):
            try:
                key = deploy_key(session, repo, store)
                GitOpsPoller(session, SubprocessGitClient()).poll(repo, key)
                session.commit()
                polled += 1
            except Exception:
                session.rollback()
                _log.exception("gitops_poll_error", repository_id=str(repo.id))
    return polled
