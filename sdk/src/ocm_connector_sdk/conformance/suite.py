"""The conformance tests. Subclass :class:`ConnectorConformance` to run them.

Every test builds a fresh :class:`ConformanceTarget` from the ``ocm_connector_factory``
fixture and runs its whole body, including cleanup, in one event loop. Tests for an optional
feature are skipped unless the connector declares the matching :class:`Capability`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest

from ..interface import (
    INTERFACE_VERSION,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    CapabilityNotSupportedError,
    Change,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    DirectoryEntry,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    PermissionOutcome,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TransientConnectorError,
    WriteOptions,
    WriteResult,
)
from .target import ConformanceTarget, ConnectorFactory

__all__ = ["ConnectorConformance", "Harness", "Session"]

T0 = datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC)
CHUNK = 7  # write chunk size, so multi-chunk paths are exercised
MULTI = bytes(range(256)) * 5
_DEFAULTS = WriteOptions()

_TYPES: dict[str, tuple[ItemType, ItemType]] = {
    "storage": (ItemType.FOLDER, ItemType.FILE),
    "mail": (ItemType.FOLDER, ItemType.MESSAGE),
    "chat": (ItemType.CHANNEL, ItemType.POST),
    "database": (ItemType.TABLE, ItemType.RECORD),
}


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), CHUNK):
        yield data[offset : offset + CHUNK]


async def _collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


def _check_directory(entries: list[DirectoryEntry], kind: str) -> None:
    ids: set[str] = set()
    for entry in entries:
        assert isinstance(entry, DirectoryEntry), f"expected DirectoryEntry, got {entry!r}"
        assert entry.kind == kind, f"{entry.principal_id}: kind {entry.kind!r} != {kind!r}"
        assert isinstance(entry.principal_id, str) and entry.principal_id, "empty principal_id"
        assert entry.principal_id not in ids, f"{entry.principal_id} listed twice"
        ids.add(entry.principal_id)
        if entry.email is not None:
            assert isinstance(entry.email, str) and entry.email, "email must be None or text"
            assert entry.email == entry.email.strip(), f"{entry.email!r} has outer spaces"
        assert isinstance(entry.active, bool)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class Session:
    """One test's view of the target: helpers that go through the Connector interface."""

    def __init__(self, target: ConformanceTarget) -> None:
        self.target = target
        self.connector: Connector = target.connector
        self.container_type, self.leaf_type = _TYPES[target.connector.kind]
        self._workspace: DestRef | None = None

    async def workspace(self) -> DestRef:
        """A fresh folder under the target root, deleted after the test."""
        if self._workspace is None:
            name = f"ocm-conformance-{uuid.uuid4().hex[:8]}"
            result = await self.write(self.target.root, self.folder(name))
            assert result.action == "created", "a new folder must be reported as created"
            self._workspace = result.ref
        return self._workspace

    async def cleanup(self) -> None:
        if self._workspace is not None:
            # Best effort: a throttled or broken connector must not mask the test result.
            with contextlib.suppress(ConnectorError):
                await self.connector.delete(self._workspace)

    def folder(self, name: str) -> ItemMeta:
        return ItemMeta(
            source_id=f"src:{name}", name=name, path=f"/{name}", type=self.container_type
        )

    def file(self, name: str, data: bytes, *, modified_at: datetime | None = None) -> ItemMeta:
        return ItemMeta(
            source_id=f"src:{name}",
            name=name,
            path=f"/{name}",
            type=self.leaf_type,
            size=len(data),
            created_at=modified_at,
            modified_at=modified_at,
        )

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: bytes = b"", opts: WriteOptions = _DEFAULTS
    ) -> WriteResult:
        return await self.connector.write(parent, meta, _chunks(data), opts)

    async def put(
        self, parent: DestRef, name: str, data: bytes, opts: WriteOptions = _DEFAULTS
    ) -> WriteResult:
        return await self.write(parent, self.file(name, data), data, opts)

    async def tree(self, ref: DestRef) -> list[ItemMeta]:
        return await _collect(self.connector.enumerate(Scope(root_ids=(ref.dest_id,))))

    async def meta(self, ref: DestRef) -> ItemMeta:
        items = await self.tree(ref)
        assert items, f"enumerate(root_ids=({ref.dest_id!r},)) yielded nothing"
        assert items[0].source_id == ref.dest_id, "a scope root must be yielded first"
        return items[0]

    async def content(self, item: ItemMeta, chunk_size: int = 64) -> bytes:
        parts = await _collect(self.connector.read(item, chunk_size))
        too_big = [len(p) for p in parts if len(p) > chunk_size]
        assert not too_big, f"read yielded chunks over chunk_size={chunk_size}: {too_big}"
        return b"".join(parts)

    async def changes(self, cursor: str | None) -> list[Change]:
        changes = await _collect(self.connector.changes(cursor))
        for change in changes:
            assert isinstance(change.cursor, str) and change.cursor, "every change needs a cursor"
            assert change.kind in ("created", "modified", "deleted")
            if change.kind == "deleted":
                assert change.item is None, "deletions carry no item"
            else:
                assert change.item is not None, f"{change.kind} changes carry the item"
        return changes

    def expected_hash(self, algorithm: str, data: bytes) -> str:
        hasher = self.target.hashers.get(algorithm)
        if hasher is not None:
            return hasher(data)
        name = algorithm.lower().replace("-", "")
        if name not in hashlib.algorithms_available:
            pytest.fail(
                f"unknown hash algorithm {algorithm!r}: add it to ConformanceTarget.hashers",
                pytrace=False,
            )
        return hashlib.new(name, data).hexdigest()


