"""Phase 6 properties: reports (26), validation (28), residency (29), audit export (30),
retention (31), and cost estimate (47)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ocm.ai.router import ProviderSettings, select_provider
from ocm.audit import AuditLog, export_entries, verify_chain
from ocm.compliance.residency import (
    JobRouter,
    StaticWorkerRegistry,
    assign_region,
    queue_for,
    regions_from_queues,
)
from ocm.compliance.retention import RETAINED_JOB_STATUSES, purge_item_metadata, run_retention
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Permission
from ocm.cost import GB, CostEstimator, Estimate, EstimateInputs, Throughput
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.ai import LLMProviderName
from ocm.db.compliance import (
    Report,
    ReportKind,
    ResidencyPolicy,
    ValidationOutcome,
    ValidationResult,
    ValidationRun,
)
from ocm.db.models import (
    ConnectorInstance,
    ItemStatus,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    WriteAction,
    WriteRecord,
)
from ocm.db.permissions import PermissionOutcome, PermissionRecord, PrincipalKind
from ocm.db.scheduling import ConcurrencyEvent
from ocm.engine.validation import run_validation
from ocm.reports.export import cell, parse_csv, to_csv
from ocm.reports.service import ITEM_COLUMNS, item_rows, job_summary
from tests.engine_harness import memory_engine

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _job(
    session: Session, *, status: JobStatus = JobStatus.RUNNING, **options: object
) -> MigrationJob:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"c-{uuid.uuid4()}", type="fake")
        for _ in range(2)
    ]
    session.add_all(conns)
    session.flush()
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.STORAGE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
        status=status,
        options_json=dict(options),
    )
    session.add(job)
    session.flush()
    return job


# ----- Property 26: report aggregates and CSV round trip ----------------------------------

TEXT = st.text(st.characters(codec="utf-8", exclude_characters="\x00"), max_size=12)


@settings(max_examples=40, deadline=None)
@given(
    items=st.lists(
        st.tuples(
            st.sampled_from(list(ItemStatus)),
            st.none() | st.integers(0, 10**12),
            TEXT,
            st.none() | TEXT,
            st.none() | st.sampled_from(["PATH_TOO_LONG", "=cmd", "-1", "UNKNOWN"]),
        ),
        max_size=12,
    )
)
def test_report_aggregates_equal_item_sums_and_csv_round_trips(
    items: list[tuple[ItemStatus, int | None, str, str | None, str | None]],
) -> None:
    engine = memory_engine()
    with Session(engine) as session:
        job = _job(session)
        for n, (status, size, path, dest, error) in enumerate(items):
            session.add(
                MigrationItem(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    source_id=f"s{n}",
                    source_path="/" + path,
                    dest_path=dest,
                    type="file",
                    size=size,
                    status=status,
                    error_code=error,
                )
            )
        session.commit()
        summary = job_summary(session, job)
        for status in ItemStatus:
            assert summary["counts"][status.value] == sum(1 for i in items if i[0] is status)
        assert summary["total_items"] == len(items)
        assert summary["bytes_total"] == sum(i[1] or 0 for i in items)
        assert summary["bytes_transferred"] == sum(
            i[1] or 0 for i in items if i[0] is ItemStatus.DONE
        )
        rows = list(item_rows(session, job, page_size=5))
        assert len(rows) == len(items)
        table = [[r[c] for c in ITEM_COLUMNS] for r in rows]
        header, parsed = parse_csv(to_csv(ITEM_COLUMNS, table))
        assert header == list(ITEM_COLUMNS)
        assert parsed == [[cell(v) for v in row] for row in table]
    engine.dispose()


# ----- Property 28: validation classification and bounded re-queue ------------------------

KINDS = ("match", "missing", "size", "hash", "perm", "structure")


@settings(max_examples=40, deadline=None)
@given(
    cases=st.lists(
        st.tuples(st.sampled_from(KINDS), st.integers(0, 3), st.integers(1, 50)), max_size=10
    ),
    auto_retry=st.booleans(),
    retries=st.integers(0, 3),
)
def test_validation_partitions_the_scope_and_requeues_within_the_limit(
    cases: list[tuple[str, int, int]], auto_retry: bool, retries: int
) -> None:
    engine = memory_engine()
    dest = FakeStorage()
    folder = dest.add_container("folder")
    expected: dict[str, ValidationOutcome] = {}
    with Session(engine) as session:
        job = _job(
            session,
            status=JobStatus.COMPLETED,
            validation={"auto_retry": auto_retry, "retries": retries},
        )
        parent = MigrationItem(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=job.id,
            source_id="parent",
            source_path="/folder",
            dest_id=folder.source_id,
            type="folder",
            status=ItemStatus.SKIPPED,  # outside the validated scope; only maps the parent
        )
        session.add(parent)
        for n, (kind, attempts, size) in enumerate(cases):
            data = b"x" * size
            target = dest.add_item(
                f"f{n}", data, "root" if kind == "structure" else folder.source_id
            )
            digest = hashlib.sha256(data).hexdigest()
            item = MigrationItem(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=job.id,
                source_id=f"s{n}",
                source_parent_id="parent",
                source_path=f"/folder/f{n}",
                source_meta_json={"hash_algorithm": "sha256"},
                dest_id=f"gone-{n}" if kind == "missing" else target.source_id,
                type="file",
                size=size + 1 if kind == "size" else size,
                source_hash="0" * 64 if kind == "hash" else digest,
                status=ItemStatus.DONE,
                validation_attempts=attempts,
            )
            session.add(item)
            session.flush()
            if kind in ("perm", "match"):
                session.add(
                    PermissionRecord(
                        tenant_id=DEFAULT_TENANT_ID,
                        job_id=job.id,
                        item_id=item.id,
                        principal="ann@src.example",
                        principal_type=PrincipalKind.USER,
                        dest_principal="Ann@dst.example",
                        source_role="writer",
                        dest_role="writer",
                        outcome=PermissionOutcome.APPLIED,
                    )
                )
                if kind == "match":
                    dest.set_permissions(
                        target.source_id, [Permission("ann@dst.example", "writer")]
                    )
            expected[f"s{n}"] = (
                ValidationOutcome.MATCHED
                if kind == "match"
                else ValidationOutcome.MISSING
                if kind == "missing"
                else ValidationOutcome.MISMATCHED
            )
        run = ValidationRun(
            tenant_id=DEFAULT_TENANT_ID, job_id=job.id, requested_by="t", summary_json={}
        )
        session.add(run)
        session.commit()
        run_id, job_id = run.id, job.id

    with Session(engine, expire_on_commit=False) as session:
        done = asyncio.run(run_validation(session, run_id, dest))
        assert done.matched + done.mismatched + done.missing == len(cases)
        results = session.execute(
            select(MigrationItem.source_id, ValidationResult.outcome, ValidationResult.requeued)
            .join(MigrationItem, MigrationItem.id == ValidationResult.item_id)
            .where(ValidationResult.run_id == run_id)
        ).all()
        assert sorted(r[0] for r in results) == sorted(expected)  # a partition of the scope
        for source_id, outcome, requeued in results:
            assert outcome is expected[source_id], source_id
            n = int(source_id[1:])
            should = (
                auto_retry and outcome is not ValidationOutcome.MATCHED and cases[n][1] < retries
            )
            assert requeued is should
            row = session.scalar(select(MigrationItem).where(MigrationItem.source_id == source_id))
            assert row is not None
            if should:
                assert row.status is ItemStatus.PENDING
                assert row.validation_attempts == cases[n][1] + 1
            else:
                assert row.status is ItemStatus.DONE
                assert row.validation_attempts == cases[n][1]
            assert row.validation_attempts <= max(retries, cases[n][1])
        finished = session.get(MigrationJob, job_id)
        assert finished is not None
        assert (finished.status is JobStatus.RUNNING) is (done.requeued > 0)
    engine.dispose()


# ----- Property 29: residency routing -----------------------------------------------------

REGIONS = st.sampled_from(["eu-west", "eu-central", "us-east", "ap-south"])


@settings(max_examples=200, deadline=None)
@given(
    allowed=st.none() | st.lists(REGIONS, min_size=1, max_size=4, unique=True),
    workers=st.frozensets(REGIONS),
)
def test_jobs_route_only_to_permitted_regions_with_workers(
    allowed: list[str] | None, workers: frozenset[str]
) -> None:
    decision = JobRouter().route(allowed, workers)
    if allowed is None:
        assert decision.region is None and not decision.blocked
        return
    permitted = set(allowed) & workers
    assert decision.blocked is (not permitted)
    if permitted:
        assert decision.region in permitted
        assert decision.region == next(r for r in allowed if r in workers)  # policy order
        assert decision.queue == queue_for(decision.region)
    else:
        assert decision.region is None


@settings(max_examples=30, deadline=None)
@given(
    allowed=st.none() | st.lists(REGIONS, min_size=1, max_size=3, unique=True),
    workers=st.frozensets(REGIONS),
)
def test_assign_region_stores_the_route_on_the_job(
    allowed: list[str] | None, workers: frozenset[str]
) -> None:
    engine = memory_engine()
    with Session(engine) as session:
        if allowed is not None:
            session.add(
                ResidencyPolicy(
                    tenant_id=DEFAULT_TENANT_ID, allowed_regions=allowed, updated_by="t"
                )
            )
        job = _job(session, status=JobStatus.PENDING)
        decision = assign_region(session, job, StaticWorkerRegistry(workers))
        if decision.blocked:
            assert job.region is None
        else:
            assert job.region == decision.region
            assert job.region is None or (allowed is not None and job.region in allowed)
    engine.dispose()


_PROVIDER_FIELDS = frozenset({"a.b", "c"})


@st.composite
def _provider_settings(draw: st.DrawFn) -> list[ProviderSettings]:
    configs = []
    for name in LLMProviderName:
        external = name is not LLMProviderName.OLLAMA
        configs.append(
            ProviderSettings(
                name,
                enabled=draw(st.booleans()),
                model="m",
                base_url="http://llm.invalid",
                region=draw(st.none() | REGIONS),
                api_key=draw(st.none() | st.just("k")) if external else None,
                confirmed_fields=draw(
                    st.sampled_from([frozenset(), frozenset({"c"}), _PROVIDER_FIELDS])
                )
                if external
                else frozenset(),
            )
        )
    return configs


@settings(max_examples=200, deadline=None)
@given(
    allowed=st.none() | st.lists(REGIONS, min_size=1, max_size=4, unique=True),
    configs=_provider_settings(),
)
def test_ai_requests_route_only_to_permitted_llm_providers(
    allowed: list[str] | None, configs: list[ProviderSettings]
) -> None:
    """Property 29 for LLM_Providers (Req 14.2, 19.1, 19.2)."""
    chosen = select_provider(configs, allowed, _PROVIDER_FIELDS)

    def usable(c: ProviderSettings) -> bool:
        if not c.enabled or (allowed is not None and c.region not in allowed):
            return False
        return not c.external or (c.api_key is not None and c.confirmed_fields >= _PROVIDER_FIELDS)

    candidates = [c for c in configs if usable(c)]
    if not candidates:
        assert chosen is None
        return
    assert chosen is not None and usable(chosen)
    if allowed is not None:
        assert chosen.region in allowed
    # External providers win only when explicitly enabled, keyed and confirmed.
    order = [LLMProviderName.OPENAI, LLMProviderName.ANTHROPIC, LLMProviderName.OLLAMA]
    assert chosen.provider == min((c.provider for c in candidates), key=order.index)


def test_worker_queue_names_map_to_regions() -> None:
    names = ["celery", "backup", "q.eu-west", "q.US", "q.", "q.us-east"]
    assert regions_from_queues(names) == frozenset({"eu-west", "us-east"})


# ----- Property 30: audit export digest ---------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(
    offsets=st.lists(st.integers(0, 1000), min_size=0, max_size=15),
    since=st.none() | st.integers(0, 1000),
    span=st.none() | st.integers(1, 1000),
    fmt=st.sampled_from(["csv", "jsonl"]),
)
def test_audit_export_digest_and_range(
    offsets: list[int], since: int | None, span: int | None, fmt: str
) -> None:
    engine = memory_engine()
    with Session(engine) as session:
        log = AuditLog(session)
        for n, offset in enumerate(offsets):
            log.record("test.event", "pytest", ts=T0 + timedelta(seconds=offset), n=n)
        session.commit()
        lo = None if since is None else T0 + timedelta(seconds=since)
        hi = None if span is None else (lo or T0) + timedelta(seconds=span)
        result = export_entries(log.entries(since=lo, until=hi), fmt)  # type: ignore[arg-type]
        assert hashlib.sha256(result.content).hexdigest() == result.digest
        expected = [
            n
            for n, offset in enumerate(offsets)
            if (lo is None or T0 + timedelta(seconds=offset) >= lo)
            and (hi is None or T0 + timedelta(seconds=offset) < hi)
        ]
        text = result.content.decode("utf-8")
        if fmt == "jsonl":
            exported = [json.loads(line)["details"]["n"] for line in text.splitlines()]
        else:
            _, rows = parse_csv(text)
            exported = [json.loads(row[5])["n"] for row in rows]
        assert exported == expected and result.count == len(expected)
    engine.dispose()


# ----- Property 31: retention purge -------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(
    jobs=st.lists(
        st.tuples(st.sampled_from(list(JobStatus)), st.lists(st.integers(0, 60), max_size=5)),
        min_size=1,
        max_size=4,
    ),
    retention_days=st.integers(1, 60),
    audits=st.integers(0, 5),
)
def test_retention_purges_old_item_rows_and_keeps_the_audit_log(
    jobs: list[tuple[JobStatus, list[int]]], retention_days: int, audits: int
) -> None:
    engine = memory_engine()
    now = T0
    cutoff = now - timedelta(days=retention_days)
    with Session(engine) as session:
        for _ in range(audits):
            AuditLog(session).record("test.old", "pytest", ts=now - timedelta(days=365))
        for status, ages in jobs:
            job = _job(session, status=status)
            for n, age in enumerate(ages):
                created = now - timedelta(days=age)
                item = MigrationItem(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    source_id=f"s{n}",
                    source_path=f"/s{n}",
                    type="file",
                    status=ItemStatus.DONE,
                    created_at=created,
                )
                session.add(item)
                session.flush()
                session.add(
                    WriteRecord(
                        tenant_id=DEFAULT_TENANT_ID,
                        item_id=item.id,
                        dest_id="d",
                        action=WriteAction.CREATED,
                        created_at=created,
                    )
                )
                session.add(
                    ConcurrencyEvent(
                        tenant_id=DEFAULT_TENANT_ID,
                        ts=created,
                        job_id=job.id,
                        connector_account="a",
                        old=1,
                        new=2,
                        trigger="quiet",
                    )
                )
                session.add(
                    Report(
                        tenant_id=DEFAULT_TENANT_ID,
                        job_id=job.id,
                        kind=ReportKind.ASSESSMENT,
                        requested_by="t",
                        created_at=created,
                    )
                )
        session.commit()
        audit_before = session.scalar(select(func.count()).select_from(AuditEntry))
        result = run_retention(session, retention_days, clock=lambda: now)
        assert result is not None and result.cutoff == cutoff

        def _aware(ts: datetime) -> datetime:
            return ts if ts.tzinfo else ts.replace(tzinfo=UTC)

        checks = [
            select(MigrationItem.created_at, MigrationJob.status).join(
                MigrationJob, MigrationJob.id == MigrationItem.job_id
            ),
            select(WriteRecord.created_at, MigrationJob.status)
            .join(MigrationItem, MigrationItem.id == WriteRecord.item_id)
            .join(MigrationJob, MigrationJob.id == MigrationItem.job_id),
            select(ConcurrencyEvent.ts, MigrationJob.status).join(
                MigrationJob, MigrationJob.id == ConcurrencyEvent.job_id
            ),
            select(Report.created_at, MigrationJob.status).join(
                MigrationJob, MigrationJob.id == Report.job_id
            ),
        ]
        for stmt in checks:
            for ts, status in session.execute(stmt):
                assert _aware(ts) >= cutoff or status in RETAINED_JOB_STATUSES
        orphans = (
            select(func.count())
            .select_from(WriteRecord)
            .where(WriteRecord.item_id.not_in(select(MigrationItem.id)))
        )
        assert session.scalar(orphans) == 0
        expected_kept = sum(
            1
            for status, ages in jobs
            for age in ages
            if status in RETAINED_JOB_STATUSES or now - timedelta(days=age) >= cutoff
        )
        assert session.scalar(select(func.count()).select_from(MigrationItem)) == expected_kept
        assert session.scalar(select(func.count()).select_from(AuditEntry)) == audit_before
        assert verify_chain(session).ok
    engine.dispose()


def test_retention_is_disabled_without_a_period_and_rejects_zero() -> None:
    engine: Engine = memory_engine()
    with Session(engine) as session:
        assert run_retention(session, None) is None
        with pytest.raises(ValueError):
            run_retention(session, 0)
        assert purge_item_metadata(session, T0).total == 0
    engine.dispose()


# ----- Property 47: cost estimate arithmetic ----------------------------------------------

SIZES = st.integers(0, 10**14)
PRICE = st.none() | st.floats(0, 100, allow_nan=False)


@settings(max_examples=200, deadline=None)
@given(
    small=SIZES,
    extra=SIZES,
    items=st.integers(0, 10**7),
    workers=st.integers(1, 64),
    throughput_max=st.integers(1, 64),
    bps=st.floats(1, 1e10, allow_nan=False),
    ips=st.floats(0.01, 1e4, allow_nan=False),
    compute_price=PRICE,
    egress_price=PRICE,
    billed=st.booleans(),
)
def test_cost_estimate_is_monotonic_and_prices_add_up(
    small: int,
    extra: int,
    items: int,
    workers: int,
    throughput_max: int,
    bps: float,
    ips: float,
    compute_price: float | None,
    egress_price: float | None,
    billed: bool,
) -> None:
    def estimate(total: int) -> Estimate:
        return CostEstimator().estimate(
            EstimateInputs(
                total_bytes=total,
                total_items=items,
                workers=workers,
                throughput_max=throughput_max,
                throughput=Throughput(bps, ips),
                egress_billed=billed,
                compute_price=compute_price,
                egress_price=egress_price,
                currency="USD",
            )
        )

    a, b = estimate(small), estimate(small + extra)
    assert b.duration_s >= a.duration_s
    assert b.egress_bytes >= a.egress_bytes
    for e in (a, b):
        assert e.compute_hours == pytest.approx(e.duration_s / 3600 * e.effective_workers)
        assert e.effective_workers == min(workers, throughput_max)
        if compute_price is None or egress_price is None:
            assert e.cost is None
        else:
            assert e.cost == pytest.approx(
                e.compute_hours * compute_price + e.egress_bytes / GB * egress_price
            )
    assume(billed)
    assert a.egress_bytes == small
