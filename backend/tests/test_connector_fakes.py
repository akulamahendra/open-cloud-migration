"""Unit tests for the Connector interface and the in-memory fake Connectors (Req 1.1)."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from ocm.connectors import (
    INTERFACE_VERSION,
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    CapabilityNotSupportedError,
    Connector,
    ConnectorError,
    ItemMeta,
    ItemType,
    Permission,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TransientConnectorError,
    WriteOptions,
)
from ocm.connectors import interface as interface_module
from ocm.connectors.fakes import (
    FakeChat,
    FakeConnector,
    FakeDB,
    FakeMail,
    FakeStorage,
    SimulatedCrash,
)
from ocm_connector_sdk import interface as sdk_interface

FAKES: list[type[FakeConnector]] = [FakeStorage, FakeMail, FakeChat, FakeDB]
T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
CTX = AuthContext(tenant_id="t1", connector_id="c1")


def run[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def main() -> T:
        return await fn()

    return asyncio.run(main())


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def copy_tree(
    src: FakeConnector, dst: FakeConnector, opts: WriteOptions | None = None
) -> dict[str, str]:
    """Minimal engine loop: enumerate, read, write each node under its mapped parent."""
    opts = opts or WriteOptions()
    dest_ids: dict[str | None, str] = {None: dst.root.dest_id}
    async for meta in src.enumerate(Scope()):
        parent = dst.ref(dest_ids[meta.parent_id])
        data = src.read(meta, chunk_size=4) if not meta.type.is_container else chunks()
        result = await dst.write(parent, meta, data, opts)
        dest_ids[meta.source_id] = result.ref.dest_id
    return {k: v for k, v in dest_ids.items() if k is not None}


def seed(fake: FakeConnector) -> tuple[ItemMeta, ItemMeta, ItemMeta]:
    folder = fake.add_container("box")
    a = fake.add_item("a", b"hello world", folder.source_id, created_at=T0, modified_at=T0)
    b = fake.add_item("b", b"", created_at=T0, modified_at=T0)
    return folder, a, b


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ----- interface -----


def test_interface_is_the_sdk_interface() -> None:
    """Built-in connectors and plugins share one set of classes (Req 4.1).

    The SDK's own tests keep ``ocm_connector_sdk.interface`` standard-library only.
    """
    assert interface_module.__all__ == sdk_interface.__all__
    for name in sdk_interface.__all__:
        assert getattr(interface_module, name) is getattr(sdk_interface, name), name


def test_connector_is_abstract() -> None:
    with pytest.raises(TypeError):
        Connector()  # type: ignore[abstract]


def test_container_item_types() -> None:
    assert {t for t in ItemType if t.is_container} == {
        ItemType.FOLDER,
        ItemType.CHANNEL,
        ItemType.TABLE,
    }


def test_token_secrets_are_not_in_repr() -> None:
    tokens = run(lambda: FakeStorage().authorize(CTX))
    assert tokens.access_token not in repr(tokens)
    assert tokens.refresh_token is not None and tokens.refresh_token not in repr(tokens)


# ----- fakes: identity and capabilities -----


@pytest.mark.parametrize(
    ("cls", "kind", "container", "leaf"),
    [
        (FakeStorage, "storage", ItemType.FOLDER, ItemType.FILE),
        (FakeMail, "mail", ItemType.FOLDER, ItemType.MESSAGE),
        (FakeChat, "chat", ItemType.CHANNEL, ItemType.POST),
        (FakeDB, "database", ItemType.TABLE, ItemType.RECORD),
    ],
)
def test_fake_kinds(
    cls: type[FakeConnector], kind: str, container: ItemType, leaf: ItemType
) -> None:
    fake = cls()
    assert isinstance(fake, Connector)
    assert fake.kind == kind
    assert fake.interface_version == INTERFACE_VERSION
    assert fake.capabilities == cls.default_capabilities
    folder, a, _ = seed(fake)
    assert (folder.type, a.type) == (container, leaf)


def test_capabilities_are_configurable_per_instance() -> None:
    fake = FakeStorage(capabilities=[Capability.TIMESTAMPS])
    assert fake.supports(Capability.TIMESTAMPS)
    assert not fake.supports(Capability.HASH)
    assert FakeStorage().supports(Capability.HASH)
    with pytest.raises(CapabilityNotSupportedError) as exc:
        fake.require(Capability.VERSIONS)
    assert exc.value.capability is Capability.VERSIONS


def test_limits_are_configurable() -> None:
    limits = ProviderLimits(max_path_length=10)
    assert FakeStorage(limits=limits).limits() is limits


# ----- fakes: enumerate, read, write -----


@pytest.mark.parametrize("cls", FAKES)
def test_copy_preserves_structure_and_content(cls: type[FakeConnector]) -> None:
    src, dst = cls(), cls()
    _, a, b = seed(src)
    mapping = run(lambda: copy_tree(src, dst))

    assert {p: m.type for p, m in dst.snapshot().items()} == {
        p: m.type for p, m in src.snapshot().items()
    }
    assert dst.content(mapping[a.source_id]) == b"hello world"
    assert dst.content(mapping[b.source_id]) == b""
    copied = dst.meta(mapping[a.source_id])
    assert copied.hash == a.hash
    if dst.supports(Capability.TIMESTAMPS):
        assert copied.modified_at == T0


def test_enumerate_yields_parents_first_and_respects_scope() -> None:
    fake = FakeStorage()
    folder, a, b = seed(fake)
    sub = fake.add_container("sub", folder.source_id)
    c = fake.add_item("c", b"x", sub.source_id)

    order = [m.source_id for m in run(lambda: collect(fake.enumerate(Scope())))]
    assert order == [folder.source_id, a.source_id, sub.source_id, c.source_id, b.source_id]
    scoped = run(lambda: collect(fake.enumerate(Scope(root_ids=(sub.source_id,)))))
    assert [m.path for m in scoped] == ["/box/sub", "/box/sub/c"]
    recent = run(lambda: collect(fake.enumerate(Scope(modified_since=T0 + timedelta(1)))))
    assert a.source_id not in {m.source_id for m in recent}
    assert c.source_id in {m.source_id for m in recent}


def test_read_chunks_never_exceed_chunk_size() -> None:
    fake = FakeStorage()
    item = fake.add_item("f", bytes(range(10)))
    parts = run(lambda: collect(fake.read(item, chunk_size=3)))
    assert [len(p) for p in parts] == [3, 3, 3, 1]
    assert b"".join(parts) == bytes(range(10))


def test_meta_hash_follows_capability() -> None:
    assert FakeStorage().add_item("f", b"abc").hash == sha(b"abc")
    assert FakeStorage(capabilities=[]).add_item("f", b"abc").hash is None
    assert FakeMail().add_item("m", b"abc").hash is None


def test_timestamps_only_preserved_with_capability() -> None:
    src = FakeStorage()
    item = src.add_item("f", b"x", created_at=T0, modified_at=T0)
    later = T0 + timedelta(days=30)
    dst = FakeStorage(capabilities=[], clock=lambda: later)
    result = run(lambda: dst.write(dst.root, item, chunks(b"x"), WriteOptions()))
    assert dst.meta(result.ref.dest_id).modified_at == later


def test_conflict_policies_and_version_restore() -> None:
    dst = FakeStorage()
    existing = dst.add_item("doc.txt", b"v1")
    meta = FakeStorage().add_item("doc.txt", b"v2")

    skipped = run(lambda: dst.write(dst.root, meta, chunks(b"v2"), WriteOptions(conflict="skip")))
    assert skipped.action == "skipped"
    assert dst.content(existing.source_id) == b"v1"

    both = run(lambda: dst.write(dst.root, meta, chunks(b"v2"), WriteOptions(conflict="keep_both")))
    assert (both.action, both.ref.path) == ("created", "/doc (1).txt")

    over = run(lambda: dst.write(dst.root, meta, chunks(b"v2"), WriteOptions()))
    assert over.action == "overwritten"
    assert over.prior_version_id is not None
    assert dst.content(existing.source_id) == b"v2"
    run(lambda: dst.restore_version(over.ref, over.prior_version_id or ""))
    assert dst.content(existing.source_id) == b"v1"


def test_existing_folder_is_merged() -> None:
    dst = FakeStorage()
    folder = dst.add_container("box")
    result = run(lambda: dst.write(dst.root, folder, chunks(), WriteOptions()))
    assert (result.action, result.ref.dest_id) == ("skipped", folder.source_id)


def test_versions_and_resumable_require_capability() -> None:
    dst = FakeStorage(capabilities=[])
    meta = dst.add_item("f", b"x")
    with pytest.raises(CapabilityNotSupportedError):
        run(lambda: dst.restore_version(dst.ref(meta.source_id), "ver-1"))
    with pytest.raises(CapabilityNotSupportedError):
        run(lambda: dst.write(dst.root, meta, chunks(), WriteOptions(resumable=True)))


@pytest.mark.parametrize(
    ("name", "limits", "code"),
    [
        ("a:b", ProviderLimits(max_path_length=100, invalid_chars=frozenset(":")), "INVALID_NAME"),
        ("a/b", ProviderLimits(max_path_length=100), "INVALID_NAME"),
        (
            "con",
            ProviderLimits(max_path_length=100, reserved_names=frozenset({"CON"})),
            "INVALID_NAME",
        ),
        ("abcdef", ProviderLimits(max_path_length=100, max_name_length=5), "INVALID_NAME"),
        ("abcdef", ProviderLimits(max_path_length=6), "PATH_TOO_LONG"),
    ],
)
def test_write_enforces_limits(name: str, limits: ProviderLimits, code: str) -> None:
    dst = FakeStorage(limits=limits)
    meta = ItemMeta(source_id="s1", name=name, path=f"/{name}", type=ItemType.FILE)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: dst.write(dst.root, meta, chunks(b"x"), WriteOptions()))
    assert exc.value.code == code


def test_write_rejects_file_over_max_size() -> None:
    dst = FakeStorage(limits=ProviderLimits(max_path_length=100, max_file_size=3))
    meta = ItemMeta(source_id="s1", name="f", path="/f", type=ItemType.FILE)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: dst.write(dst.root, meta, chunks(b"ab", b"cd"), WriteOptions()))
    assert exc.value.code == "FILE_TOO_LARGE"
    assert dst.snapshot() == {}


# ----- fakes: permissions, delete, changes, auth -----


def test_permissions_round_trip_with_notify_flag() -> None:
    fake = FakeStorage()
    item = fake.add_item("f", b"x")
    perms = [Permission("a@example.com", "writer"), Permission("g@example.com", "reader", "group")]
    fake.set_permissions(item.source_id, perms)
    assert run(lambda: fake.read_permissions(item)) == perms

    dst = FakeStorage()
    target = dst.add_item("f", b"x")
    results = run(lambda: dst.write_permissions(dst.ref(target.source_id), perms, notify=False))
    assert [r.outcome for r in results] == ["applied", "applied"]
    assert all(r.applied_id and not r.notification_sent for r in results)
    assert dst.permissions_of(target.source_id) == perms

    with pytest.raises(CapabilityNotSupportedError):
        run(lambda: FakeMail().read_permissions(item))


def test_delete_removes_subtree() -> None:
    fake = FakeStorage()
    folder, _, b = seed(fake)
    run(lambda: fake.delete(fake.ref(folder.source_id)))
    assert list(fake.snapshot()) == ["/b"]
    assert fake.find("/box/a") is None
    assert fake.find("/b") == b


def test_change_feed_cursor_resumes_after_last_change() -> None:
    fake = FakeStorage()
    folder, a, _ = seed(fake)
    first = run(lambda: collect(fake.changes(None)))
    assert [c.kind for c in first] == ["created"] * 3

    fake.update_item(a.source_id, b"edited")
    fake.remove(folder.source_id)
    later = run(lambda: collect(fake.changes(first[-1].cursor)))
    assert [(c.kind, c.source_id) for c in later] == [
        ("modified", a.source_id),
        ("deleted", a.source_id),
        ("deleted", folder.source_id),
    ]
    assert later[0].item is not None and later[0].item.size == len(b"edited")
    assert later[-1].item is None
    assert run(lambda: collect(fake.changes(later[-1].cursor))) == []
    with pytest.raises(ConnectorError) as exc:
        run(lambda: collect(fake.changes("nope")))
    assert exc.value.code == "INVALID_CURSOR"


def test_change_feed_requires_capability_or_cdc() -> None:
    with pytest.raises(CapabilityNotSupportedError):
        run(lambda: collect(FakeChat().changes(None)))
    db = FakeDB()
    db.add_container("users")
    assert len(run(lambda: collect(db.changes(None)))) == 1


def test_require_auth_rejects_missing_or_expired_tokens() -> None:
    now = [T0]
    fake = FakeStorage(require_auth=True, clock=lambda: now[0], token_ttl=timedelta(minutes=5))
    item = fake.add_item("f", b"x")
    with pytest.raises(AuthExpiredError):
        run(lambda: collect(fake.read(item, 4)))

    tokens = run(lambda: fake.authorize(CTX))
    assert tokens.expires_at == T0 + timedelta(minutes=5)
    assert run(lambda: collect(fake.read(item, 4))) == [b"x"]

    now[0] = T0 + timedelta(minutes=5)
    with pytest.raises(AuthExpiredError):
        run(lambda: collect(fake.read(item, 4)))
    refreshed = run(lambda: fake.refresh(tokens))
    assert refreshed.access_token != tokens.access_token
    assert run(lambda: collect(fake.read(item, 4))) == [b"x"]


# ----- fault injection -----


def test_rate_limit_fault_then_success() -> None:
    fake = FakeStorage()
    item = fake.add_item("f", b"x")
    fake.faults.rate_limit("read", times=2, retry_after=7.5)

    for _ in range(2):
        with pytest.raises(RateLimitedError) as exc:
            run(lambda: collect(fake.read(item, 4)))
        assert exc.value.retry_after == 7.5
        assert exc.value.retryable
    assert run(lambda: collect(fake.read(item, 4))) == [b"x"]
    assert fake.calls["read"] == 3
    assert fake.faults.pending == 0


def test_rate_limit_without_retry_after_and_transient_errors() -> None:
    fake = FakeStorage()
    fake.faults.rate_limit("enumerate")
    fake.faults.transient("authorize")
    with pytest.raises(RateLimitedError) as exc:
        run(lambda: collect(fake.enumerate(Scope())))
    assert exc.value.retry_after is None
    with pytest.raises(TransientConnectorError):
        run(lambda: fake.authorize(CTX))


def test_fault_targets_one_item() -> None:
    fake = FakeStorage()
    a = fake.add_item("a", b"aa")
    b = fake.add_item("b", b"bb")
    fake.faults.transient("read", item_id=b.source_id)
    assert run(lambda: collect(fake.read(a, 4))) == [b"aa"]
    with pytest.raises(TransientConnectorError):
        run(lambda: collect(fake.read(b, 4)))


def test_crash_mid_read_escapes_exception_handlers() -> None:
    fake = FakeStorage()
    item = fake.add_item("f", b"abcdef")
    fake.faults.crash("read", after=1)
    received: list[bytes] = []

    async def reader() -> None:
        try:
            async for part in fake.read(item, 2):
                received.append(part)
        except Exception:  # noqa: S110 - proves engine-style handlers do not catch a crash
            pass

    with pytest.raises(SimulatedCrash):
        run(reader)
    assert received == [b"ab"]


def test_crash_mid_write_commits_nothing() -> None:
    src, dst = FakeStorage(), FakeStorage()
    item = src.add_item("f", b"abcdef")
    dst.faults.crash("write", after=2)
    with pytest.raises(SimulatedCrash):
        run(lambda: dst.write(dst.root, item, src.read(item, 2), WriteOptions()))
    assert dst.snapshot() == {}
    run(lambda: dst.write(dst.root, item, src.read(item, 2), WriteOptions()))
    assert dst.content(dst.children()[0].source_id) == b"abcdef"


def test_refresh_failure_can_be_injected() -> None:
    fake = FakeStorage()
    tokens = run(lambda: fake.authorize(CTX))
    fake.faults.fail("refresh", AuthRefreshError)
    with pytest.raises(AuthRefreshError):
        run(lambda: fake.refresh(tokens))


@pytest.mark.parametrize("op", ["read", "write"])
def test_hash_mismatch_keeps_size_but_changes_hash(op: Literal["read", "write"]) -> None:
    src, dst = FakeStorage(), FakeStorage()
    item = src.add_item("f", b"payload")
    (src if op == "read" else dst).faults.hash_mismatch(op)
    result = run(lambda: dst.write(dst.root, item, src.read(item, 3), WriteOptions()))
    assert result.size == item.size
    assert result.hash is not None and result.hash != item.hash


def test_hash_mismatch_on_empty_content_changes_size() -> None:
    src, dst = FakeStorage(), FakeStorage()
    item = src.add_item("f", b"")
    dst.faults.hash_mismatch()
    result = run(lambda: dst.write(dst.root, item, src.read(item, 3), WriteOptions()))
    assert (result.size, item.size) == (1, 0)


def test_invalid_fault_arguments_are_rejected() -> None:
    fake = FakeStorage()
    with pytest.raises(ValueError, match="times"):
        fake.faults.transient("read", times=0)
    with pytest.raises(ValueError, match="after"):
        fake.faults.crash("read", after=-1)
    fake.faults.crash("delete")
    fake.faults.clear()
    assert fake.faults.pending == 0
