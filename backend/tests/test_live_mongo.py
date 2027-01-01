"""Optional local replica set for MongoDB change streams. Uses disposable databases."""

import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from pymongo import MongoClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ocm.db.base import Base
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob, Tenant
from ocm.engine.database import run_snapshot


def test_mongo_change_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = os.getenv("OCM_TEST_MONGO_LOCAL")
    if not raw:
        pytest.skip("requires an isolated loopback replica set")
    assert raw.startswith("mongodb://127.0.0.1:")
    tenant = uuid.uuid4()
    home = tmp_path / str(tenant)
    home.mkdir()
    monkeypatch.setenv("OCM_DATABASE_ENDPOINTS_DIR", str(tmp_path))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with (
        Session(engine) as session,
        MongoClient[dict[str, Any]](raw, serverSelectionTimeoutMS=10000) as client,
    ):
        src = client["src" + tenant.hex]
        dst = client["dst" + tenant.hex]
        src.docs.insert_many([{"_id": n, "n": n} for n in range(1000)])
        src.docs.create_index("n")
        ids = [uuid.uuid4(), uuid.uuid4()]
        session.add(Tenant(id=tenant, name="test", slug="test"))
        for role, key, name in zip(
            ["source", "destination"], ids, [src.name, dst.name], strict=True
        ):
            session.add(ConnectorInstance(id=key, name=role, tenant_id=tenant, type="mongodb"))
            (home / f"{key}.{role}").write_text(raw.replace("/?", f"/{name}?"))
        job = MigrationJob(
            tenant_id=tenant,
            source_conn=ids[0],
            dest_conn=ids[1],
            kind=JobKind.DATABASE,
            scope_json={"tables": ["docs"]},
            options_json={"capture_changes": True, "mirror_deletes": True},
            status=JobStatus.ENUMERATING,
        )
        session.add(job)
        session.commit()
        assert run_snapshot(session, job.id)["rows"] == 1000
        src.docs.update_one({"_id": 1}, {"$set": {"n": 99}})
        src.docs.delete_one({"_id": 2})
        src.docs.insert_one({"_id": 1001, "n": 1001})
        run_snapshot(session, job.id, True)
        assert list(src.docs.find().sort("_id")) == list(dst.docs.find().sort("_id"))
        assert run_snapshot(session, job.id, True)["rows"] == 0
