"""Consume an operator-provisioned, commit-ordered key journal in bounded batches."""

import json
from typing import Any

import sqlalchemy as sa

JOURNAL = "ocm_changes"


def checkpoint(src: sa.Connection, names: list[str]) -> str:
    journal = sa.Table(JOURNAL, sa.MetaData(), autoload_with=src)
    head = src.scalar(sa.select(sa.func.max(journal.c.event_id))) or 0
    return json.dumps({"tables": names, "offset": head})


def replay(
    src: sa.Connection, dst: sa.Connection, names: list[str], cursor: str, mirror_deletes: bool
) -> tuple[str, int]:
    state = json.loads(cursor)
    if state["tables"] != names or JOURNAL in names:
        raise ValueError("Invalid change scope")
    journal = sa.Table(JOURNAL, sa.MetaData(), autoload_with=src)
    sources = {
        name: sa.Table(name, sa.MetaData(), autoload_with=src, resolve_fks=False) for name in names
    }
    targets = {
        name: sa.Table(name, sa.MetaData(), autoload_with=dst, resolve_fks=False) for name in names
    }
    count = 0
    query = (
        sa.select(journal)
        .where(journal.c.event_id > state["offset"])
        .order_by(journal.c.event_id)
        .limit(5000)
    )
    for event in src.execute(query).mappings().all():
        if event["event_id"] != state["offset"] + 1:
            raise ValueError("Change journal gap")
        state["offset"] = event["event_id"]
        name = event["table_name"]
        if name not in sources:
            continue
        source, target = sources[name], targets[name]
        keys: dict[str, Any] = json.loads(event["key_json"])
        if (
            not keys
            or set(keys) != set(source.primary_key.columns.keys())
            or set(keys) != set(target.primary_key.columns.keys())
        ):
            raise ValueError("Invalid change key")
        if set(source.c.keys()) != set(target.c.keys()):
            raise ValueError("Schema drift requires reassessment")
        match = sa.and_(*(target.c[k] == v for k, v in keys.items()))
        row = (
            src.execute(sa.select(source).where(*(source.c[k] == v for k, v in keys.items())))
            .mappings()
            .one_or_none()
        )
        if row is None:
            if not mirror_deletes:
                raise ValueError("Explicit mirror permission required")
            dst.execute(target.delete().where(match))
        elif dst.execute(sa.select(target).where(match)).first() is None:
            dst.execute(target.insert().values(dict(row)))
        else:
            values = {k: row[k] for k in list(source.c.keys()) if k not in keys}
            if values:
                dst.execute(target.update().where(match).values(values))
        actual = dst.execute(sa.select(target).where(match)).mappings().one_or_none()
        if actual != row:
            raise ValueError("Delta verification failed")
        count += 1
    return json.dumps(state), count
