"""Unit tests for Batch rollback: the audit entry with outcome counts (task 15.7, Req 8.6).

Also covers the preview reasons and a failed reversal at the destination.
"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

from ocm.audit import verify_chain
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Capability, ConnectorError
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, BatchStatus, ItemStatus
from ocm.db.models import Batch
from ocm.db.scheduling import RollbackRun, RollbackStatus
from ocm.engine import tasks
from ocm.engine.rollback import NO_PRIOR_VERSION, ROLLED_BACK, RollbackOutcome, RollbackService
from tests.engine_harness import Pipeline, TickClock


def _migrated(*, versions: bool) -> tuple[Pipeline, uuid.UUID]:
    """Three files: a.txt and b.txt are new, c.txt overwrites a destination file."""
    clock = TickClock()
    source = FakeStorage(clock=clock)
    docs = source.add_container("Docs")
    for name in ("a.txt", "b.txt", "c.txt"):
        source.add_item(name, name.encode(), docs.source_id)
    caps = FakeStorage.default_capabilities
    dest = FakeStorage(clock=clock, capabilities=caps if versions else caps - {Capability.VERSIONS})
    dest_docs = dest.add_container("Docs")
    dest.add_item("c.txt", b"original", dest_docs.source_id)
    pipe = Pipeline(source, dest, clock=clock, options={"conflict": "overwrite"})
    pipe.initial_pass()
    return pipe, pipe.batch_of_all()


def _request(pipe: Pipeline, batch_id: uuid.UUID, actor: str) -> uuid.UUID:
    with pipe.session() as session:
        run = RollbackRun(
            tenant_id=DEFAULT_TENANT_ID, job_id=pipe.job_id, batch_id=batch_id, requested_by=actor
        )
        session.add(run)
        session.commit()
        return run.id


def _audit(pipe: Pipeline) -> list[AuditEntry]:
    with pipe.session() as session:
        rows = list(session.scalars(select(AuditEntry).order_by(AuditEntry.id)))
        for row in rows:
            session.expunge(row)
        return rows


def test_rollback_audit_entry_records_actor_batch_and_outcome_counts() -> None:
    pipe, batch_id = _migrated(versions=False)
    rollback_id = _request(pipe, batch_id, "admin@example.com")

    report = asyncio.run(tasks.run_rollback(rollback_id, pipe.session, pipe.resolve, pipe.clock))
    assert report is not None

    (entry,) = [e for e in _audit(pipe) if e.action == "batch.rolled_back"]
    assert entry.actor == "admin@example.com"
    assert entry.tenant_id == DEFAULT_TENANT_ID
    assert entry.details_json["batch_id"] == str(batch_id)
    assert entry.details_json["rollback_id"] == str(rollback_id)
    # The folder Docs existed (merged, nothing to reverse); a.txt and b.txt were created;
    # c.txt overwrote a file on a destination without versions.
    assert entry.details_json["outcomes"] == {
        "reversed": 2,
        "irreversible": 1,
        "failed": 0,
        "nothing": 1,
    }
    assert (entry.details_json["reversible"], entry.details_json["irreversible"]) == (3, 1)
    with pipe.session() as session:
        assert verify_chain(session, DEFAULT_TENANT_ID).ok
        run = session.get(RollbackRun, rollback_id)
        assert run is not None and run.status is RollbackStatus.COMPLETED
        assert (run.reversed, run.irreversible, run.failed) == (2, 1, 0)
        irreversible = [i for i in run.items_json if i["outcome"] == "irreversible"]
        assert [(i["source_path"], i["reasons"]) for i in irreversible] == [
            ("/Docs/c.txt", [NO_PRIOR_VERSION])
        ]
    assert sorted(pipe.dest.snapshot()) == ["/Docs", "/Docs/c.txt"]

    # A redelivered task does nothing and writes no second entry.
    assert asyncio.run(tasks.run_rollback(rollback_id, pipe.session, pipe.resolve)) is None
    assert [e.action for e in _audit(pipe)].count("batch.rolled_back") == 1


def test_overwrite_with_versions_is_restored() -> None:
    pipe, batch_id = _migrated(versions=True)
    service = RollbackService(clock=pipe.clock)
    with pipe.session() as session:
        preview = service.preview(session, batch_id)
    assert len(preview.irreversible) == 0 and len(preview.reversible) == 4
    with pipe.session() as session:
        report = asyncio.run(service.execute(session, batch_id, pipe.dest))
    assert report.counts() == {"reversed": 3, "irreversible": 0, "failed": 0, "nothing": 1}
    c = pipe.dest.find("/Docs/c.txt")
    assert c is not None and pipe.dest.content(c.source_id) == b"original"
    for item in pipe.items():
        if item.type == "file":
            assert (item.status, item.error_code, item.dest_id) == (
                ItemStatus.SKIPPED,
                ROLLED_BACK,
                None,
            )


def test_failed_reversal_is_reported_and_batch_stays_open() -> None:
    pipe, batch_id = _migrated(versions=True)
    a = pipe.dest.find("/Docs/a.txt")
    assert a is not None
    pipe.dest.faults.fail(
        "delete", lambda: ConnectorError("boom", code="FORBIDDEN"), item_id=a.source_id
    )
    service = RollbackService(clock=pipe.clock)
    with pipe.session() as session:
        report = asyncio.run(service.execute(session, batch_id, pipe.dest))
    failed = [i for i in report.items if i.outcome is RollbackOutcome.FAILED]
    assert [(i.source_path, i.reasons) for i in failed] == [("/Docs/a.txt", ("FORBIDDEN",))]
    with pipe.session() as session:
        batch = session.get(Batch, batch_id)
        assert batch is not None and batch.status is not BatchStatus.ROLLED_BACK
        # The failed item keeps its records, so a second rollback retries only it.
        retry = service.preview(session, batch_id)
    assert [p.source_path for p in retry.items if p.record_ids] == ["/Docs/a.txt"]
