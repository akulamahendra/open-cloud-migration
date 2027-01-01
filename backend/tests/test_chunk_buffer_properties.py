"""Property test for ChunkBuffer (design Property 9).

Feature: open-cloud-migration, Property 9: Bounded chunk buffer and release

For any file size and chunk size, the bytes held by the ChunkBuffer never exceed the
chunk size, nothing is written to disk, and after any terminal item state (completed,
failed, cancelled) the buffer holds no data.

**Validates: Requirements 2.9, 14.5**
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final, Literal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ocm.engine.chunk_buffer import BufferReleasedError, ChunkBuffer

# --- disk-write detection ---------------------------------------------------------
# An audit hook records file, temp-file and memory-map activity while a scenario runs.
# Audit hooks cannot be removed, so the hook is installed once and gated by a flag.

_DISK_EVENTS: Final = frozenset(
    {"open", "os.open", "tempfile.mkstemp", "tempfile.mkdtemp", "mmap.__new__"}
)
_watch: dict[str, bool] = {"on": False}
_seen: list[tuple[str, object]] = []


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _watch["on"] and event in _DISK_EVENTS:
        _seen.append((event, args[0] if args else None))


sys.addaudithook(_audit)


@contextmanager
def no_disk_io() -> Iterator[list[tuple[str, object]]]:
    _seen.clear()
    _watch["on"] = True
    try:
        yield _seen
    finally:
        _watch["on"] = False


# --- scenario ---------------------------------------------------------------------

Outcome = Literal["complete", "source_error", "sink_error", "cancel"]


class TransferFailedError(Exception):
    """Simulated provider read/write failure."""


@dataclass
class Observed:
    max_held: int = 0
    chunks: list[bytes] = field(default_factory=list)


def _observe(buf: ChunkBuffer, obs: Observed) -> None:
    obs.max_held = max(obs.max_held, buf.held)
    assert buf.held <= buf.capacity


async def _source(
    parts: list[bytes], buf: ChunkBuffer, obs: Observed, fail_at: int | None
) -> AsyncIterator[bytes]:
    for i, part in enumerate(parts):
        if fail_at is not None and i == fail_at:
            raise TransferFailedError("source read failed")
        _observe(buf, obs)
        await asyncio.sleep(0)
        yield part
        _observe(buf, obs)


async def _transfer(
    buf: ChunkBuffer,
    parts: list[bytes],
    obs: Observed,
    *,
    source_fail_at: int | None,
    sink_fail_at: int | None,
    reached: asyncio.Event | None,
    stop_at: int | None,
) -> None:
    async with buf:
        async for chunk in buf.rechunk(_source(parts, buf, obs, source_fail_at)):
            _observe(buf, obs)
            assert 0 < len(chunk) <= buf.capacity
            if sink_fail_at is not None and len(obs.chunks) == sink_fail_at:
                raise TransferFailedError("destination write failed")
            obs.chunks.append(bytes(chunk))
            if reached is not None and len(obs.chunks) == stop_at:
                reached.set()
                await asyncio.Event().wait()  # parked until cancelled
            await asyncio.sleep(0)


async def _run(
    buf: ChunkBuffer, parts: list[bytes], outcome: Outcome, k: int, obs: Observed
) -> str:
    """Run one item to a terminal state; return the state actually reached."""
    if outcome == "cancel":
        reached = asyncio.Event()
        task = asyncio.create_task(
            _transfer(
                buf,
                parts,
                obs,
                source_fail_at=None,
                sink_fail_at=None,
                reached=reached,
                stop_at=k + 1,
            )
        )
        waiter = asyncio.create_task(reached.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if task.done():  # fewer chunks than stop_at: the item simply completed
            task.result()
            return "complete"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return "cancelled"
    try:
        await _transfer(
            buf,
            parts,
            obs,
            source_fail_at=k if outcome == "source_error" and k < len(parts) else None,
            sink_fail_at=k if outcome == "sink_error" else None,
            reached=None,
            stop_at=None,
        )
    except TransferFailedError:
        return "failed"
    return "complete"


@given(
    capacity=st.integers(min_value=1, max_value=64),
    parts=st.lists(st.binary(max_size=200), max_size=12),
    outcome=st.sampled_from(["complete", "source_error", "sink_error", "cancel"]),
    k=st.integers(min_value=0, max_value=10),
)
def test_bounded_buffer_and_release_async(
    capacity: int, parts: list[bytes], outcome: Outcome, k: int
) -> None:
    # Feature: open-cloud-migration, Property 9: Bounded chunk buffer and release
    buf = ChunkBuffer(capacity)
    obs = Observed()
    with no_disk_io() as disk:
        state = asyncio.run(_run(buf, parts, outcome, k, obs))
        assert disk == []

    data = b"".join(parts)
    # Bounded: never more than the chunk size held at once.
    assert buf.peak <= capacity
    assert obs.max_held <= capacity
    # Every chunk handed out but the last is exactly the chunk size.
    assert all(len(c) == capacity for c in obs.chunks[:-1])
    # Released and empty after any terminal state; no reuse afterwards.
    assert buf.released and buf.release_count == 1
    assert buf.held == 0
    with pytest.raises(BufferReleasedError):
        buf.write(b"x")
    # Whatever reached the destination is an in-order prefix of the source.
    out = b"".join(obs.chunks)
    assert data.startswith(out)
    if state == "complete":
        assert out == data
        assert buf.bytes_in == buf.bytes_out == len(data)
    else:
        assert buf.bytes_out <= buf.bytes_in <= len(data)


@given(
    capacity=st.integers(min_value=1, max_value=64),
    parts=st.lists(st.binary(max_size=200), max_size=12),
    fail_at=st.one_of(st.none(), st.integers(min_value=0, max_value=12)),
)
def test_bounded_buffer_and_release_sync(
    capacity: int, parts: list[bytes], fail_at: int | None
) -> None:
    # Feature: open-cloud-migration, Property 9: Bounded chunk buffer and release
    buf = ChunkBuffer(capacity)
    out: list[bytes] = []
    failed = False
    with no_disk_io() as disk:
        try:
            with buf:
                for i, part in enumerate(parts):
                    if i == fail_at:
                        raise TransferFailedError("mid-transfer failure")
                    view = memoryview(part)
                    while view:
                        view = view[buf.write(view) :]
                        assert buf.held <= capacity
                        if buf.full():
                            out.append(bytes(buf.flush()))
                if buf.held:
                    out.append(bytes(buf.flush()))
        except TransferFailedError:
            failed = True
        assert disk == []

    assert buf.peak <= capacity
    assert buf.released and buf.held == 0
    buf.release()  # idempotent
    assert buf.held == 0 and buf.release_count == 2
    if not failed:
        assert b"".join(out) == b"".join(parts)
