"""Bounded in-memory chunk buffer for streaming Content (Req 2.9, 14.5).

``transfer_item`` streams a file from the source ``read`` iterator to the destination
``write`` iterator through one :class:`ChunkBuffer` per Migration_Item. The buffer:

* holds at most ``capacity`` bytes at any time (default 8 MiB), whatever chunk sizes the
  source yields; oversized source chunks are split;
* lives only in process memory: it never opens files, temp files or memory maps;
* is released (zeroed, then emptied) on exit from ``with``/``async with``, which runs in a
  ``finally`` and so covers every terminal transition: completed, failed, cancelled or an
  exception. Release is idempotent; a released buffer refuses further writes.

Observability for design Property 9: :attr:`ChunkBuffer.held` is the bytes held now,
:attr:`ChunkBuffer.peak` the most ever held, :attr:`ChunkBuffer.released` and
:attr:`ChunkBuffer.release_count` show release, and :attr:`ChunkBuffer.bytes_in` /
:attr:`ChunkBuffer.bytes_out` count bytes streamed through.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Buffer
from types import TracebackType
from typing import Final, Self

from ocm.content import ContentBytes

MIB: Final = 1024 * 1024
DEFAULT_CHUNK_SIZE: Final = 8 * MIB


class BufferReleasedError(RuntimeError):
    """Raised when a released :class:`ChunkBuffer` is written to or flushed."""


class ChunkBuffer:
    """A transient, bounded, memory-only buffer for one Migration_Item's Content."""

    __slots__ = ("_buf", "_bytes_in", "_bytes_out", "_capacity", "_peak", "_release_count")

    def __init__(self, capacity: int = DEFAULT_CHUNK_SIZE) -> None:
        if capacity <= 0:
            raise ValueError(f"chunk buffer capacity must be positive: {capacity}")
        self._capacity = capacity
        self._buf = bytearray()
        self._peak = 0
        self._release_count = 0
        self._bytes_in = 0
        self._bytes_out = 0

    # --- observability -------------------------------------------------------------

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def held(self) -> int:
        """Bytes of Content currently held."""
        return len(self._buf)

    @property
    def peak(self) -> int:
        """Most bytes ever held at once; never exceeds :attr:`capacity`."""
        return self._peak

    @property
    def released(self) -> bool:
        return self._release_count > 0

    @property
    def release_count(self) -> int:
        """How many times :meth:`release` ran (only the first one discards data)."""
        return self._release_count

    @property
    def bytes_in(self) -> int:
        return self._bytes_in

    @property
    def bytes_out(self) -> int:
        return self._bytes_out

    # --- buffering -----------------------------------------------------------------

    def write(self, data: Buffer) -> int:
        """Append as much of ``data`` as fits; return the number of bytes accepted."""
        self._check_open()
        view = memoryview(data).cast("B")
        take = min(self._capacity - len(self._buf), len(view))
        if take > 0:
            self._buf += view[:take]
            self._bytes_in += take
            self._peak = max(self._peak, len(self._buf))
        return take

    def full(self) -> bool:
        return len(self._buf) >= self._capacity

    def flush(self) -> ContentBytes:
        """Return the held bytes as one chunk and empty the buffer."""
        self._check_open()
        chunk = ContentBytes(self._buf)
        self._buf.clear()
        self._bytes_out += len(chunk)
        return chunk

    async def rechunk(self, source: AsyncIterable[bytes]) -> AsyncIterator[ContentBytes]:
        """Re-emit ``source`` as chunks of exactly ``capacity`` bytes (the last may be shorter).

        Each chunk is handed out only after it has left the buffer, so the buffer never
        holds more than ``capacity`` bytes. Empty source chunks are ignored and no empty
        chunk is ever yielded.
        """
        async for data in source:
            view = memoryview(data)
            while view:
                accepted = self.write(view)
                view = view[accepted:]
                if self.full():
                    yield self.flush()
        if self._buf:
            yield self.flush()

    def clear(self) -> None:
        """Zero and drop held bytes but keep the buffer open, e.g. before a write retry.

        A stream that failed mid-chunk can leave a partial chunk behind; a retry must not
        send it again.
        """
        self._check_open()
        if self._buf:
            self._buf[:] = bytes(len(self._buf))
        self._buf.clear()

    # --- release -------------------------------------------------------------------

    def release(self) -> None:
        """Zero and discard any held Content (Req 14.5). Safe to call more than once."""
        if self._buf:
            self._buf[:] = bytes(len(self._buf))
        self._buf.clear()
        self._release_count += 1

    def _check_open(self) -> None:
        if self._release_count:
            raise BufferReleasedError("chunk buffer already released")

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def __repr__(self) -> str:  # never shows Content
        return (
            f"<ChunkBuffer capacity={self._capacity} held={len(self._buf)} "
            f"peak={self._peak} released={self.released}>"
        )
