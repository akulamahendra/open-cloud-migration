"""``LocalFolderConnector``: the reference Connector over a local directory (Req 4.1).

It implements every storage operation of :class:`~ocm_connector_sdk.interface.Connector` with
the standard library only, so plugin authors can read it as a worked example:

* Item ids are "/"-separated paths from the root (``"/Docs/a.txt"``); the root is ``"/"``.
  Every id is validated and resolved inside the root. ``..``, drive letters, alternate data
  streams and symbolic links are refused, so no id reaches a file outside the root.
* Hashes are SHA-256 of the file content (``Capability.HASH``).
* ``write`` sets the modified time with :func:`os.utime` (``Capability.TIMESTAMPS``). Creation
  times cannot be set portably, so ``created_at`` is reported when the OS has it and is not
  written.
* An overwrite or a restore keeps the replaced content as a prior version under the hidden
  ``.ocm-versions`` directory (``Capability.VERSIONS``).
* Permissions are stored as JSON sidecars under the hidden ``.ocm-state`` directory
  (``Capability.PERMISSIONS``). A local folder cannot send notifications.
* ``changes`` compares mtime scans (``Capability.CHANGE_FEED``). The cursor names the two
  scans it sits between, so a consumer that stops mid-batch resumes after the last change it
  saw, and edits made outside the connector are picked up too.
* Auth is the token-less path: ``authorize`` returns a fixed token without expiry, so the
  Platform never refreshes it.
* An optional :class:`RequestBudget` shows how to map provider throttling to
  :class:`~ocm_connector_sdk.interface.RateLimitedError` with ``retry_after``.

Content moves in chunks; blocking file I/O runs in worker threads (:func:`asyncio.to_thread`).
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import mimetypes
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, ClassVar, Final

from .interface import (
    AuthContext,
    Capability,
    Change,
    ChangeKind,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionResult,
    PrincipalType,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TokenSet,
    VersionMeta,
    WriteAction,
    WriteOptions,
    WriteResult,
)

__all__ = [
    "HASH_ALGORITHM",
    "ROOT_ID",
    "STATE_DIR",
    "VERSIONS_DIR",
    "LocalFolderConnector",
    "RequestBudget",
]

ROOT_ID: Final = "/"
HASH_ALGORITHM: Final = "sha256"
VERSIONS_DIR: Final = ".ocm-versions"
STATE_DIR: Final = ".ocm-state"
LOCAL_TOKEN: Final = "local"  # noqa: S105 - a fixed marker; the local folder needs no secret

_IS_WINDOWS: Final = os.name == "nt"
_HIDDEN_FOLDED: Final = frozenset({VERSIONS_DIR.casefold(), STATE_DIR.casefold()})
_CONTROL_CHARS: Final = frozenset(chr(c) for c in range(32))
WINDOWS_INVALID_CHARS: Final = frozenset('<>:"/\\|?*') | _CONTROL_CHARS
POSIX_INVALID_CHARS: Final = frozenset("/\0")
WINDOWS_DEVICE_NAMES: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}
)
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_VERSION_ID: Final = re.compile(r"^[0-9]{8}$")
_SNAPSHOT_TOKEN: Final = re.compile(r"^[0-9]{20}-[0-9a-f]{8}$")
_NO_SNAPSHOT: Final = "-"
_HASH_CACHE_MAX: Final = 10_000

# A scan entry: [is_dir, mtime_ns, size, inode]. Folders record only is_dir, so adding a
# child does not report the folder itself as modified.
_ScanEntry = list[int]
_Snapshot = dict[str, _ScanEntry]


class RequestBudget:
    """At most ``max_calls`` provider calls per ``per_seconds`` window (fixed window).

    A call over budget raises :class:`RateLimitedError` with ``retry_after`` set to the time
    left in the window, which is what a Connector should do with a provider's HTTP 429 and
    ``Retry-After`` header.
    """

    def __init__(
        self,
        max_calls: int,
        per_seconds: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_calls < 1 or per_seconds <= 0:
            raise ValueError("max_calls must be >= 1 and per_seconds must be > 0")
        self.max_calls = max_calls
        self.per_seconds = per_seconds
        self._clock = clock
        self._window_start = clock()
        self._used = 0

    def take(self) -> None:
        now = self._roll()
        if self._used >= self.max_calls:
            retry_after = max(0.0, self.per_seconds - (now - self._window_start))
            raise RateLimitedError("request budget exhausted", retry_after=retry_after)
        self._used += 1

    def exhaust(self) -> None:
        """Use the rest of the current window, as a provider does when it starts throttling."""
        self._roll()
        self._used = self.max_calls

    def _roll(self) -> float:
        now = self._clock()
        if now - self._window_start >= self.per_seconds:
            self._window_start, self._used = now, 0
        return now


@contextmanager
def _os_errors() -> Iterator[None]:
    """Translate OS errors into ConnectorErrors with stable codes (no absolute paths)."""
    try:
        yield
    except ConnectorError:
        raise
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ItemNotFoundError("item not found") from exc
    except PermissionError as exc:
        raise ConnectorError("permission denied", code="ACCESS_DENIED") from exc
    except OSError as exc:
        no_space = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
        code = "INSUFFICIENT_STORAGE" if exc.errno in no_space else "IO_ERROR"
        raise ConnectorError(f"{type(exc).__name__}: {exc.strerror}", code=code) from exc


def _to_ns(value: datetime) -> int:
    """Exact nanoseconds since the epoch; naive datetimes are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    delta = value - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _from_ns(ns: int) -> datetime:
    return _EPOCH + timedelta(microseconds=ns // 1_000)


def _invalid_path(item_id: str) -> ConnectorError:
    return ConnectorError(f"invalid item id {item_id!r}", code="INVALID_PATH")


def _diff(old: _Snapshot, new: _Snapshot) -> list[tuple[ChangeKind, str]]:
    """Deletions first (children before parents), then creations and edits (parents first)."""
    deleted = [i for i, e in old.items() if i not in new or new[i][0] != e[0]]
    created = [i for i, e in new.items() if i not in old or old[i][0] != e[0]]
    modified = [i for i, e in new.items() if i in old and e[0] == 0 == old[i][0] and old[i] != e]
    changes: list[tuple[ChangeKind, str]] = [("deleted", i) for i in sorted(deleted, reverse=True)]
    upserts: list[tuple[ChangeKind, str]] = [("created", i) for i in created]
    upserts += [("modified", i) for i in modified]
    return changes + sorted(upserts, key=lambda c: c[1])


class LocalFolderConnector(Connector):
    """Storage Connector over the directory ``root`` (see the module docstring)."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
        }
    )

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        create: bool = False,
        budget: RequestBudget | None = None,
        keep_snapshots: int = 32,
    ) -> None:
        path = Path(root)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise ValueError("root must be an existing directory")
        if keep_snapshots < 2:
            raise ValueError("keep_snapshots must be >= 2")
        self._root = Path(os.path.realpath(path))
        self.budget = budget
        self._keep_snapshots = keep_snapshots
        self._hash_cache: dict[tuple[str, int, int, int], str] = {}
        self._limits = self._build_limits()

    @property
    def root_path(self) -> Path:
        return self._root

    @property
    def root(self) -> DestRef:
        return DestRef(ROOT_ID, ROOT_ID)

    # ----- Connector interface -----

    def limits(self) -> ProviderLimits:
        return self._limits

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        return TokenSet(LOCAL_TOKEN)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        return tokens

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        self._take()
        with _os_errors():
            starts: list[tuple[str, Path, os.stat_result]] = []
            for root_id in scope.root_ids or (ROOT_ID,):
                path, st = self._stat_item(root_id)
                if root_id == ROOT_ID:
                    starts.extend(self._children(ROOT_ID, path))
                else:
                    starts.append((root_id, path, st))
            stack = starts[::-1]
            while stack:
                item_id, path, st = stack.pop()
                is_dir = stat.S_ISDIR(st.st_mode)
                if is_dir:
                    stack.extend(self._children(item_id, path)[::-1])
                elif scope.modified_since is not None and _from_ns(st.st_mtime_ns) < _aware(
                    scope.modified_since
                ):
                    continue
                yield await asyncio.to_thread(self._meta, item_id, path, st)

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._take()
        path = self._file(item.source_id)
        async for chunk in self._stream(path, chunk_size):
            yield chunk

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        self._take()
        with _os_errors():
            parent_path = self._dir(parent.dest_id)
            self._check_name(parent.dest_id, meta.name)
            is_container = meta.type.is_container
            name = meta.name
            existing = self._existing_child(parent_path, name)
            overwrite = False
            if existing is not None:
                existing_id = self._child_id(parent.dest_id, existing)
                existing_st = os.lstat(parent_path / existing)
                existing_is_dir = stat.S_ISDIR(existing_st.st_mode)
                if not (existing_is_dir or stat.S_ISREG(existing_st.st_mode)):
                    raise ConnectorError(f"{existing!r} is not a file or folder", code="CONFLICT")
                if opts.conflict == "keep_both":
                    name = self._unique_name(parent_path, meta.name, is_container)
                    self._check_name(parent.dest_id, name)
                elif existing_is_dir != is_container:
                    raise ConnectorError(f"{existing!r} exists with another type", code="CONFLICT")
                elif is_container or opts.conflict == "skip":
                    # Folders merge: writing an existing folder returns it unchanged.
                    return self._result(existing_id, "skipped")
                else:
                    name, overwrite = existing, True

            item_id = self._child_id(parent.dest_id, name)
            target = parent_path / name
            if is_container:
                await _drain(data, allow_content=False)
                os.mkdir(target)
                self._purge_sidecars(item_id)
                self._set_times(target, meta, opts)
                return self._result(item_id, "created")

            tmp = self._tmp_file()
            try:
                size, digest = await self._receive(data, tmp)
                prior = self._archive(item_id, target) if overwrite else None
                if not overwrite:
                    self._purge_sidecars(item_id)  # stale state of a file deleted outside us
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
            self._set_times(target, meta, opts)
            return WriteResult(
                ref=DestRef(item_id, item_id),
                action="overwritten" if overwrite else "created",
                size=size,
                hash=digest,
                hash_algorithm=HASH_ALGORITHM,
                prior_version_id=prior,
            )

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        self.require(Capability.PERMISSIONS)
        self._take()
        with _os_errors():
            self._stat_item(item.source_id)
            return [_permission(e) for e in self._load_permissions(item.source_id)]

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        self.require(Capability.PERMISSIONS)
        self._take()
        with _os_errors():
            self._stat_item(ref.dest_id)
            entries = self._load_permissions(ref.dest_id)
            results = []
            for perm in perms:
                perm_id = f"perm-{uuid.uuid4().hex[:12]}"
                entries.append(
                    {
                        "id": perm_id,
                        "principal": perm.principal,
                        "role": perm.role,
                        "principal_type": perm.principal_type,
                        "external": perm.external,
                        "inherited": perm.inherited,
                    }
                )
                # A local folder has no way to notify anyone, whatever ``notify`` says.
                results.append(PermissionResult(perm.principal, perm.role, "applied", perm_id))
            self._write_json(self._permissions_file(ref.dest_id), {"entries": entries})
            return results

    async def delete(self, ref: DestRef) -> None:
        self._take()
        with _os_errors():
            if ref.dest_id == ROOT_ID:
                raise ConnectorError("cannot delete the root", code="INVALID_REQUEST")
            path, st = self._stat_item(ref.dest_id)
            ids = [ref.dest_id]
            if stat.S_ISDIR(st.st_mode):
                ids += list(self._scan_from(ref.dest_id, path))
                await asyncio.to_thread(shutil.rmtree, path)
            else:
                path.unlink()
            for item_id in ids:
                self._purge_sidecars(item_id)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        self.require(Capability.VERSIONS)
        self._take()
        with _os_errors():
            self._file(item.source_id)
            versions = []
            for vpath in self._version_files(item.source_id):
                st = vpath.stat()
                versions.append(
                    VersionMeta(
                        version_id=vpath.name,
                        size=st.st_size,
                        hash=await asyncio.to_thread(self._hash_file, vpath, st),
                        hash_algorithm=HASH_ALGORITHM,
                        modified_at=_from_ns(st.st_mtime_ns),
                    )
                )
            return versions

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._take()
        self._file(item.source_id)
        path = self._version_path(item.source_id, version_id)
        async for chunk in self._stream(path, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        self.require(Capability.VERSIONS)
        self._take()
        with _os_errors():
            target = self._file(ref.dest_id)
            source = self._version_path(ref.dest_id, version_id)
            tmp = self._tmp_file()
            try:
                await asyncio.to_thread(shutil.copy2, source, tmp)
                self._archive(ref.dest_id, target)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        self.require(Capability.CHANGE_FEED)
        self._take()
        with _os_errors():
            base_token, base = _NO_SNAPSHOT, {}
            if cursor is not None:
                old_token, new_token, index = self._parse_cursor(cursor)
                old = self._load_snapshot(old_token)
                base_token, base = new_token, self._load_snapshot(new_token)
                pending = _diff(old, base)
                if index > len(pending):
                    raise ConnectorError(f"invalid cursor {cursor!r}", code="INVALID_CURSOR")
                for n in range(index, len(pending)):
                    change = self._change(pending[n], f"{old_token}:{new_token}:{n + 1}")
                    if change is not None:
                        yield change
            now = await asyncio.to_thread(self._scan_from, ROOT_ID, self._root)
            pending = _diff(base, now)
            if not pending:
                return
            token = self._save_snapshot(now)
            for n, entry in enumerate(pending):
                change = self._change(entry, f"{base_token}:{token}:{n + 1}")
                if change is not None:
                    yield change

    # ----- ids and paths -----

    def _parts(self, item_id: str) -> list[str]:
        if not item_id.startswith("/"):
            raise _invalid_path(item_id)
        if item_id == ROOT_ID:
            return []
        parts = item_id[1:].split("/")
        invalid = self._limits.invalid_chars
        for part in parts:
            if (
                part in ("", ".", "..")
                or any(ch in invalid for ch in part)
                or part.casefold() in _HIDDEN_FOLDED
            ):
                raise _invalid_path(item_id)
        return parts

    def _path(self, item_id: str) -> Path:
        """The filesystem path of ``item_id``, guaranteed to lie inside the root."""
        path = self._root.joinpath(*self._parts(item_id))
        probe = path
        while not os.path.lexists(probe) and probe != probe.parent:
            probe = probe.parent
        real = os.path.realpath(probe)
        # A difference means a symlink, junction or ``..`` somewhere on the way.
        inside = Path(real).is_relative_to(self._root)
        if not inside or os.path.normcase(real) != os.path.normcase(str(probe)):
            raise ConnectorError(f"{item_id!r} resolves outside the root", code="INVALID_PATH")
        return path

    def _stat_item(self, item_id: str) -> tuple[Path, os.stat_result]:
        path = self._path(item_id)
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            raise ItemNotFoundError(f"item {item_id!r} not found") from None
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            raise ItemNotFoundError(f"item {item_id!r} not found")
        return path, st

    def _file(self, item_id: str) -> Path:
        with _os_errors():
            path, st = self._stat_item(item_id)
        if stat.S_ISDIR(st.st_mode):
            raise ConnectorError(f"{item_id!r} is a folder", code="NOT_A_FILE")
        return path

    def _dir(self, item_id: str) -> Path:
        path, st = self._stat_item(item_id)
        if not stat.S_ISDIR(st.st_mode):
            raise ConnectorError(f"{item_id!r} is not a folder", code="NOT_A_CONTAINER")
        return path

    @staticmethod
    def _child_id(parent_id: str, name: str) -> str:
        return parent_id.rstrip("/") + "/" + name

    def _children(self, item_id: str, path: Path) -> list[tuple[str, Path, os.stat_result]]:
        """Folders and regular files directly under ``path``, by name. Symlinks are skipped."""
        children = []
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.casefold() in _HIDDEN_FOLDED or entry.is_symlink():
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
                    children.append((self._child_id(item_id, entry.name), Path(entry.path), st))
        return sorted(children, key=lambda c: c[0])

    def _scan_from(self, item_id: str, path: Path) -> _Snapshot:
        """Every descendant of ``item_id`` with its change signature."""
        snapshot: _Snapshot = {}
        stack = [(item_id, path)]
        while stack:
            parent_id, parent_path = stack.pop()
            for child_id, child_path, st in self._children(parent_id, parent_path):
                if stat.S_ISDIR(st.st_mode):
                    snapshot[child_id] = [1, 0, 0, 0]
                    stack.append((child_id, child_path))
                else:
                    snapshot[child_id] = [0, st.st_mtime_ns, st.st_size, st.st_ino]
        return snapshot

    # ----- metadata -----

    def _meta(self, item_id: str, path: Path, st: os.stat_result) -> ItemMeta:
        parent_id, _, name = item_id.rpartition("/")
        is_dir = stat.S_ISDIR(st.st_mode)
        birth = getattr(st, "st_birthtime", None)
        return ItemMeta(
            source_id=item_id,
            name=name,
            path=item_id,
            type=ItemType.FOLDER if is_dir else ItemType.FILE,
            parent_id=parent_id or None,
            size=0 if is_dir else st.st_size,
            mime_type=None if is_dir else mimetypes.guess_type(name)[0],
            hash=None if is_dir else self._hash_file(path, st),
            hash_algorithm=None if is_dir else HASH_ALGORITHM,
            created_at=datetime.fromtimestamp(birth, UTC) if birth is not None else None,
            modified_at=_from_ns(st.st_mtime_ns),
            version_count=1 if is_dir else len(self._version_files(item_id)) + 1,
        )

    def _hash_file(self, path: Path, st: os.stat_result) -> str:
        key = (str(path), st.st_mtime_ns, st.st_size, st.st_ino)
        cached = self._hash_cache.get(key)
        if cached is not None:
            return cached
        with open(path, "rb") as f:
            digest = hashlib.file_digest(f, HASH_ALGORITHM).hexdigest()
        if len(self._hash_cache) >= _HASH_CACHE_MAX:
            self._hash_cache.clear()
        self._hash_cache[key] = digest
        return digest

    def _result(self, item_id: str, action: WriteAction) -> WriteResult:
        path, st = self._stat_item(item_id)
        is_dir = stat.S_ISDIR(st.st_mode)
        return WriteResult(
            ref=DestRef(item_id, item_id),
            action=action,
            size=0 if is_dir else st.st_size,
            hash=None if is_dir else self._hash_file(path, st),
            hash_algorithm=None if is_dir else HASH_ALGORITHM,
        )

    @staticmethod
    def _set_times(path: Path, meta: ItemMeta, opts: WriteOptions) -> None:
        if opts.preserve_timestamps and meta.modified_at is not None:
            ns = _to_ns(meta.modified_at)
            os.utime(path, ns=(ns, ns))

    # ----- names and limits -----

    def _build_limits(self) -> ProviderLimits:
        hidden = frozenset({VERSIONS_DIR.upper(), STATE_DIR.upper(), ".", ".."})
        if _IS_WINDOWS:
            # Paths over MAX_PATH (260) fail unless the OS enables long paths.
            max_path = max(2, 259 - len(str(self._root)))
            return ProviderLimits(
                max_path_length=max_path,
                max_name_length=min(255, max_path - 1),  # the id adds a leading "/"
                invalid_chars=WINDOWS_INVALID_CHARS,
                reserved_names=hidden | WINDOWS_DEVICE_NAMES,
            )
        max_path = max(2, 4095 - len(os.fsencode(self._root)))
        return ProviderLimits(
            max_path_length=max_path,
            max_name_length=min(255, max_path - 1),
            invalid_chars=POSIX_INVALID_CHARS,
            reserved_names=hidden,
        )

    def _check_name(self, parent_id: str, name: str) -> None:
        lim = self._limits
        length = len(name) if _IS_WINDOWS else len(os.fsencode(name))
        if (
            not name
            or any(ch in lim.invalid_chars for ch in name)
            or name.upper() in lim.reserved_names
            or (lim.max_name_length is not None and length > lim.max_name_length)
            or (
                _IS_WINDOWS
                and (name[-1] in ". " or name.split(".")[0].upper() in WINDOWS_DEVICE_NAMES)
            )
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = self._child_id(parent_id, name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    @staticmethod
    def _existing_child(parent: Path, name: str) -> str | None:
        """The on-disk name matching ``name`` (case-insensitive filesystems included)."""
        if not os.path.lexists(parent / name):
            return None
        entries = os.listdir(parent)
        if name in entries:
            return name
        folded = name.casefold()
        return next((e for e in entries if e.casefold() == folded), name)

    def _unique_name(self, parent: Path, name: str, is_container: bool) -> str:
        stem, dot, ext = name.rpartition(".")
        if is_container or not dot or not stem:
            stem, dot, ext = name, "", ""
        n = 1
        while True:
            candidate = f"{stem} ({n}){dot}{ext}"
            if self._existing_child(parent, candidate) is None:
                return candidate
            n += 1

    # ----- content -----

    async def _stream(self, path: Path, chunk_size: int) -> AsyncIterator[bytes]:
        with _os_errors():
            f = await asyncio.to_thread(open, path, "rb")
        with _os_errors(), f:
            while chunk := await asyncio.to_thread(f.read, chunk_size):
                yield chunk

    async def _receive(self, data: AsyncIterator[bytes], tmp: Path) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        f = await asyncio.to_thread(open, tmp, "wb")
        with f:
            async for chunk in data:
                digest.update(chunk)
                size += len(chunk)
                await asyncio.to_thread(f.write, chunk)
            await asyncio.to_thread(_flush, f)
        return size, digest.hexdigest()

    def _tmp_file(self) -> Path:
        tmp_dir = self._root / STATE_DIR / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir / f"{uuid.uuid4().hex}.part"

    # ----- sidecars: versions, permissions, change-feed snapshots -----

    @staticmethod
    def _key(item_id: str) -> str:
        return hashlib.sha256(item_id.encode()).hexdigest()[:32]

    def _versions_dir(self, item_id: str) -> Path:
        return self._root / VERSIONS_DIR / self._key(item_id)

    def _version_files(self, item_id: str) -> list[Path]:
        vdir = self._versions_dir(item_id)
        if not vdir.is_dir():
            return []
        return sorted(p for p in vdir.iterdir() if _VERSION_ID.match(p.name))

    def _version_path(self, item_id: str, version_id: str) -> Path:
        path = self._versions_dir(item_id) / version_id
        if not _VERSION_ID.match(version_id) or not path.is_file():
            raise ItemNotFoundError(f"version {version_id!r} not found")
        return path

    def _archive(self, item_id: str, path: Path) -> str:
        """Keep the current content of ``path`` as the newest prior version."""
        vdir = self._versions_dir(item_id)
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "id").write_text(item_id, encoding="utf-8")
        existing = self._version_files(item_id)
        version_id = f"{int(existing[-1].name) + 1 if existing else 1:08d}"
        dest = vdir / version_id
        try:
            # The live file is replaced (not edited) right after this, so the hard link
            # keeps the old content without a copy.
            os.link(path, dest)
        except OSError:
            shutil.copy2(path, dest)
        return version_id

    def _permissions_file(self, item_id: str) -> Path:
        return self._root / STATE_DIR / "permissions" / f"{self._key(item_id)}.json"

    def _load_permissions(self, item_id: str) -> list[dict[str, object]]:
        path = self._permissions_file(item_id)
        if not path.is_file():
            return []
        entries: list[dict[str, object]] = json.loads(path.read_text("utf-8"))["entries"]
        return entries

    def _purge_sidecars(self, item_id: str) -> None:
        shutil.rmtree(self._versions_dir(item_id), ignore_errors=True)
        self._permissions_file(item_id).unlink(missing_ok=True)

    def _write_json(self, path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)

    def _feed_dir(self) -> Path:
        return self._root / STATE_DIR / "feed"

    def _save_snapshot(self, snapshot: _Snapshot) -> str:
        token = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
        self._write_json(self._feed_dir() / f"{token}.json", snapshot)
        saved = sorted(p for p in self._feed_dir().glob("*.json") if _SNAPSHOT_TOKEN.match(p.stem))
        for old in saved[: -self._keep_snapshots]:
            old.unlink(missing_ok=True)
        return token

    def _load_snapshot(self, token: str) -> _Snapshot:
        if token == _NO_SNAPSHOT:
            return {}
        path = self._feed_dir() / f"{token}.json"
        if not path.is_file():
            raise ConnectorError("cursor expired; start a new feed", code="INVALID_CURSOR")
        snapshot: _Snapshot = json.loads(path.read_text("utf-8"))
        return snapshot

    @staticmethod
    def _parse_cursor(cursor: str) -> tuple[str, str, int]:
        parts = cursor.split(":")
        if (
            len(parts) != 3
            or not (parts[0] == _NO_SNAPSHOT or _SNAPSHOT_TOKEN.match(parts[0]))
            or not _SNAPSHOT_TOKEN.match(parts[1])
            or not parts[2].isdigit()
        ):
            raise ConnectorError(f"invalid cursor {cursor!r}", code="INVALID_CURSOR")
        return parts[0], parts[1], int(parts[2])

    def _change(self, entry: tuple[ChangeKind, str], cursor: str) -> Change | None:
        kind, item_id = entry
        if kind == "deleted":
            return Change(kind, item_id, cursor)
        try:
            path, st = self._stat_item(item_id)
        except ItemNotFoundError:
            return None  # gone again since the scan; the next scan reports the deletion
        return Change(kind, item_id, cursor, self._meta(item_id, path, st))

    def _take(self) -> None:
        if self.budget is not None:
            self.budget.take()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _flush(f: BinaryIO) -> None:
    f.flush()
    os.fsync(f.fileno())


async def _drain(data: AsyncIterator[bytes], *, allow_content: bool) -> None:
    async for chunk in data:
        if chunk and not allow_content:
            raise ConnectorError("folders have no Content", code="INVALID_REQUEST")


_PRINCIPAL_TYPES: Final[dict[str, PrincipalType]] = {
    "user": "user",
    "group": "group",
    "domain": "domain",
    "anyone": "anyone",
}


def _permission(entry: dict[str, object]) -> Permission:
    return Permission(
        principal=str(entry["principal"]),
        role=str(entry["role"]),
        principal_type=_PRINCIPAL_TYPES.get(str(entry.get("principal_type")), "user"),
        external=bool(entry.get("external", False)),
        inherited=bool(entry.get("inherited", False)),
    )
