"""One-shot relational snapshot task. Only operator-provisioned endpoints are usable."""

import os
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob
from ocm.db.session import get_engine
from ocm.engine.capture import checkpoint, replay
from ocm.engine.mongo import assess_collections, mongo_pass, open_databases
from ocm.engine.passes import fail_pass, finish_pass
from ocm.engine.relational import snapshot
from ocm.engine.retry import utcnow
from ocm.engine.schema_model import assess_schema

DRIVERS = {
    "postgresql": "postgresql+psycopg",
    "mysql": "mysql+pymysql",
    "sqlserver": "mssql+pyodbc",
}


def _endpoint(session: Session, job: MigrationJob, cid: uuid.UUID, role: str) -> sa.Engine:
    instance = session.get(ConnectorInstance, cid)
    if instance is None or instance.tenant_id != job.tenant_id or instance.type not in DRIVERS:
        raise ValueError("Invalid database connector")
    root = Path(os.environ["OCM_DATABASE_ENDPOINTS_DIR"])
    path = root / str(job.tenant_id) / f"{cid}.{role}"
    url = sa.engine.make_url(path.read_text(encoding="utf-8").strip())
    if url.drivername != DRIVERS[instance.type]:
        raise ValueError("Database driver mismatch")
    return sa.create_engine(url, hide_parameters=True)


OVERWRITE_OPTION = "overwrite_existing_objects"
"""Set only by the PlanApplier for an approved ``database_overwrite`` PlannedAction (29.7);
the jobs API rejects it in a request body."""


def _approved_overwrites(job: MigrationJob) -> frozenset[str]:
    value = (job.options_json or {}).get(OVERWRITE_OPTION) or []
    return frozenset(v for v in value if isinstance(v, str))


def _selection(job: MigrationJob) -> list[str]:
    names = (job.scope_json or {}).get("tables")
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise ValueError("Missing table selection")
    return names


def assess_database(session: Session, job: MigrationJob) -> dict[str, Any]:
    """The database Assessment_Report (Req 29.4, 29.7): metadata and row counts only."""
    names = _selection(job)
    source_instance = session.get(ConnectorInstance, job.source_conn)
    if source_instance is not None and source_instance.type == "mongodb":
        with ExitStack() as stack:
            src_db, dst_db = open_databases(session, job, stack)
            found = assess_collections(src_db, dst_db, names)
        return {
            "database": {"source_engine": "mongodb", "dest_engine": "mongodb"},
            "total_items": found["documents"],
            "total_bytes": 0,
            "counts_by_type": {"collection": found["collections"]},
            "bytes_by_user": {},
            "largest": [],
            "total_versions": 0,
            "items_with_versions": 0,
            "unsupported": found["unsupported"],
            "path_violations": [],
            "shares": [],
            "risks": found["risks"],
            "dest_quota_free": None,
        }
    with ExitStack() as stack:
        src = _endpoint(session, job, job.source_conn, "source")
        stack.callback(src.dispose)
        dst = _endpoint(session, job, job.dest_conn, "destination")
        stack.callback(dst.dispose)
        with src.connect() as source, dst.connect() as dest:
            return assess_schema(
                source,
                dest,
                names,
                overwrite=_approved_overwrites(job),
                allow_fallbacks=job.options_json.get("accept_type_fallbacks") is True,
            )


def run_snapshot(session: Session, job_id: uuid.UUID, delta: bool = False) -> dict[str, int]:
    job = session.get(MigrationJob, job_id, with_for_update=True)
    if job is None or job.kind is not JobKind.DATABASE:
        raise ValueError("Expected database job")
    if delta and (not job.delta_cursor or job.status != JobStatus.COMPLETED):
        raise ValueError("No completed database snapshot with capture enabled")
    if not delta and (job.status != JobStatus.ENUMERATING or job.last_pass_at is not None):
        session.rollback()
        return {}
    try:
        names = _selection(job)
        source_instance = session.get(ConnectorInstance, job.source_conn)
        if source_instance and source_instance.type == "mongodb":
            total = mongo_pass(session, job, names, delta)
        else:
            with ExitStack() as stack:
                src = _endpoint(session, job, job.source_conn, "source")
                stack.callback(src.dispose)
                dst = _endpoint(session, job, job.dest_conn, "destination")
                stack.callback(dst.dispose)
                if src.url == dst.url:
                    raise ValueError("Matching endpoints")
                with src.connect() as source, dst.begin() as dest:
                    if delta:
                        job.delta_cursor, total = replay(
                            source,
                            dest,
                            names,
                            job.delta_cursor or "",
                            job.options_json.get("mirror_deletes") is True,
                        )
                    else:
                        if job.options_json.get("capture_changes") is True:
                            job.delta_cursor = checkpoint(source, names)
                        total = sum(
                            snapshot(
                                source,
                                dest,
                                names,
                                overwrite=_approved_overwrites(job),
                                allow_fallbacks=job.options_json.get("accept_type_fallbacks")
                                is True,
                            ).values()
                        )
        finish_pass(job, utcnow())
        AuditLog(session).record(
            "database.delta" if delta else "database.snapshot",
            "database-worker",
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            tables=len(names),
            rows=total,
        )
        session.commit()
        return {"tables": len(names), "rows": total}
    except Exception:
        session.rollback()
        fail_pass(session, job_id, utcnow())
        raise RuntimeError(
            "Database snapshot failed; check endpoint settings and schema compatibility"
        ) from None


@celery_app.task(name="ocm.engine.database_snapshot")
def database_snapshot(job_id: str) -> dict[str, int]:
    with Session(get_engine()) as session:
        return run_snapshot(session, uuid.UUID(job_id))


@celery_app.task(name="ocm.engine.database_delta")
def database_delta(job_id: str) -> dict[str, int]:
    with Session(get_engine()) as session:
        return run_snapshot(session, uuid.UUID(job_id), delta=True)
