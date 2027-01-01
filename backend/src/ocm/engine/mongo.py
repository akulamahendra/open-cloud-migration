"""MongoDB snapshot and bounded, replayable change-stream passes."""

import os
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from bson import BSON, json_util
from pymongo import MongoClient
from sqlalchemy.orm import Session

from ocm.db.models import ConnectorInstance, MigrationJob
from ocm.engine.relational import Checksum


def copy_collections(
    source: Any, dest: Any, names: list[str], overwrite: frozenset[str] = frozenset()
) -> int:
    """Copy into new collections; a name-matching destination collection is dropped first
    only when an approved ``database_overwrite`` PlannedAction named it (Req 29.7)."""
    existing = set(dest.list_collection_names())
    if (
        not names
        or len(set(names)) != len(names)
        or (set(names) & existing) - overwrite
        or not set(names) <= set(source.list_collection_names())
    ):
        raise ValueError("Expected distinct collections and empty destination")
    if any(n.startswith("system.") for n in names):
        raise ValueError("System collection")
    for name in sorted(set(names) & existing):
        dest.drop_collection(name)
    total = 0
    for name in names:
        target = dest.create_collection(name)
        expected = Checksum()
        for doc in source[name].find().batch_size(250):
            expected.add((BSON.encode(doc),))
            target.insert_one(doc)
        for index in source[name].list_indexes():
            if index["name"] != "_id_":
                if set(index) - {"key", "name", "unique", "sparse", "v", "ns"}:
                    raise ValueError("Unsupported index options")
                target.create_index(
                    list(index["key"].items()),
                    name=index["name"],
                    unique=index.get("unique", False),
                    sparse=index.get("sparse", False),
                )
        actual = Checksum()
        for doc in target.find().batch_size(250):
            actual.add((BSON.encode(doc),))
        if actual != expected:
            raise ValueError("Document verification failed")
        total += actual.rows
    return total


def apply_event(dest: Any, event: dict[str, Any], names: list[str], mirror_deletes: bool) -> int:
    kind = event["operationType"]
    if kind in {"dropDatabase", "invalidate"}:
        raise ValueError("Change stream invalidated")
    name = event["ns"]["coll"]
    if name not in names:
        return 0
    if kind == "delete":
        if not mirror_deletes:
            raise ValueError("Deletion requires an explicitly enabled mirror")
        dest[name].delete_one({"_id": {"$eq": event["documentKey"]["_id"]}})
    elif kind in {"insert", "replace", "update"} and event.get("fullDocument") is not None:
        doc = event["fullDocument"]
        if doc["_id"] != event["documentKey"]["_id"]:
            raise ValueError("Document identity changed")
        key = doc["_id"]
        dest[name].replace_one(
            {"_id": {"$eq": key} if isinstance(key, dict) else key}, doc, upsert=True
        )
    else:
        raise ValueError("Unsupported change or missing post-image")
    return 1


def open_databases(session: Session, job: MigrationJob, stack: ExitStack) -> tuple[Any, Any]:
    root = Path(os.environ["OCM_DATABASE_ENDPOINTS_DIR"]) / str(job.tenant_id)
    dbs: list[Any] = []
    for cid, role in ((job.source_conn, "source"), (job.dest_conn, "destination")):
        instance = session.get(ConnectorInstance, cid)
        if instance is None or instance.tenant_id != job.tenant_id or instance.type != "mongodb":
            raise ValueError("Expected MongoDB connector pair")
        uri = (root / f"{cid}.{role}").read_text().strip()
        client: MongoClient[dict[str, Any]] = MongoClient(
            uri, serverSelectionTimeoutMS=15000, tls=True
        )
        stack.callback(client.close)
        dbs.append(client.get_default_database())
    return dbs[0], dbs[1]


def assess_collections(source: Any, dest: Any, names: list[str]) -> dict[str, Any]:
    """Database Assessment_Report for MongoDB: counts, unsupported indexes, name conflicts."""
    available = set(source.list_collection_names())
    existing = set(dest.list_collection_names())
    unsupported: list[dict[str, Any]] = []
    risks: list[dict[str, Any]] = []
    total = 0
    for name in names:
        if name not in available:
            risks.append({"kind": "unknown_source_table", "path": name})
            continue
        total += source[name].estimated_document_count()
        for index in source[name].list_indexes():
            extra = set(index) - {"key", "name", "unique", "sparse", "v", "ns"}
            if index["name"] != "_id_" and extra:
                unsupported.append(
                    {
                        "path": f"{name}.{index['name']}",
                        "feature": "index_options:" + ",".join(sorted(extra)),
                        "fallback": "none",
                        "reason": "blocks_snapshot",
                    }
                )
        if name in existing:
            risks.append(
                {
                    "kind": "destination_object_exists",
                    "path": name,
                    "planned_action": "database_overwrite",
                }
            )
    return {
        "collections": len(names),
        "documents": total,
        "unsupported": unsupported,
        "risks": risks,
    }


def mongo_pass(session: Session, job: MigrationJob, names: list[str], delta: bool) -> int:
    with ExitStack() as stack:
        source, dest = open_databases(session, job, stack)
        if not delta:
            if job.options_json.get("capture_changes") is True:
                job.delta_cursor = json_util.dumps(
                    {
                        "start_at_operation_time": source.command("hello")["operationTime"],
                        "names": names,
                    }
                )
            overwrite = frozenset(job.options_json.get("overwrite_existing_objects") or [])
            return copy_collections(source, dest, names, overwrite)
        if not job.delta_cursor:
            raise ValueError("No change stream checkpoint")
        checkpoint = json_util.loads(job.delta_cursor)
        if checkpoint.pop("names") != names:
            raise ValueError("Collection scope changed")
        applied = 0
        with source.watch(
            full_document="updateLookup", max_await_time_ms=1000, **checkpoint
        ) as stream:
            for _ in range(10000):
                change = stream.try_next()
                if change is None:
                    break
                applied += apply_event(
                    dest, change, names, job.options_json.get("mirror_deletes") is True
                )
            if stream.resume_token is not None:
                job.delta_cursor = json_util.dumps(
                    {"resume_after": stream.resume_token, "names": names}
                )
        return applied
