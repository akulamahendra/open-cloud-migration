"""Transfer one Migration_Item from source to destination (design: Migration_Engine).

:func:`transfer_into` is the body of the ``transfer_item`` Celery task. It takes the session
and the source and destination explicitly, so tests run it on SQLite with the in-memory fake
connectors wrapped in :class:`~ocm.connectors.client.ConnectorClient`. For one item it:

1. checks the item is ``in_progress`` at the given ``attempt`` (otherwise another worker owns
   it and nothing is done);
2. resolves the destination parent from the parent item's recorded ``dest_id`` (folder
   hierarchy, Req 2.3); items whose parent is outside the job land in the job's
   destination root;
3. picks the conversion with :class:`FormatConverter` (Req 2.4, 2.5), lets
   :func:`~ocm.engine.feature_fallback.plan_fallbacks` decide the fallbacks for features
   the destination lacks (export, skip or fail proprietary formats, current version only,
   dropped timestamps or permissions, metadata sidecar; Req 3.3), and resolves the
   destination name and path with :class:`PathPolicy` (Req 2.6, 2.7);
4. streams Content through one bounded :class:`ChunkBuffer` (Req 2.9), released on every
   exit path including errors (Req 14.5), using a resumable session where required
   (Req 2.10); with the job's ``versions`` option and ``VERSIONS`` on both sides, prior
   versions are written oldest first, then the current one (Req 2.11);
5. verifies size and hash after every write with :func:`verify_integrity` (Req 2.8);
6. writes mapped library columns with ``write_fields`` (Req 3.4, see
   :mod:`ocm.engine.metadata_columns`) and the metadata sidecar when the plan asks for one;
7. records a :class:`WriteRecord` for the first destination write (and the sidecar), which
   is what rollback must undo (Req 8.1), stores the applied fallbacks in
   ``fallbacks_json``, and moves the item to its terminal state with
   ``UPDATE ... WHERE status='in_progress' AND attempt=:a``.

Source and destination are separate clients, so a tenant-to-tenant job (two
ConnectorInstances of one type, Req 3.5) needs nothing special here: destination ids live
only in ``dest_id`` and parents are found by ``(job_id, source_id)``, so equal ids on the two
sides cannot collide.

The read transaction is closed before any provider call, so no database transaction stays
open while Content streams. Connector errors fail the item with the error's code; when the
caller passes a :class:`~ocm.engine.retry.RetryPolicy`, the policy may re-queue it instead
(see :mod:`ocm.engine.retry`). Other exceptions propagate and leave the item
``in_progress`` for the dispatcher's lease reset.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Protocol, cast, get_args

import structlog
from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient
from ocm.connectors.interface import (
    Capability,
    ConflictPolicy,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemType,
    ProviderLimits,
    VersionMeta,
    WriteOptions,
    WriteResult,
)
from ocm.db.models import ItemStatus, MigrationItem, MigrationJob, WriteAction, WriteRecord
from ocm.engine.chunk_buffer import DEFAULT_CHUNK_SIZE, ChunkBuffer
from ocm.engine.feature_fallback import (
    Fallback,
    FallbackAction,
    FallbackPlan,
    FallbackRules,
    Feature,
    FeatureRequest,
    ItemAction,
    native_formats_of,
    plan_fallbacks,
)
from ocm.engine.format_converter import (
    UNSUPPORTED_FORMAT,
    Conversion,
    ConversionKind,
    FormatConverter,
)
from ocm.engine.integrity import INTEGRITY_MISMATCH, ExpectedContent, verify_integrity
from ocm.engine.item_meta import meta_from_item
from ocm.engine.metadata_columns import MetadataOptions, sidecar_document
from ocm.engine.path_policy import DEFAULT_RULE, PathPolicy, ResolvedPath, SubstitutionRule
from ocm.engine.upload_strategy import UploadStrategy, select_upload_strategy
from ocm.mapping.permissions import (
    AppliedPermissions,
    PermissionReader,
    PermissionTranslator,
    PermissionWriter,
)

if TYPE_CHECKING:
    from ocm.engine.retry import RetryPolicy

_log = structlog.get_logger(__name__)

PARENT_PENDING: Final = "PARENT_PENDING"
"""The parent folder has not been transferred yet; the item can be retried later."""
PARENT_FAILED: Final = "PARENT_FAILED"
"""The parent folder failed or was skipped, so the item has nowhere to go."""
INVALID_OPTIONS: Final = "INVALID_OPTIONS"

DEFAULT_DEST_ROOT: Final = DestRef("root", "/")

SIDECAR_SUFFIX: Final = ".metadata.json"
"""Name suffix of the metadata sidecar written next to a file (FeatureFallback)."""

__all__ = [
    "DEFAULT_DEST_ROOT",
    "INTEGRITY_MISMATCH",
    "INVALID_OPTIONS",
    "PARENT_FAILED",
    "PARENT_PENDING",
    "SIDECAR_SUFFIX",
    "UNSUPPORTED_FORMAT",
    "FieldWriter",
    "MigrationItemNotFoundError",
    "TransferDestination",
    "TransferOptions",
    "TransferOutcome",
    "TransferSource",
    "field_writer_for",
    "transfer_into",
]


class TransferSource(Protocol):
    """The source side of a transfer; :class:`ConnectorClient` implements it."""

    def supports(self, capability: Capability) -> bool: ...

    def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]: ...

    def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]: ...

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]: ...

    def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]: ...


class TransferDestination(Protocol):
    """The destination side of a transfer; :class:`ConnectorClient` implements it."""

    def supports(self, capability: Capability) -> bool: ...

    def limits(self) -> ProviderLimits: ...

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: Callable[[], AsyncIterator[bytes]],
        opts: WriteOptions,
    ) -> WriteResult: ...


class FieldWriter(Protocol):
    """Writes library column values on a written item (``SharePointConnector.write_fields``)."""

    def __call__(self, ref: DestRef, fields: Mapping[str, object]) -> Awaitable[object]: ...


def field_writer_for(dest: object) -> FieldWriter | None:
    """The destination's column writer, or None when it has no library columns (Req 3.4).

    Through a :class:`ConnectorClient` the call gets the client's token refresh and retries.
    """
    if isinstance(dest, ConnectorClient):
        found = getattr(dest.connector, "write_fields", None)
        if not callable(found):
            return None
        client, write = dest, cast(FieldWriter, found)

        def through_client(ref: DestRef, fields: Mapping[str, object]) -> Awaitable[object]:
            return client.call("write_fields", lambda: write(ref, fields))

        return through_client
    direct = getattr(dest, "write_fields", None)
    return cast(FieldWriter, direct) if callable(direct) else None


class MigrationItemNotFoundError(LookupError):
    def __init__(self, item_id: uuid.UUID) -> None:
        super().__init__(f"migration item {item_id} not found")
        self.item_id = item_id


def _bool(options: Mapping[str, Any], key: str, default: bool) -> bool:
    value = options.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"options_json.{key} must be a boolean")
    return value


@dataclass(frozen=True, slots=True)
class TransferOptions:
    """Transfer settings read from ``migration_jobs.options_json``.

    Keys: ``conflict`` (``overwrite`` | ``keep_both`` | ``skip``), ``preserve_timestamps``,
    ``versions`` (Req 2.11), ``convert_to_native`` (Req 2.5), ``permissions`` (copy
    permissions; Phase 3 applies them, FeatureFallback records when a side cannot),
    ``chunk_size`` (bytes), ``dest_root`` (``{"id": ..., "path": ...}``),
    ``name_substitution`` (the :class:`SubstitutionRule` fields), ``fallbacks`` (format
    rules, see :mod:`ocm.engine.feature_fallback`) and ``metadata`` (library columns, see
    :mod:`ocm.engine.metadata_columns`).
    """

    conflict: ConflictPolicy = "overwrite"
    preserve_timestamps: bool = True
    versions: bool = False
    convert_to_native: bool = False
    permissions: bool = False
    chunk_size: int = DEFAULT_CHUNK_SIZE
    dest_root: DestRef = DEFAULT_DEST_ROOT
    substitution: SubstitutionRule = DEFAULT_RULE
    fallbacks: FallbackRules = field(default_factory=FallbackRules)
    metadata: MetadataOptions = field(default_factory=MetadataOptions)

    @property
    def request(self) -> FeatureRequest:
        return FeatureRequest(
            versions=self.versions,
            timestamps=self.preserve_timestamps,
            permissions=self.permissions,
            metadata=self.metadata,
        )

    @classmethod
    def from_json(cls, options: Mapping[str, Any] | None) -> TransferOptions:
        opts = options or {}
        conflict = opts.get("conflict", "overwrite")
        if conflict not in get_args(ConflictPolicy):
            raise ValueError(f"options_json.conflict must be one of {get_args(ConflictPolicy)}")
        chunk_size = opts.get("chunk_size", DEFAULT_CHUNK_SIZE)
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
            raise ValueError("options_json.chunk_size must be a positive integer")
        dest_root = DEFAULT_DEST_ROOT
        raw_root = opts.get("dest_root")
        if raw_root is not None:
            if not isinstance(raw_root, Mapping) or not raw_root.get("id"):
                raise ValueError("options_json.dest_root must be {'id': ..., 'path': ...}")
            dest_root = DestRef(str(raw_root["id"]), str(raw_root.get("path") or "/"))
        raw_rule = opts.get("name_substitution") or {}
        if not isinstance(raw_rule, Mapping):
            raise ValueError("options_json.name_substitution must be an object")
        fields = ("replacement", "overrides", "reserved_suffix", "empty_name")
        unknown = set(raw_rule) - set(fields)
        if unknown:
            raise ValueError(f"unknown name_substitution keys: {sorted(unknown)}")
        return cls(
            conflict=cast(ConflictPolicy, conflict),
            preserve_timestamps=_bool(opts, "preserve_timestamps", True),
            versions=_bool(opts, "versions", False),
            convert_to_native=_bool(opts, "convert_to_native", False),
            permissions=_bool(opts, "permissions", False),
            chunk_size=chunk_size,
            dest_root=dest_root,
            substitution=SubstitutionRule(**{k: raw_rule[k] for k in fields if k in raw_rule}),
            fallbacks=FallbackRules.from_json(opts.get("fallbacks")),
            metadata=MetadataOptions.from_json(opts.get("metadata")),
        )


@dataclass(frozen=True, slots=True)
class TransferOutcome:
    item_id: uuid.UUID
    attempt: int
    status: ItemStatus  # the item's status after this call
    error_code: str | None = None
    dest_id: str | None = None
    # False when the item was not in_progress at ``attempt`` (before or after the transfer),
    # so this call did not change its status.
    applied: bool = True


# ----- transfer steps -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Step:
    """One destination write: a prior version or the current Content."""

    meta: ItemMeta
    open: Callable[[], AsyncIterator[bytes]]
    expected: ExpectedContent | None  # None: expect the number of bytes streamed


@dataclass(slots=True)
class _Copy:
    status: ItemStatus
    error_code: str | None = None
    first: WriteResult | None = None  # the first successful write, recorded for rollback
    final: WriteResult | None = None  # the write that holds the current Content
    # Other destination objects this transfer wrote (the metadata sidecar), for rollback.
    extra_writes: list[WriteResult] = field(default_factory=list)


class _Counter:
    __slots__ = ("bytes",)

    def __init__(self) -> None:
        self.bytes = 0


async def _aclose(iterator: AsyncIterator[bytes]) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()


def _through_buffer(
    buf: ChunkBuffer, open_stream: Callable[[], AsyncIterator[bytes]], counter: _Counter
) -> Callable[[], AsyncIterator[bytes]]:
    """A data factory for ``write``: each call streams afresh through the one buffer."""

    async def stream() -> AsyncIterator[bytes]:
        buf.clear()  # drop a partial chunk left by a failed attempt
        counter.bytes = 0
        source = open_stream()
        try:
            async for chunk in buf.rechunk(source):
                counter.bytes += len(chunk)
                yield chunk
        finally:
            await _aclose(source)

    return stream


async def _no_content() -> AsyncIterator[bytes]:
    return
    yield  # pragma: no cover - makes this an async generator


def _basename(path: str) -> str:
    return path.rstrip("/").rpartition("/")[2]


def _capabilities(side: TransferSource | TransferDestination) -> frozenset[Capability]:
    return frozenset(c for c in Capability if side.supports(c))


async def _steps(
    source: TransferSource,
    meta: ItemMeta,
    dest_meta: ItemMeta,
    conversion: Conversion,
    opts: TransferOptions,
    copy_versions: bool,
) -> list[_Step]:
    chunk = opts.chunk_size
    steps: list[_Step] = []
    # FeatureFallback decided this: VERSIONS on both sides and no conversion (Req 2.11).
    if copy_versions and conversion.kind is ConversionKind.NONE:
        for version in await source.list_versions(meta):  # oldest first (Req 2.11)
            steps.append(
                _Step(
                    meta=replace(
                        dest_meta,
                        size=version.size,
                        hash=version.hash,
                        hash_algorithm=version.hash_algorithm,
                        modified_at=version.modified_at or meta.modified_at,
                    ),
                    open=partial(source.read_version, meta, version.version_id, chunk),
                    expected=ExpectedContent(version.size, version.hash, version.hash_algorithm),
                )
            )
    if conversion.kind is ConversionKind.EXPORT:
        export_mime = cast(str, conversion.mime_type)
        steps.append(
            _Step(dest_meta, lambda: source.export(meta, export_mime, chunk), expected=None)
        )
    elif conversion.kind is ConversionKind.IMPORT:
        steps.append(_Step(dest_meta, lambda: source.read(meta, chunk), expected=None))
    else:
        steps.append(
            _Step(
                dest_meta,
                lambda: source.read(meta, chunk),
                expected=ExpectedContent(meta.size, meta.hash, meta.hash_algorithm),
            )
        )
    return steps


async def _copy_folder(
    dest: TransferDestination, parent: DestRef, dest_meta: ItemMeta, opts: TransferOptions
) -> _Copy:
    result = await dest.write(
        parent,
        dest_meta,
        _no_content,
        WriteOptions(conflict=opts.conflict, preserve_timestamps=opts.preserve_timestamps),
    )
    # An existing folder is merged into ("skipped" by the connector): the item is done.
    return _Copy(ItemStatus.DONE, first=result, final=result)


async def _copy_file(
    source: TransferSource,
    dest: TransferDestination,
    parent: DestRef,
    meta: ItemMeta,
    dest_meta: ItemMeta,
    conversion: Conversion,
    opts: TransferOptions,
    copy_versions: bool,
) -> _Copy:
    copy = _Copy(ItemStatus.FAILED)
    try:
        steps = await _steps(source, meta, dest_meta, conversion, opts, copy_versions)
        limits, caps = dest.limits(), _capabilities(dest)
        name = dest_meta.name
        async with ChunkBuffer(opts.chunk_size) as buf:
            for step in steps:
                counter = _Counter()
                strategy = select_upload_strategy(step.meta.size, limits, caps)
                write_opts = WriteOptions(
                    # Later versions must land on the object the first write produced.
                    conflict=opts.conflict if copy.first is None else "overwrite",
                    preserve_timestamps=opts.preserve_timestamps,
                    resumable=strategy is UploadStrategy.RESUMABLE,
                )
                result = await dest.write(
                    parent,
                    replace(step.meta, name=name),
                    _through_buffer(buf, step.open, counter),
                    write_opts,
                )
                if copy.first is None:
                    copy.first = result
                    # keep_both may have renamed the object; write later versions to it.
                    name = _basename(result.ref.path) or name
                    if result.action == "skipped":  # conflict policy "skip"
                        copy.status, copy.final = ItemStatus.SKIPPED, result
                        return copy
                expected = step.expected or ExpectedContent(counter.bytes)
                check = verify_integrity(expected, result)
                if not check.ok:
                    copy.error_code = check.error_code
                    return copy
                copy.final = result
    except ConnectorError as exc:
        copy.error_code = exc.code
        return copy
    copy.status = ItemStatus.DONE
    return copy


def _write_failed(target: str, code: str) -> Fallback:
    return Fallback(Feature.METADATA, FallbackAction.WRITE_FAILED, code, {"target": target})


async def _write_metadata(
    dest: TransferDestination,
    writer: FieldWriter | None,
    parent: DestRef,
    meta: ItemMeta,
    plan: FallbackPlan,
    copy: _Copy,
    policy: PathPolicy,
) -> list[Fallback]:
    """After the file write: set library columns, then write the metadata sidecar.

    The Content is already verified, so a failure here does not fail the item; it is
    recorded as a ``metadata``/``write_failed`` fallback in the item report.
    """
    final = copy.final
    if final is None or copy.status is not ItemStatus.DONE:
        return []
    failed: list[Fallback] = []
    if plan.fields and writer is not None:
        try:
            await writer(final.ref, plan.fields)
        except ConnectorError as exc:
            failed.append(_write_failed("columns", exc.code))
    if plan.sidecar:
        body = sidecar_document(meta, plan.sidecar)
        name = (_basename(final.ref.path) or meta.name) + SIDECAR_SUFFIX
        resolved = policy.resolve(parent.path, name, dest.limits())
        if not resolved.ok:
            failed.append(_write_failed("sidecar", resolved.error_code or "INVALID_NAME"))
            return failed
        sidecar_meta = ItemMeta(
            source_id=f"{meta.source_id}{SIDECAR_SUFFIX}",
            name=resolved.name,
            path=resolved.dest_path,
            type=ItemType.FILE,
            size=len(body),
            mime_type="application/json",
        )

        async def data() -> AsyncIterator[bytes]:
            yield body

        try:
            # The sidecar belongs to the item, so a retry replaces it.
            result = await dest.write(
                parent,
                sidecar_meta,
                data,
                WriteOptions(conflict="overwrite", preserve_timestamps=False),
            )
        except ConnectorError as exc:
            failed.append(_write_failed("sidecar", exc.code))
            return failed
        if result.action in ("created", "overwritten"):
            copy.extra_writes.append(result)
        if result.size != len(body):
            failed.append(_write_failed("sidecar", INTEGRITY_MISMATCH))
    return failed


async def _apply_permissions(
    source: TransferSource, dest: TransferDestination, claim: _Claim, copy: _Copy
) -> AppliedPermissions | None:
    """Translate and write the item's source permissions (Req 6.1-6.5).

    A failed read is logged and leaves the item done without permission rows: the Content
    is already written, and permission reconciliation reports the gap (Req 13).
    """
    translator, final = claim.permissions, copy.final
    if translator is None or final is None or claim.job_id is None:
        return None
    if not isinstance(source, PermissionReader) or not isinstance(dest, PermissionWriter):
        return None
    try:
        perms = await source.read_permissions(claim.meta)
    except ConnectorError as exc:
        _log.warning("permissions_read_failed", item_id=str(claim.item_id), error=exc.code)
        return None
    return await translator.apply(
        dest,
        final.ref,
        perms,
        tenant_id=claim.tenant_id,
        job_id=claim.job_id,
        item_id=claim.item_id,
    )


# ----- database -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Claim:
    tenant_id: uuid.UUID
    item_id: uuid.UUID
    attempt: int
    meta: ItemMeta
    options: TransferOptions | None
    parent: DestRef | None
    error_code: str | None  # set when the item fails before any provider call
    failure_count: int = 0
    max_retries: int = 0
    job_id: uuid.UUID | None = None
    # Set when the job copies permissions (Req 6); built before the read transaction ends.
    permissions: PermissionTranslator | None = None


def _load(session: Session, item: MigrationItem) -> _Claim:
    meta = meta_from_item(item)
    job = session.get(MigrationJob, item.job_id)
    if job is None:  # FK is CASCADE, so this means a broken database
        raise LookupError(f"migration job {item.job_id} not found")
    counts: dict[str, Any] = {
        "failure_count": item.failure_count or 0,
        "max_retries": job.max_retries or 0,
        "job_id": job.id,
    }

    def fail(code: str) -> _Claim:
        return _Claim(item.tenant_id, item.id, item.attempt, meta, None, None, code, **counts)

    try:
        options = TransferOptions.from_json(job.options_json)
    except (TypeError, ValueError):
        return fail(INVALID_OPTIONS)
    if options.permissions:
        try:
            counts["permissions"] = PermissionTranslator.for_job(session, job)
        except (TypeError, ValueError):
            return fail(INVALID_OPTIONS)

    parent = options.dest_root
    if meta.parent_id is not None:
        row = session.execute(
            select(MigrationItem.dest_id, MigrationItem.dest_path, MigrationItem.status).where(
                MigrationItem.job_id == item.job_id, MigrationItem.source_id == meta.parent_id
            )
        ).one_or_none()
        if row is not None:  # a parent outside the job's scope maps to the destination root
            if row.dest_id is None:
                failed = row.status in (ItemStatus.FAILED, ItemStatus.SKIPPED)
                return fail(PARENT_FAILED if failed else PARENT_PENDING)
            parent = DestRef(row.dest_id, row.dest_path or "/")
    return _Claim(item.tenant_id, item.id, item.attempt, meta, options, parent, None, **counts)


def _finish(
    session: Session,
    claim: _Claim,
    copy: _Copy,
    resolved: ResolvedPath | None,
    retry: RetryPolicy | None = None,
    fallbacks: list[Fallback] | None = None,
    permissions: AppliedPermissions | None = None,
) -> TransferOutcome:
    """Record writes and move the item to its next state.

    ``fallbacks`` replaces the item's ``fallbacks_json`` (None leaves it unchanged, for
    failures before the item was planned). ``permissions`` adds the item's permission
    rows and puts the applied permission ids on the WriteRecord of the final write.
    """
    written = [copy.first, *copy.extra_writes] if copy.first is not None else copy.extra_writes
    final_id = copy.final.ref.dest_id if copy.final is not None else None
    for result in written:
        if result is None or result.action not in ("created", "overwritten"):
            continue
        perms = permissions if result.ref.dest_id == final_id else None
        # Recorded even when a later step fails: the destination object exists either way.
        session.add(
            WriteRecord(
                tenant_id=claim.tenant_id,
                item_id=claim.item_id,
                dest_id=result.ref.dest_id,
                action=WriteAction(result.action),
                prior_version_id=result.prior_version_id,
                applied_permission_ids=list(perms.applied_ids) if perms else [],
                notification_sent=bool(perms and perms.notification_sent),
            )
        )
    if permissions is not None:
        session.add_all(permissions.records)  # the permission report (Req 6.3, 6.4)
    values: dict[str, Any] = {"status": copy.status, "error_code": copy.error_code}
    if fallbacks is not None:
        values["fallbacks_json"] = [f.to_json() for f in fallbacks] or None
    if resolved is not None:
        values["dest_path"] = resolved.dest_path
        values["original_name"] = resolved.original_name
    dest_id = None
    if copy.status in (ItemStatus.DONE, ItemStatus.SKIPPED) and copy.final is not None:
        dest_id = copy.final.ref.dest_id
        values.update(dest_id=dest_id, dest_path=copy.final.ref.path, dest_hash=copy.final.hash)
    status = copy.status
    if status is ItemStatus.FAILED and retry is not None:
        # Decided in the same conditional update, so the item is never briefly "failed"
        # while it still has retries left (Req 2.12).
        decision = retry.decide(copy.error_code, claim.failure_count, claim.max_retries)
        values["failure_count"] = decision.failure_count
        if decision.requeue:
            status = ItemStatus.PENDING
            values.update(
                status=status,
                claimed_at=None,
                next_attempt_at=retry.clock() + timedelta(seconds=decision.delay_seconds),
            )
    stmt = (
        update(MigrationItem)
        .where(
            MigrationItem.id == claim.item_id,
            MigrationItem.status == ItemStatus.IN_PROGRESS,
            MigrationItem.attempt == claim.attempt,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    applied = cast(CursorResult[Any], session.execute(stmt)).rowcount == 1
    session.commit()
    _log.info(
        "item_transferred",
        item_id=str(claim.item_id),
        attempt=claim.attempt,
        status=status.value,
        error_code=copy.error_code,
        applied=applied,
    )
    if not applied:
        current = session.get(MigrationItem, claim.item_id, populate_existing=True)
        status = current.status if current is not None else copy.status
        return TransferOutcome(claim.item_id, claim.attempt, status, copy.error_code, None, False)
    return TransferOutcome(claim.item_id, claim.attempt, status, copy.error_code, dest_id)


async def transfer_into(
    session: Session,
    item_id: uuid.UUID,
    attempt: int,
    source: TransferSource,
    dest: TransferDestination,
    *,
    path_policy: PathPolicy | None = None,
    retry: RetryPolicy | None = None,
) -> TransferOutcome:
    """Transfer one claimed item and commit its terminal state (see the module docstring).

    The caller (the dispatcher) has set the item to ``in_progress`` with ``attempt``. Commits
    the session: once to end the read transaction before streaming, and once with the
    WriteRecord and the conditional status update.

    Without ``retry`` a failed item ends ``failed``. With it, the policy decides in the same
    update whether the failure re-queues the item (status ``pending`` with backoff, returned
    in the outcome) or fails it for good (Req 2.12).
    """
    item = session.get(MigrationItem, item_id, populate_existing=True)
    if item is None:
        raise MigrationItemNotFoundError(item_id)
    if item.status != ItemStatus.IN_PROGRESS or item.attempt != attempt:
        return TransferOutcome(item_id, attempt, item.status, item.error_code, None, False)
    claim = _load(session, item)
    session.commit()  # no transaction stays open while Content streams

    if claim.error_code is not None or claim.options is None or claim.parent is None:
        return _finish(session, claim, _Copy(ItemStatus.FAILED, claim.error_code), None, retry)

    opts, meta, parent = claim.options, claim.meta, claim.parent
    policy = path_policy or PathPolicy(opts.substitution)
    if meta.type.is_container:
        conversion = Conversion(ConversionKind.NONE, meta.name, meta.mime_type)
    else:
        conversion = FormatConverter(convert_to_native=opts.convert_to_native).plan(
            meta.name, meta.mime_type, dest_native_import=dest.supports(Capability.NATIVE_IMPORT)
        )
    writer = field_writer_for(dest)
    plan = plan_fallbacks(
        meta,
        conversion,
        opts.request,
        _capabilities(source),
        _capabilities(dest),
        dest_fields=writer is not None,
        dest_formats=native_formats_of(dest),
        rules=opts.fallbacks,
    )
    fallbacks = list(plan.fallbacks)
    if plan.action is ItemAction.FAIL:  # UNSUPPORTED_FORMAT
        copy = _Copy(ItemStatus.FAILED, plan.error_code)
        return _finish(session, claim, copy, None, retry, fallbacks)
    if plan.action is ItemAction.SKIP:  # recorded in the item report (Req 3.3)
        return _finish(session, claim, _Copy(ItemStatus.SKIPPED), None, retry, fallbacks)
    conversion = plan.conversion
    if conversion.kind is ConversionKind.UNSUPPORTED:  # pragma: no cover - plan prevents it
        copy = _Copy(ItemStatus.FAILED, UNSUPPORTED_FORMAT)
        return _finish(session, claim, copy, None, retry, fallbacks)

    resolved = policy.resolve(parent.path, conversion.name, dest.limits())
    if not resolved.ok:  # PATH_TOO_LONG (Req 2.7)
        copy = _Copy(ItemStatus.FAILED, resolved.error_code)
        return _finish(session, claim, copy, resolved, retry, fallbacks)

    dest_meta = replace(
        meta, name=resolved.name, path=resolved.dest_path, mime_type=conversion.mime_type
    )
    if meta.type.is_container:
        try:
            copy = await _copy_folder(dest, parent, dest_meta, opts)
        except ConnectorError as exc:
            copy = _Copy(ItemStatus.FAILED, exc.code)
    else:
        copy = await _copy_file(
            source, dest, parent, meta, dest_meta, conversion, opts, plan.copy_versions
        )
        fallbacks += await _write_metadata(dest, writer, parent, meta, plan, copy, policy)
    applied = None
    if plan.write_permissions and copy.status is ItemStatus.DONE:
        applied = await _apply_permissions(source, dest, claim, copy)
    return _finish(session, claim, copy, resolved, retry, fallbacks, applied)
