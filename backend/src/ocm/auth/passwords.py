"""Argon2id password hashing for local accounts (Req 26.2).

Uses argon2-cffi's defaults (Argon2id, RFC 9106 low-memory profile). Hashes are PHC strings,
so parameters can be raised later; :func:`verify_password` reports when a stored hash
should be upgraded.
"""

from __future__ import annotations

from typing import Final

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type

__all__ = ["MIN_PASSWORD_LENGTH", "hash_password", "verify_dummy", "verify_password"]

MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 1024

_hasher: Final = PasswordHasher(type=Type.ID)
# Verified when the account does not exist so response time does not reveal valid emails.
_DUMMY_HASH: Final = _hasher.hash("ocm-dummy-password-for-timing")


def hash_password(password: str) -> str:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(
            f"password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters"
        )
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> tuple[bool, bool]:
    """Returns ``(valid, needs_rehash)``. Malformed hashes are treated as a mismatch."""
    if len(password) > MAX_PASSWORD_LENGTH:
        return False, False
    try:
        _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False, False
    return True, _hasher.check_needs_rehash(stored_hash)


def verify_dummy(password: str) -> None:
    verify_password(_DUMMY_HASH, password[:MAX_PASSWORD_LENGTH])
