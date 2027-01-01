"""RunbookService: import, export and diff Runbooks against the Platform (Req 22.3-22.8).

- :meth:`RunbookService.check` parses a Runbook and resolves its ``connectorRef`` names to
  the Tenant's connectors; problems carry their YAML path.
- :meth:`RunbookService.import_` stores the Runbook as a new version of its name and
  creates a ``pending_approval`` Migration_Plan from it (origin ``runbook``, or ``gitops``
  with the commit SHA), so nothing runs before a Plan_Approval.
- :meth:`RunbookService.diff` compares a Runbook with the Platform state: the latest stored
  version of the same name (none: everything is added).
- :meth:`RunbookService.export` turns a plan back into a Runbook.

Every change writes an Audit_Log entry; nothing here commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog, canonical_json
from ocm.db.automation import Runbook, RunbookSource
from ocm.db.models import ConnectorInstance
from ocm.db.plans import MigrationPlan, PlanOrigin
from ocm.errors import AppError
from ocm.plans.service import PlanService
from ocm.runbooks.builtin import load_builtin
from ocm.runbooks.format import (
    API_VERSION,
    DiffOp,
    RunbookDoc,
    RunbookProblem,
    RunbookSecretError,
    RunbookUnsupportedError,
    diff,
    document,
    dump,
    from_actions,
    parse,
    to_actions,
)

__all__ = ["CheckedRunbook", "RunbookService", "runbook_invalid"]

MAX_REPORTED: int = 100


def runbook_invalid(problems: Sequence[RunbookProblem]) -> AppError:
    return AppError(
        "RUNBOOK_INVALID",
        "errors.runbook.invalid",
        status_code=422,
        details={"errors": [p.as_dict() for p in problems][:MAX_REPORTED]},
    )


@dataclass(frozen=True, slots=True)
class CheckedRunbook:
    doc: RunbookDoc | None
    problems: list[RunbookProblem]
    actions: list[dict[str, Any]]


class RunbookService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._audit = AuditLog(session)

    # ----- lookups ------------------------------------------------------------------------

    def _connector_ids(self, tenant_id: uuid.UUID, names: Sequence[str]) -> dict[str, uuid.UUID]:
        rows = self._session.execute(
            select(ConnectorInstance.name, ConnectorInstance.id).where(
                ConnectorInstance.tenant_id == tenant_id, ConnectorInstance.name.in_(list(names))
            )
        ).all()
        return {r[0]: r[1] for r in rows}

    def latest(self, tenant_id: uuid.UUID, name: str) -> Runbook | None:
        return self._session.scalar(
            select(Runbook)
            .where(Runbook.tenant_id == tenant_id, Runbook.name == name)
            .order_by(Runbook.version.desc())
            .limit(1)
        )

    def state(self, tenant_id: uuid.UUID, name: str) -> tuple[Runbook | None, dict[str, Any]]:
        """The latest stored version of ``name`` and its document ({} when none)."""
        row = self.latest(tenant_id, name)
        if row is None:
            return None, {}
        parsed = parse(row.yaml_text)
        return row, document(parsed.doc) if parsed.doc is not None else {}

    # ----- operations ---------------------------------------------------------------------

    def check(self, tenant_id: uuid.UUID, text: str) -> CheckedRunbook:
        result = parse(text)
        if result.doc is None:
            return CheckedRunbook(None, result.problems, [])
        spec = result.doc.spec
        refs = {
            "/spec/source/connectorRef": spec.source.connector_ref,
            "/spec/destination/connectorRef": spec.destination.connector_ref,
        }
        found = self._connector_ids(tenant_id, list(refs.values()))
        problems = [
            RunbookProblem(path, f"connector {name!r} not found")
            for path, name in refs.items()
            if name not in found
        ]
        if spec.source.connector_ref == spec.destination.connector_ref:
            problems.append(
                RunbookProblem("/spec/destination/connectorRef", "source and destination differ")
            )
        if problems:
            return CheckedRunbook(result.doc, problems, [])
        actions = to_actions(
            result.doc,
            found[spec.source.connector_ref],
            found[spec.destination.connector_ref],
        )
        return CheckedRunbook(result.doc, [], actions)

    def diff(self, tenant_id: uuid.UUID, doc: RunbookDoc) -> tuple[Runbook | None, list[DiffOp]]:
        row, state = self.state(tenant_id, doc.metadata.name)
        return row, diff(state, document(doc))

    def import_(
        self,
        tenant_id: uuid.UUID,
        actor: str,
        text: str,
        *,
        source: RunbookSource = RunbookSource.API,
        git_commit: str | None = None,
    ) -> tuple[Runbook, MigrationPlan]:
        checked = self.check(tenant_id, text)
        if checked.doc is None or checked.problems:
            raise runbook_invalid(checked.problems)
        doc = checked.doc
        previous, ops = self.diff(tenant_id, doc)
        latest = self._session.scalar(
            select(func.max(Runbook.version)).where(
                Runbook.tenant_id == tenant_id, Runbook.name == doc.metadata.name
            )
        )
        canonical = canonical_json(document(doc))
        builtin = any(canonical_json(document(b.doc)) == canonical for b in load_builtin())
        row = Runbook(
            tenant_id=tenant_id,
            name=doc.metadata.name,
            version=(latest or 0) + 1,
            yaml_text=dump(doc),
            schema_version=API_VERSION,
            builtin=builtin,
            source=source,
            git_commit=git_commit,
            created_by=actor,
        )
        self._session.add(row)
        self._session.flush()
        self._audit.record(
            "runbook.imported",
            actor,
            tenant_id=tenant_id,
            runbook_id=str(row.id),
            name=row.name,
            version=row.version,
            previous_version=previous.version if previous else None,
            changes=len(ops),
            source=source.value,
            git_commit=git_commit,
            builtin=builtin,
        )
        plan = PlanService(self._session).create(
            tenant_id,
            actor,
            name=doc.metadata.name,
            origin=PlanOrigin.GITOPS if source is RunbookSource.GITOPS else PlanOrigin.RUNBOOK,
            actions=checked.actions,
            source_ref=f"runbook:{row.name}@{row.version}",
            summary={"runbook": row.name, "runbook_version": row.version, "changes": len(ops)},
            git_commit=git_commit,
        )
        plan.runbook_id = row.id
        self._session.flush()
        return row, plan

    def export(self, plan: MigrationPlan) -> tuple[str, str]:
        """``(name, YAML)`` of the plan as a Runbook.

        ``422 RUNBOOK_UNSUPPORTED`` when the plan has no Runbook form."""
        ids = {
            str(r[0]): r[1]
            for r in self._session.execute(
                select(ConnectorInstance.id, ConnectorInstance.name).where(
                    ConnectorInstance.tenant_id == plan.tenant_id
                )
            )
        }
        name = plan.name
        if plan.runbook_id is not None:
            stored = self._session.get(Runbook, plan.runbook_id)
            name = stored.name if stored is not None else name
        slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
        slug = "-".join(p for p in slug.split("-") if p)[:100].strip("-") or "plan"
        try:
            doc = from_actions(plan.actions_json or [], ids.get, name=slug, version=plan.version)
            return slug, dump(doc)
        except RunbookUnsupportedError as exc:
            raise AppError(
                "RUNBOOK_UNSUPPORTED",
                "errors.runbook.unsupported",
                status_code=422,
                details={"errors": [p.as_dict() for p in exc.problems][:MAX_REPORTED]},
            ) from None
        except RunbookSecretError as exc:
            raise AppError(
                "RUNBOOK_SECRET",
                "errors.runbook.secret",
                status_code=422,
                details={"paths": exc.paths[:MAX_REPORTED]},
            ) from None
