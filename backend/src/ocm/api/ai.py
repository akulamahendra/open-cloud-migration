"""AI_Assistant routes (Req 18-20): settings, status, and the AI features.

Settings (Administrators, ``settings:manage``):

* ``GET/PUT /ai/allowlist``: the Metadata_Allowlist; every save is a new version (18.8).
  Content field names are refused (``422 ALLOWLIST_INVALID``, 18.4).
* ``GET/PUT /ai/providers``: LLM_Provider settings. Enabling OpenAI or Anthropic needs an
  API key and ``confirm_fields`` covering the allowlist fields shown to the Administrator;
  otherwise ``409 CONFIRMATION_REQUIRED`` returns those fields for the confirmation (19.3).

Features (``plans:write``) send metadata through the AI_Gateway and change no state, except
``POST /jobs/{job_id}/ai/plan``, which stores the proposal as a ``pending_approval``
Migration_Plan. With no reachable provider they answer ``503 AI_UNAVAILABLE`` (19.4);
the plan route then uses the RuleBasedPlanner unless ``fallback`` is false (21.9).
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.ai.allowlist import CONTENT_DENYLIST, AllowlistStore, InvalidAllowlistError
from ocm.ai.features import (
    DirectoryUser,
    FailedItem,
    diagnose_failures,
    draft_job_from_text,
    optimize_schedule,
    propose_plan,
    propose_user_mappings,
)
from ocm.ai.gateway import AIGateway, AITask, AIUnavailableError
from ocm.ai.router import (
    EXTERNAL_PROVIDERS,
    LLMRouter,
    ProviderFactory,
    build_provider,
    load_provider_settings,
)
from ocm.api.ai_schemas import (
    AIStatusOut,
    AllowlistOut,
    AllowlistPut,
    DiagnosisGroupOut,
    DiagnosisOut,
    JobDraftIn,
    JobDraftOut,
    MappingProposalOut,
    MappingProposalsOut,
    PlanProposeIn,
    ProviderOut,
    ProviderPut,
    ProvidersOut,
    ScheduleOptimizeIn,
    ScheduleProposalOut,
    ScheduleWindowOut,
)
from ocm.api.deps import CredentialStoreProviderDep, job_or_404
from ocm.api.plan_schemas import PlanOut
from ocm.api.plans import plan_out
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.config import get_settings
from ocm.credential_store import CredentialStore
from ocm.db.ai import LLMProviderConfig
from ocm.db.mapping import DirectoryKind, DirectoryRecord
from ocm.db.models import ConnectorInstance, ItemStatus, MigrationItem, MigrationJob, Tenant
from ocm.db.plans import PlanOrigin
from ocm.db.scheduling import ConcurrencyEvent
from ocm.engine.retry import utcnow
from ocm.errors import AppError
from ocm.plans.planner import RuleBasedPlanner, default_start, owner_stats, plan_actions
from ocm.plans.service import PlanService

__all__ = ["get_llm_provider_factory", "job_router", "router"]

router = APIRouter(prefix="/ai", tags=["ai"])
job_router = APIRouter(prefix="/jobs/{job_id}/ai", tags=["ai"])

Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]
Reader = Annotated[Principal, requires(Permission.PLANS_READ)]
Writer = Annotated[Principal, requires(Permission.PLANS_WRITE)]

MAX_DIRECTORY: Final = 1000
MAX_FAILED: Final = 10_000
MAX_ATTRIBUTES: Final = 20
MAX_GROUP_IDS: Final = 100


def get_llm_provider_factory() -> ProviderFactory:
    """Builds provider clients; tests replace it with recorded fakes."""
    return build_provider


FactoryDep = Annotated[ProviderFactory, Depends(get_llm_provider_factory)]


def _store(stores: CredentialStoreProviderDep) -> CredentialStore | None:
    try:
        return stores()
    except AppError:
        return None  # no KEK: external providers have no usable key


def _gateway(
    session: Session, factory: ProviderFactory, store: CredentialStore | None
) -> AIGateway:
    return AIGateway(session, LLMRouter(session, store, factory))


def _zone(tz: str) -> str:
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise AppError(
            "VALIDATION_ERROR",
            "errors.validation",
            status_code=422,
            details=[{"loc": ["body", "tz"], "msg": "unknown time zone", "type": "value_error"}],
        ) from None
    return tz


# ----- status and settings ----------------------------------------------------------------


@router.get("/status")
def ai_status(
    principal: Reader,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> AIStatusOut:
    """The provider AI requests would use and whether it answers (Req 18.7, 19.4)."""
    enabled = get_settings().ai_enabled
    allow = AllowlistStore(session).active(principal.tenant_id)
    config = LLMRouter(session, _store(stores), factory).choose(principal.tenant_id, allow.fields)
    if config is None:
        return AIStatusOut(
            enabled=enabled,
            available=False,
            provider=None,
            external=False,
            model=None,
            region=None,
            reachable=None,
        )
    reachable = factory(config).ping()
    return AIStatusOut(
        enabled=enabled,
        available=reachable,
        provider=config.provider,
        external=config.external,
        model=config.model,
        region=config.region,
        reachable=reachable,
    )


def _allowlist_out(session: Session, tenant_id: uuid.UUID) -> AllowlistOut:
    active = AllowlistStore(session).active(tenant_id)
    return AllowlistOut(
        version=active.version,
        fields=sorted(active.fields),
        max_len=active.max_len,
        denylist=sorted(CONTENT_DENYLIST),
    )


@router.get("/allowlist")
def get_allowlist(principal: Admin, session: SessionDep) -> AllowlistOut:
    return _allowlist_out(session, principal.tenant_id)


@router.put("/allowlist")
def put_allowlist(principal: Admin, body: AllowlistPut, session: SessionDep) -> AllowlistOut:
    """Save a new allowlist version (Req 18.8); Content names are refused (18.4)."""
    try:
        AllowlistStore(session).save(
            principal.tenant_id, body.fields, body.max_len, actor=principal.email
        )
    except InvalidAllowlistError as exc:
        raise AppError(
            "ALLOWLIST_INVALID",
            "errors.ai.allowlist_invalid",
            status_code=422,
            details={"field": exc.field, "reason": str(exc)},
        ) from None
    session.commit()
    return _allowlist_out(session, principal.tenant_id)


def _providers_out(
    session: Session, tenant_id: uuid.UUID, store: CredentialStore | None, factory: ProviderFactory
) -> ProvidersOut:
    allow = AllowlistStore(session).active(tenant_id)
    rows = {
        r.provider: r
        for r in session.scalars(
            select(LLMProviderConfig).where(LLMProviderConfig.tenant_id == tenant_id)
        )
    }
    chosen = LLMRouter(session, store, factory).choose(tenant_id, allow.fields)
    providers = []
    for config in load_provider_settings(session, tenant_id, with_keys=False):
        row = rows.get(config.provider)
        providers.append(
            ProviderOut(
                provider=config.provider,
                enabled=config.enabled,
                external=config.external,
                model=config.model,
                base_url=config.base_url,
                region=config.region,
                has_api_key=row is not None and row.credential_id is not None,
                confirmed_fields=sorted(config.confirmed_fields),
                confirmation_current=(not config.external)
                or allow.fields <= config.confirmed_fields,
                selected=chosen is not None and chosen.provider is config.provider,
            )
        )
    return ProvidersOut(
        allowlist_version=allow.version,
        allowlist_fields=sorted(allow.fields),
        providers=providers,
    )


@router.get("/providers")
def get_providers(
    principal: Admin,
    session: SessionDep,
    stores: CredentialStoreProviderDep,
    factory: FactoryDep,
) -> ProvidersOut:
    return _providers_out(session, principal.tenant_id, _store(stores), factory)


@router.put("/providers")
def put_provider(
    principal: Admin,
    body: ProviderPut,
    session: SessionDep,
    stores: CredentialStoreProviderDep,
    factory: FactoryDep,
) -> ProvidersOut:
    """Configure one provider; enabling an external one needs the confirmation (19.2-19.3)."""
    row = session.scalar(
        select(LLMProviderConfig).where(
            LLMProviderConfig.tenant_id == principal.tenant_id,
            LLMProviderConfig.provider == body.provider,
        )
    )
    if row is None:
        row = LLMProviderConfig(
            id=uuid.uuid4(),
            tenant_id=principal.tenant_id,
            provider=body.provider,
            enabled=False,
            confirmed_fields_json=[],
            updated_by=principal.email,
        )
        session.add(row)
    external = body.provider in EXTERNAL_PROVIDERS
    allow = AllowlistStore(session).active(principal.tenant_id)
    if external and body.enabled:
        if body.api_key is None and row.credential_id is None:
            raise AppError(
                "API_KEY_REQUIRED",
                "errors.ai.api_key_required",
                status_code=422,
                details={"provider": body.provider.value},
            )
        if body.confirm_fields is None or not allow.fields <= set(body.confirm_fields):
            raise AppError(
                "CONFIRMATION_REQUIRED",
                "errors.ai.confirmation_required",
                status_code=409,
                details={"provider": body.provider.value, "fields": sorted(allow.fields)},
            )
        row.confirmed_fields_json = sorted(allow.fields)
    elif external:
        row.confirmed_fields_json = []  # re-enabling asks again

    key_changed = False
    if body.api_key is not None:
        store = stores()  # 503 CREDENTIAL_STORE_UNAVAILABLE without a KEK
        tenant = session.get(Tenant, principal.tenant_id)
        if tenant is None:
            raise AppError("TENANT_NOT_FOUND", "errors.tenant_not_found", status_code=404)
        plaintext = json.dumps({"api_key": body.api_key.get_secret_value()}).encode("utf-8")
        credential = store.seal(tenant, row.id, plaintext)
        session.add(credential)
        session.flush()
        row.credential_id = credential.id
        key_changed = True
    row.enabled = body.enabled
    for name in ("model", "base_url", "region"):
        if name in body.model_fields_set:
            setattr(row, name, getattr(body, name))
    row.updated_by = principal.email
    session.flush()
    AuditLog(session).record(
        "ai.provider_updated",
        principal.email,
        tenant_id=principal.tenant_id,
        provider=body.provider.value,
        enabled=body.enabled,
        model=row.model,
        base_url=row.base_url,
        region=row.region,
        api_key_changed=key_changed,
        confirmed_fields=list(row.confirmed_fields_json or []),
        allowlist_version=allow.version,
    )
    session.commit()
    return _providers_out(session, principal.tenant_id, _store(stores), factory)


# ----- features ---------------------------------------------------------------------------


def _directory(session: Session, job: MigrationJob, connector_id: uuid.UUID) -> list[DirectoryUser]:
    rows = session.scalars(
        select(DirectoryRecord)
        .where(
            DirectoryRecord.tenant_id == job.tenant_id,
            DirectoryRecord.connector_id == connector_id,
            DirectoryRecord.kind == DirectoryKind.USER,
            DirectoryRecord.active.is_(True),
        )
        .order_by(DirectoryRecord.principal_id)
        .limit(MAX_DIRECTORY)
    ).all()
    return [
        DirectoryUser(
            id=r.principal_id,
            email=r.email,
            display_name=r.display_name,
            attributes=tuple(sorted((r.extra_json or {}).items()))[:MAX_ATTRIBUTES],
        )
        for r in rows
    ]


@job_router.post("/user-mappings")
def ai_user_mappings(
    principal: Writer,
    job_id: uuid.UUID,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> MappingProposalsOut:
    """Proposals for source users exact email matching left unmatched (Req 20.1)."""
    job = job_or_404(session, principal, job_id)
    source = _directory(session, job, job.source_conn)
    dest = _directory(session, job, job.dest_conn)
    proposals, matched, response = propose_user_mappings(
        _gateway(session, factory, _store(stores)), principal, source, dest
    )
    return MappingProposalsOut(
        provider=response.provider if response else None,
        exact_matches=len(matched),
        unmatched=len(source) - len(matched),
        proposals=[
            MappingProposalOut(
                source_id=p.source_id,
                source_email=p.source_email,
                dest_id=p.dest_id,
                dest_email=p.dest_email,
                confidence=p.confidence,
            )
            for p in proposals
        ],
    )


@job_router.post("/diagnosis")
def ai_diagnosis(
    principal: Writer,
    job_id: uuid.UUID,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> DiagnosisOut:
    """Failed items grouped by error code and pattern, with a diagnosis each (Req 20.4)."""
    job = job_or_404(session, principal, job_id)
    rows = session.execute(
        select(
            MigrationItem.id,
            MigrationItem.error_code,
            MigrationItem.source_path,
            MigrationItem.size,
        )
        .where(MigrationItem.job_id == job.id, MigrationItem.status == ItemStatus.FAILED)
        .order_by(MigrationItem.source_path, MigrationItem.id)
        .limit(MAX_FAILED)
    ).all()
    items = [FailedItem(r[0], r[1], r[2], r[3]) for r in rows]
    groups, response = diagnose_failures(
        _gateway(session, factory, _store(stores)), principal, items
    )
    return DiagnosisOut(
        provider=response.provider if response else None,
        failed_items=len(items),
        groups=[
            DiagnosisGroupOut(
                group_id=g.group_id,
                error_code=g.error_code,
                pattern=g.pattern,
                count=len(g.item_ids),
                item_ids=g.item_ids[:MAX_GROUP_IDS],
                total_size=g.total_size,
                sample_paths=g.sample_paths,
                diagnosis=g.diagnosis,
                action=g.action,
            )
            for g in groups
        ],
    )


@job_router.post("/schedule")
def ai_schedule(
    principal: Writer,
    job_id: uuid.UUID,
    body: ScheduleOptimizeIn,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> ScheduleProposalOut:
    """Windows and concurrency from the job's rate-limit history (Req 20.5)."""
    job = job_or_404(session, principal, job_id)
    tz = _zone(body.tz)
    zone = ZoneInfo(tz)
    events = session.execute(
        select(ConcurrencyEvent.ts, ConcurrencyEvent.trigger)
        .where(ConcurrencyEvent.job_id == job.id)
        .order_by(ConcurrencyEvent.ts.desc())
        .limit(10_000)
    ).all()
    limited: Counter[int] = Counter()
    quiet: Counter[int] = Counter()
    for ts, trigger in events:
        stamp = ts if ts.tzinfo else ts.replace(tzinfo=ZoneInfo("UTC"))
        (limited if trigger == "rate_limit" else quiet)[stamp.astimezone(zone).hour] += 1
    response = optimize_schedule(
        _gateway(session, factory, _store(stores)),
        principal,
        tz=tz,
        concurrency=(job.concurrency_min, job.concurrency_max),
        rate_limits_by_hour=dict(limited),
        quiet_by_hour=dict(quiet),
    )
    out = response.output
    return ScheduleProposalOut(
        provider=response.provider,
        tz=tz,
        windows=[ScheduleWindowOut(start=w.start, end=w.end, days=w.days) for w in out.windows],
        concurrency_min=out.concurrency_min,
        concurrency_max=out.concurrency_max,
        rationale=out.rationale,
    )


class ColumnSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,126}$")
    native_type: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_(), ]{0,63}$")


class SchemaInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_engine: Literal["postgresql", "mysql", "sqlserver", "mongodb"]
    columns: list[ColumnSpec] = Field(min_length=1, max_length=256)


class SchemaAdvice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mappings: dict[
        str,
        Literal[
            "integer",
            "bigint",
            "string",
            "text",
            "decimal",
            "date",
            "timestamp",
            "boolean",
            "binary",
            "uuid",
            "manual",
        ],
    ]


@router.post("/schema-mapping")
def schema_mapping(
    principal: Writer,
    body: SchemaInput,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> SchemaAdvice:
    """Advisory type map only. No rows, connection strings or executable SQL."""
    names = {c.name for c in body.columns}
    if len(names) != len(body.columns):
        raise AppError("DUPLICATE_COLUMN", "errors.validation", status_code=422)
    task = AITask(
        name="schema_mapping",
        instructions="Map each column to a target type. Use manual for ambiguous or lossy casts.",
        output_model=SchemaAdvice,
        check=lambda out: (
            [] if set(out.mappings) == names else ["Expected exactly one mapping per source column"]
        ),
    )
    return _gateway(session, factory, _store(stores)).send(task, body, principal).output


@router.post("/job-draft")
def ai_job_draft(
    principal: Writer,
    body: JobDraftIn,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> JobDraftOut:
    """A Migration_Job draft from a description, for review and editing (Req 20.6)."""
    connectors = session.execute(
        select(ConnectorInstance.id, ConnectorInstance.name, ConnectorInstance.type)
        .where(ConnectorInstance.tenant_id == principal.tenant_id)
        .order_by(ConnectorInstance.name)
        .limit(200)
    ).all()
    response = draft_job_from_text(
        _gateway(session, factory, _store(stores)),
        principal,
        body.description,
        [(r[0], r[1], r[2]) for r in connectors],
    )
    return JobDraftOut(provider=response.provider, draft=response.output.model_dump(mode="json"))


@job_router.post("/plan", status_code=201)
def ai_plan(
    principal: Writer,
    job_id: uuid.UUID,
    body: PlanProposeIn,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> PlanOut:
    """Propose Batches, duration, risks and the pass schedule as a Migration_Plan (20.3)."""
    job = job_or_404(session, principal, job_id)
    tz = _zone(body.tz)
    scope = owner_stats(session, job)
    start = body.start_at or default_start(utcnow(), tz)
    try:
        proposal, _ = propose_plan(
            _gateway(session, factory, _store(stores)),
            principal,
            scope,
            start=start,
            tz=tz,
            workers=body.workers,
        )
        origin = PlanOrigin.AI
    except AIUnavailableError:
        if not body.fallback:
            raise
        proposal = RuleBasedPlanner().propose(scope, start, tz, workers=body.workers)
        origin = PlanOrigin.MANUAL
    plan = PlanService(session).create(
        principal.tenant_id,
        principal.email,
        name=body.name or f"Plan for job {job.id}",
        origin=origin,
        actions=plan_actions(job.id, proposal, ai=origin is PlanOrigin.AI),
        source_ref=f"job:{job.id}",
        summary=proposal.summary(),
        estimate={"duration_s": proposal.duration_s},
    )
    session.commit()
    return plan_out(session, plan)
