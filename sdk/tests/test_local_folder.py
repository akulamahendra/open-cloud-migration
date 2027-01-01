"""LocalFolderConnector behavior beyond the conformance suite (Req 4.1)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ocm_connector_sdk import (
    AuthContext,
    Capability,
    Change,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    LocalFolderConnector,
    RateLimitedError,
    RequestBudget,
    Scope,
    WriteOptions,
)
from ocm_connector_sdk.local import STATE_DIR, VERSIONS_DIR

T0 = datetime(2020, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)


def run[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def main() -> T:
        return await fn()

    return asyncio.run(main())


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


def file_meta(name: str, modified_at: datetime | None = None) -> ItemMeta:
    return ItemMeta(
        source_id=name, name=name, path=f"/{name}", type=ItemType.FILE, modified_at=modified_at
    )


def folder_meta(name: str) -> ItemMeta:
    return ItemMeta(source_id=name, name=name, path=f"/{name}", type=ItemType.FOLDER)


@pytest.fixture
def local(tmp_path: Path) -> LocalFolderConnector:
    return LocalFolderConnector(tmp_path / "root", create=True)


def put(
    c: LocalFolderConnector,
    name: str,
    data: bytes,
    parent: DestRef | None = None,
    opts: WriteOptions | None = None,
) -> DestRef:
    meta = file_meta(name)
    result = run(lambda: c.write(parent or c.root, meta, chunks(data), opts or WriteOptions()))
    return result.ref


def read(c: LocalFolderConnector, item_id: str) -> bytes:
    meta = ItemMeta(source_id=item_id, name="x", path=item_id, type=ItemType.FILE)
    return b"".join(run(lambda: collect(c.read(meta, 4))))


def items(c: LocalFolderConnector, scope: Scope | None = None) -> list[ItemMeta]:
    return run(lambda: collect(c.enumerate(scope or Scope())))


# ----- construction and auth -----


def test_root_must_be_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="directory"):
        LocalFolderConnector(tmp_path / "missing")
    (tmp_path / "f").write_bytes(b"")
    with pytest.raises(ValueError, match="directory"):
        LocalFolderConnector(tmp_path / "f")


def test_token_less_auth(local: LocalFolderConnector) -> None:
    tokens = run(lambda: local.authorize(AuthContext(tenant_id="t", connector_id="c")))
    assert tokens.expires_at is None and tokens.refresh_token is None
    assert run(lambda: local.refresh(tokens)) is tokens


# ----- path traversal -----


@pytest.mark.parametrize(
    "bad_id",
    ["relative.txt", "/..", "/../outside.txt", "/a/../../outside.txt", "/./a", "//a", "/a/"],
)
def test_ids_outside_the_root_are_refused(local: LocalFolderConnector, bad_id: str) -> None:
    with pytest.raises(ConnectorError) as exc:
        read(local, bad_id)
    assert exc.value.code == "INVALID_PATH"
    with pytest.raises(ConnectorError) as exc:
        run(lambda: local.write(DestRef(bad_id, bad_id), file_meta("x"), chunks(), WriteOptions()))
    assert exc.value.code == "INVALID_PATH"


@pytest.mark.parametrize("hidden", [VERSIONS_DIR, STATE_DIR, STATE_DIR.upper()])
def test_hidden_state_is_not_addressable(local: LocalFolderConnector, hidden: str) -> None:
    put(local, "a.txt", b"1")
    put(local, "a.txt", b"2")  # creates a version under .ocm-versions
    assert (local.root_path / VERSIONS_DIR).is_dir()
    with pytest.raises(ConnectorError) as exc:
        read(local, f"/{hidden}/x")
    assert exc.value.code == "INVALID_PATH"
    with pytest.raises(ConnectorError) as exc:
        put(local, hidden, b"x")
    assert exc.value.code == "INVALID_NAME"
    assert [m.path for m in items(local)] == ["/a.txt"]


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\0b"])
def test_invalid_names_are_refused(local: LocalFolderConnector, name: str) -> None:
    with pytest.raises(ConnectorError) as exc:
        put(local, name, b"x")
    assert exc.value.code == "INVALID_NAME"


def test_symlinks_are_not_followed(local: LocalFolderConnector, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    try:
        os.symlink(outside, local.root_path / "link", target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    assert items(local) == []
    with pytest.raises(ConnectorError) as exc:
        read(local, "/link/secret.txt")
    assert exc.value.code == "INVALID_PATH"
    with pytest.raises(ConnectorError) as exc:
        put(local, "planted.txt", b"x", parent=DestRef("/link", "/link"))
    assert exc.value.code == "INVALID_PATH"
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]


# ----- content, timestamps, versions -----


def test_write_sets_mtime_with_utime(local: LocalFolderConnector) -> None:
    meta = file_meta("t.txt", modified_at=T0)
    run(lambda: local.write(local.root, meta, chunks(b"x"), WriteOptions()))
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    expected_ns = (T0 - epoch) // timedelta(microseconds=1) * 1000
    assert os.stat(local.root_path / "t.txt").st_mtime_ns == expected_ns
    assert items(local)[0].modified_at == T0


def test_versions_live_in_hidden_dir_and_go_with_the_file(local: LocalFolderConnector) -> None:
    ref = put(local, "v.txt", b"one")
    put(local, "v.txt", b"two")
    put(local, "v.txt", b"three")
    meta = items(local)[0]
    assert meta.version_count == 3
    versions = run(lambda: local.list_versions(meta))
    assert [v.version_id for v in versions] == ["00000001", "00000002"]
    assert [v.size for v in versions] == [3, 3]

    run(lambda: local.delete(ref))
    assert list((local.root_path / VERSIONS_DIR).iterdir()) == []
    put(local, "v.txt", b"new")
    assert items(local)[0].version_count == 1


@pytest.mark.parametrize("bad", ["../../x", "00000001", "abc"])
def test_bad_version_ids_are_not_found(local: LocalFolderConnector, bad: str) -> None:
    ref = put(local, "v.txt", b"one")
    meta = items(local)[0]
    with pytest.raises(ItemNotFoundError):
        run(lambda: local.restore_version(ref, bad))
    with pytest.raises(ItemNotFoundError):
        run(lambda: collect(local.read_version(meta, bad, 4)))


def test_enumerate_skips_files_older_than_modified_since(local: LocalFolderConnector) -> None:
    old = file_meta("old.txt", modified_at=T0)
    run(lambda: local.write(local.root, old, chunks(b"o"), WriteOptions()))
    put(local, "new.txt", b"n")
    recent = items(local, Scope(modified_since=T0 + timedelta(days=1)))
    assert [m.name for m in recent] == ["new.txt"]


def test_operation_errors_have_stable_codes(local: LocalFolderConnector) -> None:
    opts = WriteOptions()
    folder = run(lambda: local.write(local.root, folder_meta("d"), chunks(), opts)).ref
    folder_item = items(local, Scope(root_ids=(folder.dest_id,)))[0]
    file_ref = put(local, "f.txt", b"x")
    cases: list[tuple[Callable[[], Awaitable[object]], str]] = [
        (lambda: local.write(local.root, folder_meta("e"), chunks(b"x"), opts), "INVALID_REQUEST"),
        (lambda: collect(local.read(folder_item, 4)), "NOT_A_FILE"),
        (lambda: local.write(file_ref, file_meta("g"), chunks(), opts), "NOT_A_CONTAINER"),
        (lambda: local.write(local.root, folder_meta("f.txt"), chunks(), opts), "CONFLICT"),
        (lambda: local.delete(local.root), "INVALID_REQUEST"),
        (lambda: local.delete(DestRef("/nope", "/nope")), "NOT_FOUND"),
    ]
    for call, code in cases:
        with pytest.raises(ConnectorError) as exc:
            run(call)
        assert exc.value.code == code


# ----- change feed -----


def test_change_feed_sees_edits_made_outside_the_connector(local: LocalFolderConnector) -> None:
    put(local, "keep.txt", b"k")
    put(local, "edit.txt", b"e")
    put(local, "gone.txt", b"g")
    cursor = run(lambda: collect(local.changes(None)))[-1].cursor

    root = local.root_path
    (root / "edit.txt").write_bytes(b"edited")
    os.utime(root / "edit.txt", ns=(1, 1))
    (root / "gone.txt").unlink()
    (root / "sub").mkdir()
    (root / "sub" / "new.txt").write_bytes(b"n")

    changes = run(lambda: collect(local.changes(cursor)))
    assert [(c.kind, c.source_id) for c in changes] == [
        ("deleted", "/gone.txt"),
        ("modified", "/edit.txt"),
        ("created", "/sub"),
        ("created", "/sub/new.txt"),
    ]
    assert changes[1].item is not None and changes[1].item.size == len(b"edited")

    # A consumer that stopped after the first change resumes with the rest.
    resumed = run(lambda: collect(local.changes(changes[0].cursor)))
    assert [(c.kind, c.source_id) for c in resumed] == [(c.kind, c.source_id) for c in changes[1:]]
    assert run(lambda: collect(local.changes(changes[-1].cursor))) == []


def test_change_feed_cursor_errors(tmp_path: Path) -> None:
    c = LocalFolderConnector(tmp_path, keep_snapshots=2)
    first = None
    for n in range(3):
        put(c, f"f{n}.txt", b"x")
        last = run(lambda: collect(c.changes(None)))[-1]
        first = first or last.cursor
    assert first is not None
    for bad in [first, "x", "-:-:0", "-:00000000000000000001-abcdef12:x", "a:b"]:
        with pytest.raises(ConnectorError) as exc:
            changes_after(c, bad)
        assert exc.value.code == "INVALID_CURSOR"


def changes_after(c: LocalFolderConnector, cursor: str) -> list[Change]:
    return run(lambda: collect(c.changes(cursor)))


# ----- capabilities and throttling -----


def test_narrowed_instance_refuses_optional_operations(local: LocalFolderConnector) -> None:
    ref = put(local, "a.txt", b"x")
    meta = items(local)[0]
    local.capabilities = frozenset({Capability.HASH})
    with pytest.raises(ConnectorError) as exc:
        run(lambda: local.list_versions(meta))
    assert exc.value.code == "CAPABILITY_NOT_SUPPORTED"
    with pytest.raises(ConnectorError):
        run(lambda: local.write_permissions(ref, [], notify=False))
    with pytest.raises(ConnectorError):
        run(lambda: collect(local.changes(None)))


def test_request_budget_maps_throttling_to_rate_limited_error(tmp_path: Path) -> None:
    now = [100.0]
    budget = RequestBudget(2, per_seconds=10.0, clock=lambda: now[0])
    c = LocalFolderConnector(tmp_path, budget=budget)
    items(c)
    now[0] += 4
    items(c)
    with pytest.raises(RateLimitedError) as exc:
        items(c)
    assert exc.value.retry_after == pytest.approx(6.0)
    now[0] += 6
    assert items(c) == []
    budget.exhaust()
    with pytest.raises(RateLimitedError):
        items(c)


@pytest.mark.parametrize(("calls", "seconds"), [(0, 1.0), (1, 0.0)])
def test_request_budget_rejects_bad_settings(calls: int, seconds: float) -> None:
    with pytest.raises(ValueError, match="max_calls"):
        RequestBudget(calls, seconds)
