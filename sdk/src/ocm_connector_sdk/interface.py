"""The Connector interface (Req 1.1).

The Migration_Engine reaches providers only through :class:`Connector`. Content moves only
as async byte-chunk iterators (``read`` and ``write``); every other type here is metadata.

This is the canonical definition. The Platform re-exports it as ``ocm.connectors.interface``,
so a plugin class built on :class:`Connector` here is the same class the Migration_Engine
checks. The module depends on the standard library only; keep it that way so plugins pull
in no third-party packages through the SDK.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Literal

__all__ = [
    "INTERFACE_VERSION",
    "AuthContext",
    "AuthExpiredError",
    "AuthRefreshError",
    "Capability",
    "CapabilityNotSupportedError",
    "Change",
    "ChangeKind",
    "ConflictPolicy",
    "Connector",
    "ConnectorError",
    "ConnectorKind",
    "DestRef",
    "DirectoryEntry",
    "DirectoryKind",
    "ItemMeta",
    "ItemNotFoundError",
    "ItemType",
    "Permission",
    "PermissionOutcome",
    "PermissionResult",
    "PrincipalType",
    "ProviderLimits",
    "RateLimitedError",
    "Scope",
    "TokenSet",
    "TransientConnectorError",
    "VersionMeta",
    "WriteAction",
    "WriteOptions",
    "WriteResult",
]

INTERFACE_VERSION = "1.3.0"
"""Semantic version of this interface; plugins declare the version they implement (Req 4.2).

1.3.0 added :meth:`Connector.remove_permissions`, used by Batch rollback (Req 8.2). Its
default raises, so earlier plugins load unchanged; rollback then reports the permissions of
overwritten items as not removed.

