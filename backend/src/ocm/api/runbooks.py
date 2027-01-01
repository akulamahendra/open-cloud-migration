"""``/api/v1/runbooks``: Runbooks (Migration-as-Code) and GitOps (Req 22.3-22.8).

* ``GET /runbooks/schema`` is the published JSON Schema; ``GET /runbooks/builtin`` lists
  the built-in Runbooks of ``runbooks/builtin/`` (22.4).
* ``POST /runbooks/validate`` reports each problem with its YAML path (22.8);
  ``POST /runbooks/diff`` lists the add/change/remove operations against the Platform state
  (the latest stored version of the name) for review before applying (22.6).
* ``POST /runbooks`` imports a Runbook: it is stored as a new version and becomes a
  ``pending_approval`` Migration_Plan (22.3). ``GET /plans/{plan_id}/runbook`` exports a
  plan as Runbook YAML; secrets and Content are never serialized (22.5).
* ``GET/PUT /runbooks/gitops`` configure the watched repository (the deploy key is sealed
  and never returned); ``POST /runbooks/gitops/poll`` polls it now (22.7).
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.automation_schemas import (
    BuiltinRunbookOut,
    DiffOpOut,
    GitOpsOut,
    GitOpsPollOut,
    GitOpsPut,
    RunbookDetailOut,
    RunbookDiffOut,
    RunbookExportOut,
    RunbookImportOut,
    RunbookOut,
    RunbookProblemOut,
    RunbookText,
    RunbookValidationOut,
)
from ocm.api.deps import CredentialStoreProviderDep, PageDep, count_rows
from ocm.api.plans import plan_or_404, plan_out
from ocm.api.schemas import Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.credential_store import CredentialStore
from ocm.db.automation import GitOpsRepository, Runbook
from ocm.db.models import Tenant
from ocm.errors import AppError
from ocm.runbooks.builtin import load_builtin
from ocm.runbooks.format import DiffOp, json_schema
from ocm.runbooks.gitops import (
    GitClient,
    GitOpsPoller,
    SubprocessGitClient,
    validate_branch,
    validate_repository_url,
)
from ocm.runbooks.service import RunbookService, runbook_invalid
from ocm.runbooks.tasks import deploy_key

__all__ = ["get_git_client", "plan_router", "router"]

router = APIRouter(prefix="/runbooks", tags=["runbooks"])
plan_router = APIRouter(prefix="/plans", tags=["runbooks"])

Reader = Annotated[Principal, requires(Permission.PLANS_READ)]
Writer = Annotated[Principal, requires(Permission.PLANS_WRITE)]
Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]


def get_git_client() -> GitClient:
    """The Git transport of manual polls; tests replace it."""
    return SubprocessGitClient()


GitClientDep = Annotated[GitClient, Depends(get_git_client)]


def _ops(ops: list[DiffOp]) -> list[DiffOpOut]:
    return [DiffOpOut(op=o.op, path=o.path, value=o.value, before=o.before) for o in ops]


def _runbook_out(row: Runbook) -> RunbookOut:
    return RunbookOut.model_validate(row)


@router.get("/schema")
def runbook_schema(principal: Reader) -> dict[str, Any]:
    """The JSON Schema Runbooks are validated against (Req 22.3)."""
    return json_schema()


@router.get("/builtin")
def builtin_runbooks(principal: Reader) -> list[BuiltinRunbookOut]:
    return [
        BuiltinRunbookOut(name=b.name, description=b.description, yaml=b.yaml_text)
        for b in load_builtin()
    ]


@router.get("")
def list_runbooks(principal: Reader, session: SessionDep, page: PageDep) -> Page[RunbookOut]:
    stmt = select(Runbook).where(Runbook.tenant_id == principal.tenant_id)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(Runbook.name, Runbook.version.desc()).limit(page.limit).offset(page.offset)
    ).all()
    return Page(
        items=[_runbook_out(r) for r in rows], total=total, limit=page.limit, offset=page.offset
    )


@router.post("/validate")
def validate_runbook(
    principal: Writer, body: RunbookText, session: SessionDep
) -> RunbookValidationOut:
    """Check a Runbook against the schema and the Tenant's connectors (Req 22.8)."""
    checked = RunbookService(session).check(principal.tenant_id, body.yaml)
    valid = checked.doc is not None and not checked.problems
    AuditLog(session).record(
        "runbook.validated",
        principal.email,
        tenant_id=principal.tenant_id,
        name=checked.doc.metadata.name if checked.doc else None,
        valid=valid,
        errors=len(checked.problems),
    )
    session.commit()
    return RunbookValidationOut(
        valid=valid,
        name=checked.doc.metadata.name if checked.doc else None,
        errors=[RunbookProblemOut(**p.as_dict()) for p in checked.problems[:100]],
        actions=checked.actions,
    )


@router.post("/diff")
def diff_runbook(principal: Writer, body: RunbookText, session: SessionDep) -> RunbookDiffOut:
    """What applying the Runbook changes in the Platform state (Req 22.6)."""
    service = RunbookService(session)
    checked = service.check(principal.tenant_id, body.yaml)
    if checked.doc is None or checked.problems:
        raise runbook_invalid(checked.problems)
    previous, ops = service.diff(principal.tenant_id, checked.doc)
    AuditLog(session).record(
        "runbook.diffed",
        principal.email,
        tenant_id=principal.tenant_id,
        name=checked.doc.metadata.name,
        from_version=previous.version if previous else None,
        changes=len(ops),
    )
    session.commit()
    return RunbookDiffOut(
        name=checked.doc.metadata.name,
        from_version=previous.version if previous else None,
        operations=_ops(ops),
    )