class Harness:
    """Runs one test body against a fresh target in its own event loop."""

    def __init__(self, factory: ConnectorFactory, workdir: Path) -> None:
        self.factory = factory
        self.workdir = workdir

    def run(
        self,
        body: Callable[[Session], Awaitable[None]],
        *,
        any_of: Iterable[Capability] = (),
    ) -> None:
        wanted = tuple(any_of)

        async def main() -> None:
            made = self.factory(self.workdir)
            target = made if isinstance(made, ConformanceTarget) else await made
            session = Session(target)
            try:
                if wanted and not any(target.connector.supports(c) for c in wanted):
                    names = " or ".join(c.value for c in wanted)
                    pytest.skip(f"connector does not declare {names}")
                await body(session)
            finally:
                await session.cleanup()
                if target.aclose is not None:
                    await target.aclose()

        asyncio.run(main())


@pytest.mark.ocm_conformance
class ConnectorConformance:
    """The ``ocm-conformance`` suite. Provide ``ocm_connector_factory`` and subclass as
    ``Test...``; the ``ocm_harness`` fixture comes from the SDK's pytest plugin."""

    # ----- declarations -----

    def test_declares_interface(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            c = s.connector
            assert isinstance(c, Connector)
            assert c.kind in get_args(ConnectorKind)
            major, minor, _ = (int(p) for p in c.interface_version.split("."))
            sdk_major, sdk_minor, _ = (int(p) for p in INTERFACE_VERSION.split("."))
            assert major == sdk_major, f"interface {c.interface_version} vs {INTERFACE_VERSION}"
            assert minor <= sdk_minor, f"interface {c.interface_version} is newer than the SDK"
            assert all(isinstance(cap, Capability) for cap in c.capabilities)

        ocm_harness.run(body)

    def test_limits_declared(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            lim = s.connector.limits()
            assert isinstance(lim, ProviderLimits)
            assert lim.max_path_length > 0
            if lim.max_name_length is not None:
                assert 0 < lim.max_name_length <= lim.max_path_length
            assert all(isinstance(ch, str) and len(ch) == 1 for ch in lim.invalid_chars)
            assert all(isinstance(name, str) and name for name in lim.reserved_names)
            if lim.max_file_size is not None:
                assert lim.max_file_size > 0
            if lim.simple_upload_limit is not None:
                assert lim.simple_upload_limit > 0
                if lim.max_file_size is not None:
                    assert lim.simple_upload_limit <= lim.max_file_size

        ocm_harness.run(body)

    # ----- enumerate, read, write -----

    def test_enumerate_read_write_round_trip(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            sub = await s.write(ws, s.folder("sub"))
            assert sub.action == "created"
            files = {
                "empty.txt": (ws, b""),
                "small.txt": (ws, b"hello"),
                "multi.bin": (sub.ref, MULTI),
            }
            refs = {}
            for name, (parent, data) in files.items():
                result = await s.put(parent, name, data)
                assert result.action == "created"
                assert result.size == len(data), f"{name}: size {result.size} != {len(data)}"
                refs[name] = result.ref

            items = await s.tree(ws)
            assert items[0].source_id == ws.dest_id
            by_id = {m.source_id: m for m in items}
            seen = {ws.dest_id}
            for meta in items[1:]:
                assert meta.parent_id in seen, f"{meta.path} was yielded before its parent"
                parent_meta = by_id[meta.parent_id or ""]
                assert meta.path == parent_meta.path.rstrip("/") + "/" + meta.name
                seen.add(meta.source_id)
            assert by_id[sub.ref.dest_id].type == s.container_type
            for name, (_, data) in files.items():
                meta = by_id[refs[name].dest_id]
                assert (meta.name, meta.type, meta.size) == (name, s.leaf_type, len(data))
                assert await s.content(meta, chunk_size=16) == data

        ocm_harness.run(body)

    def test_conflict_policies(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            first = await s.put(ws, "doc.txt", b"v1")
            skipped = await s.put(ws, "doc.txt", b"v2", WriteOptions(conflict="skip"))
            assert (skipped.action, skipped.ref.dest_id) == ("skipped", first.ref.dest_id)
            assert await s.content(await s.meta(first.ref)) == b"v1"

            over = await s.put(ws, "doc.txt", b"v2", WriteOptions(conflict="overwrite"))
            assert over.action == "overwritten"
            assert await s.content(await s.meta(over.ref)) == b"v2"

            both = await s.put(ws, "doc.txt", b"v3", WriteOptions(conflict="keep_both"))
            assert both.action == "created"
            assert both.ref.dest_id != over.ref.dest_id
            assert await s.content(await s.meta(both.ref)) == b"v3"
            assert await s.content(await s.meta(over.ref)) == b"v2"

            folder = await s.write(ws, s.folder("box"))
            merged = await s.write(ws, s.folder("box"))
            assert (merged.action, merged.ref.dest_id) == ("skipped", folder.ref.dest_id)

        ocm_harness.run(body)

    def test_delete_and_missing_items(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            box = await s.write(ws, s.folder("box"))
            inner = await s.put(box.ref, "inner.txt", b"x")
            loose = await s.put(ws, "loose.txt", b"y")
            loose_meta = await s.meta(loose.ref)

            await s.connector.delete(loose.ref)
            with pytest.raises(ItemNotFoundError):
                await s.content(loose_meta)
            with pytest.raises(ItemNotFoundError):
                await s.tree(loose.ref)

            await s.connector.delete(box.ref)
            remaining = {m.source_id for m in await s.tree(ws)}
            assert not remaining & {box.ref.dest_id, inner.ref.dest_id, loose.ref.dest_id}

        ocm_harness.run(body)

    # ----- optional features -----

    def test_hash_correctness(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            for name, data in (("h-empty", b""), ("h-small", b"hash me"), ("h-multi", MULTI)):
                result = await s.put(ws, name, data)
                assert result.hash and result.hash_algorithm, f"{name}: write reported no hash"
                expected = s.expected_hash(result.hash_algorithm, data)
                assert result.hash.lower() == expected.lower(), f"{name}: write hash is wrong"
                meta = await s.meta(result.ref)
                assert meta.hash and meta.hash_algorithm, f"{name}: enumerate reported no hash"
                assert meta.hash.lower() == s.expected_hash(meta.hash_algorithm, data).lower()

        ocm_harness.run(body, any_of=[Capability.HASH])

    def test_timestamps_preserved(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            tolerance = s.target.timestamp_tolerance
            kept = await s.write(ws, s.file("old.txt", b"o", modified_at=T0), b"o")
            meta = await s.meta(kept.ref)
            assert meta.modified_at is not None, "modified_at must be reported"
            drift = abs(_aware(meta.modified_at) - T0)
            assert drift <= tolerance, f"modified_at {meta.modified_at} != {T0}"

            fresh_meta = s.file("new.txt", b"n", modified_at=T0)
            fresh = await s.write(ws, fresh_meta, b"n", WriteOptions(preserve_timestamps=False))
            got = (await s.meta(fresh.ref)).modified_at
            assert got is not None and abs(_aware(got) - T0) > timedelta(days=1), (
                "preserve_timestamps=False must not apply the source time"
            )

        ocm_harness.run(body, any_of=[Capability.TIMESTAMPS])

    def test_versions(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            await s.put(ws, "ver.txt", b"version one")
            over = await s.put(ws, "ver.txt", b"version two!")
            assert over.action == "overwritten"
            prior = over.prior_version_id
            assert prior, "an overwrite must report the kept prior_version_id"
            meta = await s.meta(over.ref)

            versions = await s.connector.list_versions(meta)
            by_id = {v.version_id: v for v in versions}
            assert prior in by_id, f"{prior} missing from list_versions"
            assert by_id[prior].size == len(b"version one")
            if by_id[prior].hash and by_id[prior].hash_algorithm:
                expected = s.expected_hash(by_id[prior].hash_algorithm or "", b"version one")
                assert (by_id[prior].hash or "").lower() == expected.lower()
            parts = await _collect(s.connector.read_version(meta, prior, 4))
            assert all(len(p) <= 4 for p in parts)
            assert b"".join(parts) == b"version one"

            await s.connector.restore_version(over.ref, prior)
            assert await s.content(await s.meta(over.ref)) == b"version one"
            with pytest.raises(ConnectorError):
                await s.connector.restore_version(over.ref, "ocm-no-such-version")

        ocm_harness.run(body, any_of=[Capability.VERSIONS])

    def test_permissions_round_trip(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            target = await s.put(ws, "shared.txt", b"s")
            perms = list(s.target.sample_permissions)
            results = await s.connector.write_permissions(target.ref, perms, notify=False)
            assert len(results) == len(perms)
            outcomes = get_args(PermissionOutcome)
            for result in results:
                assert result.outcome in outcomes
                assert not result.notification_sent, "notify=False must not send notifications"
            applied = {(r.principal.lower(), r.role) for r in results if r.outcome == "applied"}
            assert applied, "no sample permission was applied"
            stored = await s.connector.read_permissions(await s.meta(target.ref))
            assert applied <= {(p.principal.lower(), p.role) for p in stored}

        ocm_harness.run(body, any_of=[Capability.PERMISSIONS])

    def test_change_feed(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            ws = await s.workspace()
            initial = await s.changes(None)
            assert initial, "changes(None) must report the workspace folder"
            cursor = initial[-1].cursor

            a = await s.put(ws, "feed-a.txt", b"a")
            b = await s.put(ws, "feed-b.txt", b"b")
            batch = await s.changes(cursor)
            for ref in (a.ref, b.ref):
                ours = [c for c in batch if c.source_id == ref.dest_id]
                assert ours and ours[-1].kind in ("created", "modified"), f"{ref.path} missing"
                assert ours[-1].item is not None and ours[-1].item.source_id == ref.dest_id

            # Resuming from a change's cursor yields what came after it.
            ids = {a.ref.dest_id, b.ref.dest_id}
            rest = await s.changes(batch[0].cursor)
            expected = {(c.kind, c.source_id) for c in batch[1:] if c.source_id in ids}
            assert expected <= {(c.kind, c.source_id) for c in rest if c.source_id in ids}

            await s.connector.delete(a.ref)
            after = await s.changes(batch[-1].cursor)
            assert any(c.kind == "deleted" and c.source_id == a.ref.dest_id for c in after)
            quiet = await s.changes(after[-1].cursor)
            assert not [c for c in quiet if c.source_id == a.ref.dest_id], (
                "a consumed change must not be reported again"
            )

        ocm_harness.run(body, any_of=[Capability.CHANGE_FEED, Capability.CDC])

    def test_directory_entries(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            users = await _collect(s.connector.list_users())
            _check_directory(users, "user")
            try:
                groups = await _collect(s.connector.list_groups())
            except CapabilityNotSupportedError:
                groups = []  # the provider has no groups
            _check_directory(groups, "group")

        ocm_harness.run(body, any_of=[Capability.DIRECTORY])

    def test_invalid_cursor_is_a_connector_error(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            with pytest.raises(ConnectorError):
                await s.changes("ocm-conformance-not-a-cursor")

        ocm_harness.run(body, any_of=[Capability.CHANGE_FEED, Capability.CDC])

    def test_undeclared_capabilities_raise(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            c = s.connector
            checked = 0
            if not c.supports(Capability.VERSIONS) or not c.supports(Capability.PERMISSIONS):
                ws = await s.workspace()
                meta = await s.meta((await s.put(ws, "plain.txt", b"p")).ref)
                if not c.supports(Capability.VERSIONS):
                    with pytest.raises(CapabilityNotSupportedError):
                        await c.list_versions(meta)
                    checked += 1
                if not c.supports(Capability.PERMISSIONS):
                    with pytest.raises(CapabilityNotSupportedError):
                        await c.read_permissions(meta)
                    checked += 1
            if not (c.supports(Capability.CHANGE_FEED) or c.supports(Capability.CDC)):
                with pytest.raises(CapabilityNotSupportedError):
                    await _collect(c.changes(None))
                checked += 1
            if not c.supports(Capability.DIRECTORY):
                with pytest.raises(CapabilityNotSupportedError):
                    await _collect(c.list_users())
                with pytest.raises(CapabilityNotSupportedError):
                    await _collect(c.list_groups())
                checked += 1
            if not checked:
                pytest.skip(
                    "connector declares versions, permissions, a change feed and a directory"
                )

        ocm_harness.run(body)

    # ----- errors -----

    def test_rate_limit_error_types(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            assert issubclass(RateLimitedError, ConnectorError)
            assert RateLimitedError.retryable and TransientConnectorError.retryable
            assert not (AuthExpiredError.retryable or AuthRefreshError.retryable)
            error = RateLimitedError(retry_after=3.0)
            assert (error.code, error.retry_after) == ("RATE_LIMITED", 3.0)

        ocm_harness.run(body)

    def test_throttling_raises_rate_limited_error(self, ocm_harness: Harness) -> None:
        async def body(s: Session) -> None:
            trigger = s.target.trigger_rate_limit
            if trigger is None:
                pytest.skip("ConformanceTarget.trigger_rate_limit is not set")
            ws = await s.workspace()
            pending = trigger()
            if asyncio.iscoroutine(pending) or isinstance(pending, asyncio.Future):
                await pending
            with pytest.raises(RateLimitedError) as exc:
                await s.tree(ws)
            assert exc.value.retryable and exc.value.code == "RATE_LIMITED"
            assert exc.value.retry_after is None or exc.value.retry_after >= 0

        ocm_harness.run(body)
