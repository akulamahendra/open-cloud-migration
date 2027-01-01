"""In-memory fake Connectors for engine tests (design: Testing Strategy).

``FakeStorage``, ``FakeMail``, ``FakeChat`` and ``FakeDB`` implement :class:`Connector` over an
in-memory tree. Each instance takes a capability set and limits, and a :class:`FaultInjector`
that makes chosen calls fail with rate limits, transient errors, simulated worker crashes, or
hash mismatches (corrupted bytes on read or write).

Fakes record every call in ``calls`` (a Counter keyed by operation name), so tests can assert,
for example, that a resumed job did not read an already-transferred item again.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Literal

from .interface import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    Change,
    ChangeKind,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    DirectoryEntry,
    DirectoryKind,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionResult,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    VersionMeta,
    WriteAction,
    WriteOptions,
    WriteResult,
)

Op = Literal[
    "authorize",
    "refresh",
    "enumerate",
    "read",
    "write",
    "read_permissions",
    "write_permissions",
    "remove_permissions",
    "delete",
    "restore_version",
    "changes",
    "list_versions",
    "read_version",
    "export",
    "list_users",
    "list_groups",
]

ROOT_ID = "root"
HASH_ALGORITHM = "sha256"


class SimulatedCrash(BaseException):
    """A worker process dying mid-call.

    Derives from BaseException so ``except Exception`` handlers in engine code do not catch
    it, just as they would not survive a real crash. Nothing from the interrupted call is
    committed on the fake.
    """


@dataclass
class _Fault:
    op: Op
    error: Callable[[], BaseException] | None
    after: int  # stream ops: chunks or items produced before the error
    corrupt: bool
    item_id: str | None
    remaining: int


class FaultInjector:
    """Queue of faults consumed by matching fake calls, first registered first.

    ``item_id`` restricts a fault to calls about one item: the source id for ``read``,
    ``read_permissions`` and ``write`` (the id of the source item being written), and the
    destination id for ``write_permissions``, ``delete`` and ``restore_version``.
    """

    def __init__(self) -> None:
        self._faults: list[_Fault] = []

    def rate_limit(
        self,
        op: Op,
        *,
        times: int = 1,
        retry_after: float | None = None,
        item_id: str | None = None,
    ) -> None:
        self._add(op, lambda: RateLimitedError(retry_after=retry_after), times, item_id=item_id)

    def transient(self, op: Op, *, times: int = 1, item_id: str | None = None) -> None:
        self._add(op, TransientConnectorError, times, item_id=item_id)

    def fail(
        self,
        op: Op,
        error: Callable[[], BaseException],
        *,
        times: int = 1,
        after: int = 0,
        item_id: str | None = None,
    ) -> None:
        """Raise ``error()`` (for example ``AuthRefreshError``) from matching calls."""
        self._add(op, error, times, after=after, item_id=item_id)

    def crash(self, op: Op, *, after: int = 0, times: int = 1, item_id: str | None = None) -> None:
        """Raise :class:`SimulatedCrash`, for stream ops after ``after`` chunks or items."""
        self._add(op, SimulatedCrash, times, after=after, item_id=item_id)

    def hash_mismatch(
        self,
        op: Literal["read", "write"] = "write",
        *,
        times: int = 1,
        item_id: str | None = None,
    ) -> None:
        """Corrupt the bytes read (``read``) or stored (``write``) so hashes no longer match."""
        self._add(op, None, times, corrupt=True, item_id=item_id)

    def clear(self) -> None:
        self._faults.clear()

    @property
    def pending(self) -> int:
        return sum(f.remaining for f in self._faults)

    def _add(
        self,
        op: Op,
        error: Callable[[], BaseException] | None,
        times: int,
        *,
        after: int = 0,
        corrupt: bool = False,
        item_id: str | None = None,
    ) -> None:
        if times < 1 or after < 0:
            raise ValueError("times must be >= 1 and after must be >= 0")
        self._faults.append(_Fault(op, error, after, corrupt, item_id, times))

    def take(self, op: Op, item_id: str | None) -> _Fault | None:
        for fault in self._faults:
            if fault.op == op and fault.item_id in (None, item_id):
                fault.remaining -= 1
                if fault.remaining == 0:
                    self._faults.remove(fault)
                return fault
        return None


@dataclass
class _Node:
    id: str
    name: str
    type: ItemType
    parent_id: str | None
    created_at: datetime
    modified_at: datetime
    data: bytes = b""
    owner: str | None = None
    mime_type: str | None = None
    extra: dict[str, str] = field(default_factory=dict)
    children: list[str] = field(default_factory=list)
    # prior versions as (version_id, data, modified_at), oldest first
    versions: list[tuple[str, bytes, datetime]] = field(default_factory=list)
    permissions: list[tuple[str, Permission]] = field(default_factory=list)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _corrupt(data: bytes) -> bytes:
    if not data:
        return b"\x00"
    return bytes([data[0] ^ 0xFF]) + data[1:]


class FakeConnector(Connector):
    """Shared in-memory implementation. Use one of the kind-specific subclasses."""

    container_type: ClassVar[ItemType]
    leaf_type: ClassVar[ItemType]
    default_capabilities: ClassVar[frozenset[Capability]]
    default_limits: ClassVar[ProviderLimits]

    def __init__(
        self,
        *,
        capabilities: Iterable[Capability] | None = None,
        limits: ProviderLimits | None = None,
        faults: FaultInjector | None = None,
        clock: Callable[[], datetime] = _utcnow,
        require_auth: bool = False,
        token_ttl: timedelta = timedelta(hours=1),
    ) -> None:
        self.capabilities = frozenset(
            self.default_capabilities if capabilities is None else capabilities
        )
        self._limits = limits or self.default_limits
        self.faults = faults or FaultInjector()
        self.calls: Counter[str] = Counter()
        self.tokens: TokenSet | None = None
        self._clock = clock
        self._require_auth = require_auth
        self._token_ttl = token_ttl
        self._seq = 0
        now = clock()
        self._nodes: dict[str, _Node] = {
            ROOT_ID: _Node(ROOT_ID, "", self.container_type, None, now, now)
        }
        self._log: list[tuple[ChangeKind, str, ItemMeta | None]] = []
        # Directory accounts keyed by (kind, principal_id), in insertion order.
        self._directory: dict[tuple[DirectoryKind, str], DirectoryEntry] = {}

    # ----- test helpers (not part of the Connector interface) -----

    def add_user(
        self,
        email: str | None,
        *,
        principal_id: str | None = None,
        display_name: str | None = None,
        active: bool = True,
    ) -> DirectoryEntry:
        """Add (or replace, by ``principal_id``) a directory user."""
        return self._add_principal("user", email, principal_id, display_name, active)

    def add_group(
        self,
        email: str | None,
        *,
        principal_id: str | None = None,
        display_name: str | None = None,
    ) -> DirectoryEntry:
        """Add (or replace, by ``principal_id``) a directory group."""
        return self._add_principal("group", email, principal_id, display_name, True)

    def remove_principal(self, principal_id: str, kind: DirectoryKind = "user") -> None:
        del self._directory[(kind, principal_id)]

    def _add_principal(
        self,
        kind: DirectoryKind,
        email: str | None,
        principal_id: str | None,
        display_name: str | None,
        active: bool,
    ) -> DirectoryEntry:
        entry = DirectoryEntry(
            principal_id=principal_id or self._next_id(kind),
            kind=kind,
            email=email,
            display_name=display_name,
            active=active,
        )
        self._directory[(kind, entry.principal_id)] = entry
        return entry

    def add_container(
        self, name: str, parent_id: str = ROOT_ID, *, owner: str | None = None
    ) -> ItemMeta:
        return self._create(parent_id, name, self.container_type, b"", owner=owner)

    def add_item(
        self,
        name: str,
        data: bytes,
        parent_id: str = ROOT_ID,
        *,
        created_at: datetime | None = None,
        modified_at: datetime | None = None,
        owner: str | None = None,
        mime_type: str | None = None,
    ) -> ItemMeta:
        return self._create(
            parent_id,
            name,
            self.leaf_type,
            data,
            created_at=created_at,
            modified_at=modified_at,
            owner=owner,
            mime_type=mime_type,
        )

    def update_item(self, item_id: str, data: bytes) -> ItemMeta:
        """Replace an item's Content as a provider-side edit would (logs ``modified``)."""
        node = self._leaf(item_id)
        self._replace_data(node, data)
        return self._record("modified", node)

    def remove(self, item_id: str) -> None:
        """Delete a node and its descendants as a provider-side deletion would."""
        self._delete_subtree(self._node(item_id))

    def set_permissions(self, item_id: str, perms: Iterable[Permission]) -> None:
        node = self._node(item_id)
        node.permissions = [(self._next_id("perm"), p) for p in perms]

    def meta(self, item_id: str) -> ItemMeta:
        return self._meta(self._node(item_id))

    def content(self, item_id: str) -> bytes:
        return self._node(item_id).data

    def children(self, item_id: str = ROOT_ID) -> list[ItemMeta]:
        return [self._meta(self._nodes[c]) for c in self._node(item_id).children]

    def find(self, path: str) -> ItemMeta | None:
        for node in self._nodes.values():
            if node.id != ROOT_ID and self._path(node) == path:
                return self._meta(node)
        return None

    def snapshot(self) -> dict[str, ItemMeta]:
        """Every node except the root, keyed by path."""
        return {m.path: m for m in self._walk(self._nodes[ROOT_ID].children)}

    def permissions_of(self, item_id: str) -> list[Permission]:
        return [p for _, p in self._node(item_id).permissions]

    def version_ids(self, item_id: str) -> list[str]:
        return [v for v, _, _ in self._node(item_id).versions]

    def version_contents(self, item_id: str) -> list[bytes]:
        """Prior versions' Content, oldest first."""
        return [data for _, data, _ in self._node(item_id).versions]

    def ref(self, item_id: str) -> DestRef:
        return DestRef(item_id, self._path(self._node(item_id)))

    @property
    def root(self) -> DestRef:
        return DestRef(ROOT_ID, "/")

    # ----- Connector interface -----

    def limits(self) -> ProviderLimits:
        return self._limits

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        self._call("authorize", None)
        return self._issue_tokens()

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        self._call("refresh", None)
        if tokens.refresh_token is None:
            raise AuthRefreshError("no refresh token")
        return self._issue_tokens()

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        fault = self._call("enumerate", None, stream=True)
        self._check_auth()
        if scope.root_ids:
            for root_id in scope.root_ids:
                self._node(root_id)
            start = list(scope.root_ids)
        else:
            start = list(self._nodes[ROOT_ID].children)
        produced = 0
        for meta in self._walk(start):
            if (
                scope.modified_since is not None
                and not meta.type.is_container
                and meta.modified_at is not None
                and meta.modified_at < scope.modified_since
            ):
                continue
            self._maybe_raise(fault, produced)
            yield meta
            produced += 1
        self._maybe_raise(fault, produced)

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        fault = self._call("read", item.source_id, stream=True)
        self._check_auth()
        node = self._node(item.source_id)
        async for chunk in self._chunks(node.data, chunk_size, fault):
            yield chunk

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        fault = self._call("write", meta.source_id, stream=True)
        self._check_auth()
        if opts.resumable:
            self.require(Capability.RESUMABLE_UPLOAD)
        parent_node = self._container(parent.dest_id)
        is_container = meta.type.is_container
        body = await self._consume(data, fault)
        if is_container and body:
            raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
        if fault is not None and fault.corrupt:
            body = _corrupt(body)

        existing = self._child_named(parent_node, meta.name)
        name = meta.name
        if existing is not None:
            if opts.conflict == "keep_both":
                name = self._unique_name(parent_node, meta.name, is_container)
            elif existing.type.is_container != is_container:
                raise ConnectorError(f"{meta.name!r} exists with another type", code="CONFLICT")
            elif is_container or opts.conflict == "skip":
                # Folders merge: writing an existing folder returns it unchanged.
                return self._result(existing, "skipped")
            else:
                prior = self._replace_data(existing, body)
                self._apply_metadata(existing, meta, opts)
                self._record("modified", existing)
                return self._result(existing, "overwritten", prior)

        self._check_name(parent_node, name)
        created_at = modified_at = None
        if opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS):
            created_at, modified_at = meta.created_at, meta.modified_at
        created = self._create(
            parent_node.id,
            name,
            self.container_type if is_container else self.leaf_type,
            body,
            created_at=created_at,
            modified_at=modified_at,
            owner=meta.owner,
            mime_type=meta.mime_type,
            extra=dict(meta.extra),
        )
        return self._result(self._nodes[created.source_id], "created")

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        self.require(Capability.PERMISSIONS)
        self._call("read_permissions", item.source_id)
        self._check_auth()
        return self.permissions_of(item.source_id)

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        self.require(Capability.PERMISSIONS)
        self._call("write_permissions", ref.dest_id)
        self._check_auth()
        node = self._node(ref.dest_id)
        results = []
        for perm in perms:
            perm_id = self._next_id("perm")
            node.permissions.append((perm_id, perm))
            results.append(PermissionResult(perm.principal, perm.role, "applied", perm_id, notify))
        return results

    async def remove_permissions(self, ref: DestRef, permission_ids: list[str]) -> None:
        self.require(Capability.PERMISSIONS)
        self._call("remove_permissions", ref.dest_id)
        self._check_auth()
        node = self._node(ref.dest_id)
        drop = set(permission_ids)
        node.permissions = [(pid, p) for pid, p in node.permissions if pid not in drop]

    async def latest_cursor(self) -> str:
        """Change-feed position "now": ``changes()`` after it reports only later changes."""
        if not (self.supports(Capability.CHANGE_FEED) or self.supports(Capability.CDC)):
            self.require(Capability.CHANGE_FEED)
        return str(len(self._log))

    async def delete(self, ref: DestRef) -> None:
        self._call("delete", ref.dest_id)
        self._check_auth()
        if ref.dest_id == ROOT_ID:
            raise ConnectorError("cannot delete the root", code="INVALID_REQUEST")
        self._delete_subtree(self._node(ref.dest_id))

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        self.require(Capability.VERSIONS)
        self._call("restore_version", ref.dest_id)
        self._check_auth()
        node = self._leaf(ref.dest_id)
        for vid, data, _ in node.versions:
            if vid == version_id:
                self._replace_data(node, data)
                self._record("modified", node)
                return
        raise ItemNotFoundError(f"version {version_id} not found")

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        self.require(Capability.VERSIONS)
        self._call("list_versions", item.source_id)
        self._check_auth()
        hashed = self.supports(Capability.HASH)
        return [
            VersionMeta(
                version_id=vid,
                size=len(data),
                hash=hashlib.sha256(data).hexdigest() if hashed else None,
                hash_algorithm=HASH_ALGORITHM if hashed else None,
                modified_at=modified_at,
            )
            for vid, data, modified_at in self._leaf(item.source_id).versions
        ]

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        fault = self._call("read_version", item.source_id, stream=True)
        self._check_auth()
        for vid, data, _ in self._leaf(item.source_id).versions:
            if vid == version_id:
                async for chunk in self._chunks(data, chunk_size, fault):
                    yield chunk
                return
        raise ItemNotFoundError(f"version {version_id} not found")

    async def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]:
        """Render the item as ``mime_type``: the fake prefixes ``export:<mime>\\n`` to it."""
        self.require(Capability.EXPORT)
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        fault = self._call("export", item.source_id, stream=True)
        self._check_auth()
        data = f"export:{mime_type}\n".encode() + self._leaf(item.source_id).data
        async for chunk in self._chunks(data, chunk_size, fault):
            yield chunk

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        if not (self.supports(Capability.CHANGE_FEED) or self.supports(Capability.CDC)):
            self.require(Capability.CHANGE_FEED)
        fault = self._call("changes", None, stream=True)
        self._check_auth()
        try:
            start = 0 if cursor is None else int(cursor)
        except ValueError:
            raise ConnectorError(f"invalid cursor {cursor!r}", code="INVALID_CURSOR") from None
        if not 0 <= start <= len(self._log):
            raise ConnectorError(f"invalid cursor {cursor!r}", code="INVALID_CURSOR")
        for produced, index in enumerate(range(start, len(self._log))):
            self._maybe_raise(fault, produced)
            kind, item_id, meta = self._log[index]
            yield Change(kind, item_id, str(index + 1), meta)
        self._maybe_raise(fault, len(self._log) - start)

    def list_users(self) -> AsyncIterator[DirectoryEntry]:
        self.require(Capability.DIRECTORY)
        return self._list_directory("list_users", "user")

    def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        self.require(Capability.DIRECTORY)
        return self._list_directory("list_groups", "group")

    async def _list_directory(self, op: Op, kind: DirectoryKind) -> AsyncIterator[DirectoryEntry]:
        fault = self._call(op, None, stream=True)
        self._check_auth()
        entries = [e for (k, _), e in self._directory.items() if k == kind]
        for produced, entry in enumerate(entries):
            self._maybe_raise(fault, produced)
            yield entry
        self._maybe_raise(fault, len(entries))

    # ----- internals -----

    def _call(self, op: Op, item_id: str | None, *, stream: bool = False) -> _Fault | None:
        self.calls[op] += 1
        fault = self.faults.take(op, item_id)
        if fault is not None and fault.error is not None and (not stream or fault.after == 0):
            raise fault.error()
        return fault

    async def _chunks(
        self, data: bytes, chunk_size: int, fault: _Fault | None
    ) -> AsyncIterator[bytes]:
        if fault is not None and fault.corrupt:
            data = _corrupt(data)
        for index, offset in enumerate(range(0, len(data), chunk_size)):
            self._maybe_raise(fault, index)
            yield data[offset : offset + chunk_size]
        self._maybe_raise(fault, -(-len(data) // chunk_size))

    @staticmethod
    def _maybe_raise(fault: _Fault | None, produced: int) -> None:
        if fault is not None and fault.error is not None and fault.after == produced:
            raise fault.error()

    async def _consume(self, data: AsyncIterator[bytes], fault: _Fault | None) -> bytes:
        parts: list[bytes] = []
        size = 0
        max_size = self._limits.max_file_size
        chunks = 0
        async for chunk in data:
            chunks += 1
            size += len(chunk)
            if max_size is not None and size > max_size:
                raise ConnectorError("file exceeds provider limit", code="FILE_TOO_LARGE")
            parts.append(chunk)
            self._maybe_raise(fault, chunks)
        return b"".join(parts)

    def _check_auth(self) -> None:
        if not self._require_auth:
            return
        if self.tokens is None:
            raise AuthExpiredError("not authorized")
        if self.tokens.expires_at is not None and self._clock() >= self.tokens.expires_at:
            raise AuthExpiredError("access token expired")

    def _issue_tokens(self) -> TokenSet:
        n = self._next_id("token")
        self.tokens = TokenSet(f"access-{n}", f"refresh-{n}", self._clock() + self._token_ttl)
        return self.tokens

    def _check_name(self, parent: _Node, name: str) -> None:
        lim = self._limits
        if (
            not name
            or "/" in name
            or any(ch in lim.invalid_chars for ch in name)
            or name.upper() in lim.reserved_names
            or (lim.max_name_length is not None and len(name) > lim.max_name_length)
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = self._child_path(parent, name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    def _create(
        self,
        parent_id: str,
        name: str,
        item_type: ItemType,
        data: bytes,
        *,
        created_at: datetime | None = None,
        modified_at: datetime | None = None,
        owner: str | None = None,
        mime_type: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> ItemMeta:
        parent = self._container(parent_id)
        if self._child_named(parent, name) is not None:
            raise ConnectorError(f"{name!r} already exists", code="CONFLICT")
        now = self._clock()
        node = _Node(
            id=self._next_id("item"),
            name=name,
            type=item_type,
            parent_id=parent.id,
            created_at=created_at or now,
            modified_at=modified_at or now,
            data=data,
            owner=owner,
            mime_type=mime_type,
            extra=extra or {},
        )
        self._nodes[node.id] = node
        parent.children.append(node.id)
        return self._record("created", node)

    def _replace_data(self, node: _Node, data: bytes) -> str | None:
        prior_id = None
        if self.supports(Capability.VERSIONS):
            prior_id = self._next_id("ver")
            node.versions.append((prior_id, node.data, node.modified_at))
        node.data = data
        node.modified_at = self._clock()
        return prior_id

    def _apply_metadata(self, node: _Node, meta: ItemMeta, opts: WriteOptions) -> None:
        node.mime_type = meta.mime_type
        node.extra = dict(meta.extra)
        if opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS):
            node.created_at = meta.created_at or node.created_at
            node.modified_at = meta.modified_at or node.modified_at

    def _delete_subtree(self, node: _Node) -> None:
        for child_id in list(node.children):
            self._delete_subtree(self._nodes[child_id])
        if node.parent_id is not None:
            self._nodes[node.parent_id].children.remove(node.id)
        del self._nodes[node.id]
        self._log.append(("deleted", node.id, None))

    def _record(self, kind: ChangeKind, node: _Node) -> ItemMeta:
        meta = self._meta(node)
        self._log.append((kind, node.id, meta))
        return meta

    def _result(
        self, node: _Node, action: WriteAction, prior_version_id: str | None = None
    ) -> WriteResult:
        meta = self._meta(node)
        return WriteResult(
            ref=DestRef(node.id, meta.path),
            action=action,
            size=meta.size,
            hash=meta.hash,
            hash_algorithm=meta.hash_algorithm,
            prior_version_id=prior_version_id,
        )

    def _meta(self, node: _Node) -> ItemMeta:
        leaf = not node.type.is_container
        hashed = leaf and self.supports(Capability.HASH)
        return ItemMeta(
            source_id=node.id,
            name=node.name,
            path=self._path(node),
            type=node.type,
            parent_id=None if node.parent_id == ROOT_ID else node.parent_id,
            size=len(node.data),
            mime_type=node.mime_type,
            hash=hashlib.sha256(node.data).hexdigest() if hashed else None,
            hash_algorithm=HASH_ALGORITHM if hashed else None,
            created_at=node.created_at,
            modified_at=node.modified_at,
            version_count=len(node.versions) + 1 if leaf else 1,
            owner=node.owner,
            extra=dict(node.extra),
        )

    def _walk(self, ids: Iterable[str]) -> Iterable[ItemMeta]:
        for node_id in ids:
            node = self._nodes[node_id]
            yield self._meta(node)
            yield from self._walk(node.children)

    def _path(self, node: _Node) -> str:
        if node.parent_id is None:
            return "/"
        return self._child_path(self._nodes[node.parent_id], node.name)

    def _child_path(self, parent: _Node, name: str) -> str:
        return self._path(parent).rstrip("/") + "/" + name

    def _child_named(self, parent: _Node, name: str) -> _Node | None:
        for child_id in parent.children:
            if self._nodes[child_id].name == name:
                return self._nodes[child_id]
        return None

    def _unique_name(self, parent: _Node, name: str, is_container: bool) -> str:
        stem, dot, ext = name.rpartition(".")
        if is_container or not dot or not stem:
            stem, dot, ext = name, "", ""
        n = 1
        while True:
            candidate = f"{stem} ({n}){dot}{ext}"
            if self._child_named(parent, candidate) is None:
                return candidate
            n += 1

    def _node(self, item_id: str) -> _Node:
        try:
            return self._nodes[item_id]
        except KeyError:
            raise ItemNotFoundError(f"item {item_id} not found") from None

    def _container(self, item_id: str) -> _Node:
        node = self._node(item_id)
        if not node.type.is_container:
            raise ConnectorError(f"{item_id} is not a container", code="NOT_A_CONTAINER")
        return node

    def _leaf(self, item_id: str) -> _Node:
        node = self._node(item_id)
        if node.type.is_container:
            raise ConnectorError(f"{item_id} is a container", code="NOT_A_FILE")
        return node

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"


_GIB = 1024**3
_MIB = 1024**2


class FakeStorage(FakeConnector):
    kind: ClassVar[ConnectorKind] = "storage"
    container_type = ItemType.FOLDER
    leaf_type = ItemType.FILE
    default_capabilities = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,
            Capability.DIRECTORY,
        }
    )
    default_limits = ProviderLimits(
        max_path_length=400,
        max_name_length=255,
        invalid_chars=frozenset('/\\:*?"<>|'),
        reserved_names=frozenset({"CON", "PRN", "AUX", "NUL"}),
        max_file_size=250 * _GIB,
        simple_upload_limit=4 * _MIB,
    )


class FakeMail(FakeConnector):
    kind: ClassVar[ConnectorKind] = "mail"
    container_type = ItemType.FOLDER
    leaf_type = ItemType.MESSAGE
    default_capabilities = frozenset({Capability.TIMESTAMPS, Capability.CHANGE_FEED})
    default_limits = ProviderLimits(
        max_path_length=1024,
        max_name_length=255,
        invalid_chars=frozenset("/"),
        max_file_size=150 * _MIB,
    )


class FakeChat(FakeConnector):
    kind: ClassVar[ConnectorKind] = "chat"
    container_type = ItemType.CHANNEL
    leaf_type = ItemType.POST
    default_capabilities = frozenset({Capability.TIMESTAMPS, Capability.IMPORT_MODE})
    default_limits = ProviderLimits(
        max_path_length=512,
        max_name_length=128,
        invalid_chars=frozenset('/#:"'),
        max_file_size=40_000,
    )


class FakeDB(FakeConnector):
    kind: ClassVar[ConnectorKind] = "database"
    container_type = ItemType.TABLE
    leaf_type = ItemType.RECORD
    default_capabilities = frozenset({Capability.HASH, Capability.CDC})
    default_limits = ProviderLimits(
        max_path_length=255,
        max_name_length=63,
        invalid_chars=frozenset('/." '),
    )
