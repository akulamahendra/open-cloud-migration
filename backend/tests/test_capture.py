import json
from typing import Any

import pytest
import sqlalchemy as sa

from ocm.engine.capture import checkpoint, replay
from ocm.engine.mongo import apply_event, copy_collections
from ocm.engine.relational import snapshot


def test_relational_capture() -> None:
    with sa.create_engine("sqlite://").begin() as src, sa.create_engine("sqlite://").begin() as dst:
        src.exec_driver_sql("CREATE TABLE owners (id integer PRIMARY KEY, name text UNIQUE)")
        src.exec_driver_sql(
            "CREATE TABLE items (id integer PRIMARY KEY, owner integer REFERENCES owners(id))"
        )
        src.exec_driver_sql("CREATE INDEX by_owner ON items(owner)")
        src.exec_driver_sql(
            "CREATE TABLE ocm_changes(event_id integer PRIMARY KEY,table_name text,key_json text)"
        )
        src.exec_driver_sql("INSERT INTO owners VALUES(1,'a')")
        names = ["items", "owners"]
        cursor = checkpoint(src, names)
        snapshot(src, dst, names)
        assert sa.inspect(dst).get_indexes("items")[0]["name"] == "by_owner"
        assert sa.inspect(dst).get_foreign_keys("items")[0]["referred_table"] == "owners"
        src.exec_driver_sql("UPDATE owners SET name='b'")
        src.exec_driver_sql("INSERT INTO items VALUES(1,1)")
        for n, t in enumerate(["owners", "items"], 1):
            src.exec_driver_sql(
                "INSERT INTO ocm_changes VALUES(?,?,?)", (n, t, json.dumps({"id": 1}))
            )
        next_cursor, count = replay(src, dst, names, cursor, False)
        assert count == 2
        assert replay(src, dst, names, cursor, False) == (next_cursor, count)
        assert replay(src, dst, names, next_cursor, False)[1] == 0
        assert dst.exec_driver_sql("SELECT name FROM owners").scalar() == "b"
        src.exec_driver_sql("DELETE FROM items")
        src.exec_driver_sql(
            "INSERT INTO ocm_changes VALUES(?,?,?)", (3, "items", json.dumps({"id": 1}))
        )
        with pytest.raises(ValueError, match="mirror"):
            replay(src, dst, names, next_cursor, False)
        replay(src, dst, names, next_cursor, True)
        assert dst.exec_driver_sql("SELECT count(*) FROM items").scalar() == 0


def test_mongo_snapshot_and_replay() -> None:
    mock = pytest.importorskip("mongomock")
    client = mock.MongoClient()
    client.src.docs.insert_one({"_id": 1, "value": "a"})
    assert copy_collections(client.src, client.dst, ["docs"]) == 1
    event: dict[str, Any] = {
        "ns": {"coll": "docs"},
        "operationType": "update",
        "documentKey": {"_id": 1},
        "fullDocument": {"_id": 1, "value": "b"},
    }
    for _ in range(2):
        apply_event(client.dst, event, ["docs"], False)
    assert list(client.dst.docs.find()) == [event["fullDocument"]]
    event["operationType"] = "delete"
    with pytest.raises(ValueError, match="mirror"):
        apply_event(client.dst, event, ["docs"], False)
    apply_event(client.dst, event, ["docs"], True)
    assert client.dst.docs.count_documents({}) == 0