1.2.0 added the optional ``Capability.DIRECTORY`` with :meth:`Connector.list_users` and
:meth:`Connector.list_groups`. Both have defaults that raise, so 1.0 and 1.1 plugins load
and behave unchanged.
"""

ConnectorKind = Literal["storage", "mail", "chat", "database"]
ConflictPolicy = Literal["overwrite", "keep_both", "skip"]
WriteAction = Literal["created", "overwritten", "skipped"]
ChangeKind = Literal["created", "modified", "deleted"]
PrincipalType = Literal["user", "group", "domain", "anyone"]
DirectoryKind = Literal["user", "group"]
PermissionOutcome = Literal[
    "applied", "skipped_external", "skipped_unmapped", "downgraded", "failed"
]


class Capability(StrEnum):
    """Optional provider features. The engine checks these before using a feature."""

    HASH = "hash"  # read and write report a content hash
    VERSIONS = "versions"  # version history and restore_version
    TIMESTAMPS = "timestamps"  # created/modified times can be set on write
    CHANGE_FEED = "change_feed"  # changes(cursor) for delta passes
    IMPORT_MODE = "import_mode"  # chat import/migration mode (original authors and times)
    CDC = "cdc"  # database change data capture, exposed through changes(cursor)
    PERMISSIONS = "permissions"  # read_permissions and write_permissions
    RESUMABLE_UPLOAD = "resumable_upload"  # resumable upload sessions for large writes
    EXPORT = "export"  # export(item, mime_type) renders native documents in another format
    # write converts an uploaded file to the provider's native format when meta.mime_type
    # names a native type (for example Office to Google Docs, Req 2.5)
    NATIVE_IMPORT = "native_import"
    # list_users (and list_groups where the provider has groups) read the account's
    # user directory, for user mapping (Req 5.1). Added in interface 1.2.
    DIRECTORY = "directory"


class ItemType(StrEnum):
    FOLDER = "folder"  # storage folder or mail folder
    FILE = "file"
    MESSAGE = "message"  # email message
    CHANNEL = "channel"  # chat channel or space
    POST = "post"  # chat message
    TABLE = "table"
    RECORD = "record"  # a batch of database rows

    @property
    def is_container(self) -> bool:
        return self in _CONTAINER_TYPES


_CONTAINER_TYPES = frozenset({ItemType.FOLDER, ItemType.CHANNEL, ItemType.TABLE})


@dataclass(frozen=True, slots=True)
class ItemMeta:
    """Metadata for one source node. Never carries Content."""

    source_id: str
    name: str
    path: str  # full path from the scope root, "/"-separated, e.g. "/Docs/a.txt"
    type: ItemType
    parent_id: str | None = None
    size: int = 0
    mime_type: str | None = None
    hash: str | None = None
    hash_algorithm: str | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    version_count: int = 1
    owner: str | None = None
    extra: Mapping[str, str] = field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class VersionMeta:
    """Metadata for one prior (non-current) version of a file. Never carries Content."""

    version_id: str
    size: int = 0
    hash: str | None = None
    hash_algorithm: str | None = None
    modified_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Permission:
    principal: str  # email, group address, domain, or "anyone"
    role: str  # provider role name, e.g. "writer", "reader", "owner"
    principal_type: PrincipalType = "user"
    external: bool = False  # principal is outside the source organization
    inherited: bool = False


@dataclass(frozen=True, slots=True)
class PermissionResult:
    principal: str
    role: str
    outcome: PermissionOutcome
    applied_id: str | None = None  # destination permission id, used by rollback (Req 8.1)
    notification_sent: bool = False


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """One user or group in the provider's directory (Req 5.1). Metadata only.

    ``principal_id`` is the provider's stable id for the account. ``email`` is the address
    used for mapping and in :class:`Permission` principals: the primary address, or the
    sign-in name when the provider has no separate mail attribute. ``active`` is False for
    suspended, disabled or deprovisioned accounts.
    """

    principal_id: str
    kind: DirectoryKind = "user"
    email: str | None = None
    display_name: str | None = None
    active: bool = True
    extra: Mapping[str, str] = field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class Change:
    """One change-feed or CDC entry. ``cursor`` resumes the feed after this change."""

    kind: ChangeKind
    source_id: str
    cursor: str
    item: ItemMeta | None = None  # None for deletions


@dataclass(frozen=True, slots=True)
class ProviderLimits:
    max_path_length: int
    max_name_length: int | None = None
    invalid_chars: frozenset[str] = frozenset()
    reserved_names: frozenset[str] = frozenset()
    max_file_size: int | None = None
    simple_upload_limit: int | None = None  # above this size a resumable session is required


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    scopes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthContext:
    tenant_id: str
    connector_id: str
    redirect_uri: str | None = None
    authorization_code: str | None = field(default=None, repr=False)
    params: Mapping[str, str] = field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class Scope:
    """What to enumerate. Empty ``root_ids`` means everything the connector can see."""

    root_ids: tuple[str, ...] = ()
    modified_since: datetime | None = None


@dataclass(frozen=True, slots=True)
class DestRef:
    dest_id: str
    path: str


@dataclass(frozen=True, slots=True)
class WriteOptions:
    conflict: ConflictPolicy = "overwrite"
    preserve_timestamps: bool = True
    resumable: bool = False


@dataclass(frozen=True, slots=True)
class WriteResult:
    ref: DestRef
    action: WriteAction
    # Bytes the destination stored. For a NATIVE_IMPORT conversion, the bytes it accepted.
    size: int = 0
    hash: str | None = None
    hash_algorithm: str | None = None
    prior_version_id: str | None = None  # set when an overwrite kept the prior version


class ConnectorError(Exception):
    """Provider error with a stable code. ``retryable`` errors go through ConnectorClient retry."""

    code: str = "CONNECTOR_ERROR"
    retryable: bool = False

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message or self.code)
        if code is not None:
            self.code = code


class RateLimitedError(ConnectorError):
    code = "RATE_LIMITED"
    retryable = True

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after  # seconds, from the provider's Retry-After if present


class TransientConnectorError(ConnectorError):
    code = "TRANSIENT"
    retryable = True


class AuthExpiredError(ConnectorError):
    code = "AUTH_EXPIRED"


class AuthRefreshError(ConnectorError):
    code = "AUTH_REFRESH_FAILED"


class ItemNotFoundError(ConnectorError):
    code = "NOT_FOUND"


class CapabilityNotSupportedError(ConnectorError):
    code = "CAPABILITY_NOT_SUPPORTED"

    def __init__(self, capability: Capability) -> None:
        super().__init__(f"capability not supported: {capability.value}")
        self.capability = capability


class Connector(ABC):
    """Common interface for every provider (Req 1.1).

    ``capabilities`` is a class-level default; an instance may narrow it (for example a
    tenant whose plan lacks version history), so the engine should call :meth:`supports`.
    """

    interface_version: ClassVar[str] = INTERFACE_VERSION
    kind: ClassVar[ConnectorKind]
    capabilities: frozenset[Capability] = frozenset()

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def require(self, capability: Capability) -> None:
        if capability not in self.capabilities:
            raise CapabilityNotSupportedError(capability)

    @abstractmethod
    async def authorize(self, ctx: AuthContext) -> TokenSet: ...

    @abstractmethod
    async def refresh(self, tokens: TokenSet) -> TokenSet: ...

    @abstractmethod
    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        """Yield every node in scope, each parent before its children."""

    @abstractmethod
    def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        """Yield the item's Content in chunks of at most ``chunk_size`` bytes."""

    @abstractmethod
    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult: ...

    @abstractmethod
    async def read_permissions(self, item: ItemMeta) -> list[Permission]: ...

    @abstractmethod
    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]: ...

    @abstractmethod
    async def delete(self, ref: DestRef) -> None:
        """Delete a destination object. Used only by rollback and deletion-sync."""

    @abstractmethod
    def limits(self) -> ProviderLimits: ...

    async def remove_permissions(self, ref: DestRef, permission_ids: list[str]) -> None:
        """Remove destination permissions by the ``applied_id`` that write_permissions returned.

        Used only by Batch rollback (Req 8.2). An id that no longer exists is ignored.
        Requires ``Capability.PERMISSIONS``. Added in interface 1.3.
        """
        raise CapabilityNotSupportedError(Capability.PERMISSIONS)

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        """Make ``version_id`` the current version. Requires ``Capability.VERSIONS``."""
        raise CapabilityNotSupportedError(Capability.VERSIONS)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior versions of a file, oldest first, excluding the current one.

        Requires ``Capability.VERSIONS``.
        """
        raise CapabilityNotSupportedError(Capability.VERSIONS)

    def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        """Yield one prior version's Content in chunks. Requires ``Capability.VERSIONS``."""
        raise CapabilityNotSupportedError(Capability.VERSIONS)

    def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]:
        """Yield a native document rendered as ``mime_type``. Requires ``Capability.EXPORT``."""
        raise CapabilityNotSupportedError(Capability.EXPORT)

    def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """Yield changes after ``cursor`` (all changes when None).

        Requires ``Capability.CHANGE_FEED`` (or ``Capability.CDC`` for databases).
        """
        raise CapabilityNotSupportedError(Capability.CHANGE_FEED)

    def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Yield every user in the account's directory, each once, with ``kind="user"``.

        Requires ``Capability.DIRECTORY``. Added in interface 1.2.
        """
        raise CapabilityNotSupportedError(Capability.DIRECTORY)

    def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Yield every group in the account's directory, each once, with ``kind="group"``.

        Requires ``Capability.DIRECTORY``. A connector that declares the capability but whose
        provider has no groups (or no groups API) may keep this default, which raises
        :class:`CapabilityNotSupportedError`; callers treat that as "no groups". Added in
        interface 1.2.
        """
        raise CapabilityNotSupportedError(Capability.DIRECTORY)
