"""Marker type for user Content bytes.

Content (file bytes, message bodies, attachments, row values) must never reach
application logs or the AI path (Req 18.1, 26.5). Wrapping Content in
``ContentBytes`` lets infrastructure recognise it by type: the log redaction
processor in :mod:`ocm.logs` drops any value of this type.

``ContentBytes`` is a ``bytes`` subclass, so it can be passed anywhere bytes are
accepted. Slicing or concatenating returns plain ``bytes``; re-wrap the result
if it is still Content.
"""

from __future__ import annotations


class ContentBytes(bytes):
    """Bytes of user Content. ``repr``/``str`` show only the length."""

    __slots__ = ()

    def __repr__(self) -> str:
        return f"<ContentBytes len={len(self)}>"

    def __str__(self) -> str:
        return self.__repr__()