@router.post("", status_code=201)
def import_runbook(principal: Writer, body: RunbookText, session: SessionDep) -> RunbookImportOut:
    """Store the Runbook and create its Migration_Plan, awaiting approval (Req 22.3)."""
    service = RunbookService(session)
    checked = service.check(principal.tenant_id, body.yaml)
    if checked.doc is None or checked.problems:
        raise runbook_invalid(checked.problems)
    _, ops = service.diff(principal.tenant_id, checked.doc)
    row, plan = service.import_(principal.tenant_id, principal.email, body.yaml)
    session.commit()
    return RunbookImportOut(
        runbook=_runbook_out(row), plan=plan_out(session, plan), operations=_ops(ops)
    )


# ----- GitOps -----------------------------------------------------------------------------


def _repo(session: Session, tenant_id: uuid.UUID) -> GitOpsRepository | None:
    return session.scalar(select(GitOpsRepository).where(GitOpsRepository.tenant_id == tenant_id))


def _gitops_out(repo: GitOpsRepository | None) -> GitOpsOut:
    if repo is None:
        return GitOpsOut(configured=False)
    return GitOpsOut(
        configured=True,
        url=repo.url,
        branch=repo.branch,
        path=repo.path,
        interval_minutes=repo.interval_minutes,
        enabled=repo.enabled,
        has_deploy_key=repo.credential_id is not None,
        last_commit=repo.last_commit,
        last_polled_at=repo.last_polled_at,
        last_error=repo.last_error,
    )


def _invalid(field: str, message: str) -> AppError:
    return AppError(
        "VALIDATION_ERROR",
        "errors.validation",
        status_code=422,
        details=[{"loc": ["body", field], "msg": message, "type": "value_error"}],
    )


@router.get("/gitops")
def get_gitops(principal: Admin, session: SessionDep) -> GitOpsOut:
    return _gitops_out(_repo(session, principal.tenant_id))


@router.put("/gitops")
def put_gitops(
    principal: Admin, body: GitOpsPut, session: SessionDep, stores: CredentialStoreProviderDep
) -> GitOpsOut:
    """Watch a repository branch for Runbook commits (Req 22.7)."""
    problem = validate_repository_url(body.url)
    if problem is not None:
        raise _invalid("url", problem)
    problem = validate_branch(body.branch)
    if problem is not None:
        raise _invalid("branch", problem)
    if ".." in body.path.split("/"):
        raise _invalid("path", "the directory must stay inside the repository")
    repo = _repo(session, principal.tenant_id)
    if repo is None:
        repo = GitOpsRepository(id=uuid.uuid4(), tenant_id=principal.tenant_id)
        session.add(repo)
    changed_url = repo.url != body.url.strip() or repo.branch != body.branch
    repo.url = body.url.strip()
    repo.branch = body.branch
    repo.path = body.path.strip("/")
    repo.interval_minutes = body.interval_minutes
    repo.enabled = body.enabled
    repo.updated_by = principal.email
    if changed_url:
        repo.last_commit = None
    key_changed = False
    if body.deploy_key is not None:
        store = stores()
        tenant = session.get(Tenant, principal.tenant_id)
        if tenant is None:
            raise AppError("TENANT_NOT_FOUND", "errors.tenant_not_found", status_code=404)
        plaintext = json.dumps({"deploy_key": body.deploy_key.get_secret_value()}).encode()
        credential = store.seal(tenant, repo.id, plaintext)
        session.add(credential)
        session.flush()
        repo.credential_id = credential.id
        key_changed = True
    session.flush()
    AuditLog(session).record(
        "gitops.updated",
        principal.email,
        tenant_id=principal.tenant_id,
        repository_id=str(repo.id),
        url=repo.url,
        branch=repo.branch,
        path=repo.path,
        interval_minutes=repo.interval_minutes,
        enabled=repo.enabled,
        deploy_key_changed=key_changed,
    )
    session.commit()
    return _gitops_out(repo)


@router.post("/gitops/poll")
def poll_gitops(
    principal: Admin,
    session: SessionDep,
    client: GitClientDep,
    stores: CredentialStoreProviderDep,
) -> GitOpsPollOut:
    """Poll the repository now; changed Runbooks become pending plans (Req 22.7)."""
    repo = _repo(session, principal.tenant_id)
    if repo is None:
        raise AppError("GITOPS_NOT_CONFIGURED", "errors.gitops.not_configured", status_code=404)
    store: CredentialStore | None = stores() if repo.credential_id is not None else None
    result = GitOpsPoller(session, client).poll(
        repo, deploy_key(session, repo, store), actor=principal.email
    )
    session.commit()
    return GitOpsPollOut(
        commit=result.commit,
        changed=result.changed,
        imported=result.imported,
        invalid=result.invalid,
        unchanged=result.unchanged,
        error=result.error,
    )


@router.get("/{runbook_id}")
def get_runbook(principal: Reader, runbook_id: uuid.UUID, session: SessionDep) -> RunbookDetailOut:
    row = session.get(Runbook, runbook_id)
    if row is None or row.tenant_id != principal.tenant_id:
        raise AppError("RUNBOOK_NOT_FOUND", "errors.runbook.not_found", status_code=404)
    return RunbookDetailOut(**_runbook_out(row).model_dump(), yaml=row.yaml_text)


@plan_router.get("/{plan_id}/runbook")
def export_plan_runbook(
    principal: Reader, plan_id: uuid.UUID, session: SessionDep
) -> RunbookExportOut:
    """The plan as Runbook YAML: connectors by name, no secrets or Content (Req 22.3, 22.5)."""
    plan = plan_or_404(session, principal, plan_id)
    name, text = RunbookService(session).export(plan)
    return RunbookExportOut(plan_id=plan.id, name=name, yaml=text)
