"""Unit tests for ChunkBuffer and upload strategy selection (Req 2.9, 2.10, 14.5)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from ocm.connectors.interface import Capability, CapabilityNotSupportedError, ProviderLimits
from ocm.content import ContentBytes
from ocm.engine.chunk_buffer import DEFAULT_CHUNK_SIZE, MIB, BufferReleasedError, ChunkBuffer
from ocm.engine.upload_strategy import (
    GIB,
    UploadStrategy,
    requires_resumable,
    select_upload_strategy,
)


async def source(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def drain(buf: ChunkBuffer, *parts: bytes) -> list[ContentBytes]:
    return [c async for c in buf.rechunk(source(*parts))]


def test_default_capacity_is_8_mib() -> None:
    assert DEFAULT_CHUNK_SIZE == 8 * MIB
    assert ChunkBuffer().capacity == 8 * MIB


def test_rejects_non_positive_capacity() -> None:
    with pytest.raises(ValueError):
        ChunkBuffer(0)


def test_rechunk_splits_and_joins_within_capacity() -> None:
    buf = ChunkBuffer(4)
    out = asyncio.run(drain(buf, b"ab", b"", b"cdefghij", b"k"))
    assert [bytes(c) for c in out] == [b"abcd", b"efgh", b"ijk"]
    assert all(isinstance(c, ContentBytes) for c in out)
    assert buf.peak == 4
    assert buf.held == 0
    assert buf.bytes_in == buf.bytes_out == 11


def test_write_accepts_only_what_fits() -> None:
    buf = ChunkBuffer(3)
    assert buf.write(b"abcde") == 3
    assert buf.write(b"x") == 0
    assert buf.held == buf.peak == 3


def test_release_on_exception_discards_data_and_blocks_reuse() -> None:
    buf = ChunkBuffer(8)
    with pytest.raises(RuntimeError, match="boom"), buf:
        buf.write(b"secret")
        raise RuntimeError("boom")
    assert buf.released and buf.held == 0 and buf.release_count == 1
    with pytest.raises(BufferReleasedError):
        buf.write(b"x")
    buf.release()  # idempotent
    assert buf.release_count == 2


def test_async_context_releases_after_partial_stream() -> None:
    buf = ChunkBuffer(4)

    async def main() -> None:
        async with buf:
            async for _ in buf.rechunk(source(b"abcdef")):
                break  # simulated failure / cancellation mid-transfer

    asyncio.run(main())
    assert buf.released and buf.held == 0


def test_repr_hides_content() -> None:
    buf = ChunkBuffer(16)
    buf.write(b"top-secret")
    assert "top-secret" not in repr(buf)


LIMITS = ProviderLimits(max_path_length=400)


@pytest.mark.parametrize(
    ("size", "limit", "expected"),
    [
        (0, None, False),
        (GIB - 1, None, False),
        (GIB, None, True),
        (5 * GIB, None, True),
        (4 * MIB, 4 * MIB, False),
        (4 * MIB + 1, 4 * MIB, True),
        (GIB, 10 * GIB, True),
    ],
)
def test_requires_resumable(size: int, limit: int | None, expected: bool) -> None:
    limits = ProviderLimits(max_path_length=400, simple_upload_limit=limit)
    assert requires_resumable(size, limits) is expected


def test_select_upload_strategy() -> None:
    assert select_upload_strategy(10, LIMITS) is UploadStrategy.SIMPLE
    assert select_upload_strategy(GIB, LIMITS) is UploadStrategy.RESUMABLE
    caps = {Capability.RESUMABLE_UPLOAD}
    assert select_upload_strategy(GIB, LIMITS, caps) is UploadStrategy.RESUMABLE
    assert select_upload_strategy(10, LIMITS, set()) is UploadStrategy.SIMPLE
    with pytest.raises(CapabilityNotSupportedError):
        select_upload_strategy(GIB, LIMITS, set())


def test_negative_size_rejected() -> None:
    with pytest.raises(ValueError):
        requires_resumable(-1, LIMITS)
