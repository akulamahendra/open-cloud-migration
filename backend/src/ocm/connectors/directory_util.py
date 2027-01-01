"""Small helpers shared by the built-in connectors' directory listings (Req 5.1)."""

from __future__ import annotations

__all__ = ["text_or_none"]


def text_or_none(value: object) -> str | None:
    """``value`` stripped when it is a non-blank string, else None.

    Directory entries must not carry padded emails (the conformance suite checks it), and
    providers return absent attributes as null, missing or "".
    """
    if not isinstance(value, str):
        return None
    return value.strip() or None
