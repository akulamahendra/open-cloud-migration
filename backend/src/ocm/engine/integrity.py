"""Post-transfer integrity verification (Req 2.8, design Property 8).

After a write, :func:`verify_integrity` compares what the destination reports
(:class:`~ocm.connectors.interface.WriteResult`) with what was expected. The item may be
marked done only when the result is ``ok``:

* the destination size equals the expected size, and
* when both sides report a hash, the hashes are equal. Hashes are compared only when both
  name the same algorithm (case and ``-``/``_`` ignored, two unnamed algorithms count as the
  same); hashes from different algorithms, such as Google's MD5 and OneDrive's
  quickXorHash, cannot be compared.

For an unconverted file the expectation is the source size and hash. For a converted file
(export or native import) the source hash does not describe the bytes sent, so the
expectation is the number of bytes streamed and no hash.

Pure: no I/O; the result depends only on the arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from ocm.connectors.interface import WriteResult

INTEGRITY_MISMATCH: Final = "INTEGRITY_MISMATCH"


@dataclass(frozen=True, slots=True)
class ExpectedContent:
    size: int
    hash: str | None = None
    hash_algorithm: str | None = None


@dataclass(frozen=True, slots=True)
class IntegrityResult:
    size_ok: bool
    hash_compared: bool  # both sides had a hash of the same algorithm
    hash_ok: bool  # True when hashes were not compared

    @property
    def ok(self) -> bool:
        return self.size_ok and self.hash_ok

    @property
    def error_code(self) -> str | None:
        return None if self.ok else INTEGRITY_MISMATCH


def _algorithm(name: str | None) -> str | None:
    return None if name is None else name.lower().replace("-", "").replace("_", "")


def hashes_comparable(
    a: str | None, a_algorithm: str | None, b: str | None, b_algorithm: str | None
) -> bool:
    return a is not None and b is not None and _algorithm(a_algorithm) == _algorithm(b_algorithm)


def verify_integrity(expected: ExpectedContent, actual: WriteResult) -> IntegrityResult:
    """Compare a write result with the expected size and, when comparable, hash."""
    size_ok = actual.size == expected.size
    compared = hashes_comparable(
        expected.hash, expected.hash_algorithm, actual.hash, actual.hash_algorithm
    )
    hash_ok = not compared or expected.hash == actual.hash
    return IntegrityResult(size_ok=size_ok, hash_compared=compared, hash_ok=hash_ok)
