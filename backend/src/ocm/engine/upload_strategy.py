"""Upload strategy selection (Req 2.10).

A file uses a resumable upload session iff its size is at least 1 GiB, or it is above the
destination's ``ProviderLimits.simple_upload_limit`` (when the provider declares one).
Everything here is pure: the result depends only on the arguments (design Property 10).
"""

from __future__ import annotations

from collections.abc import Collection
from enum import StrEnum
from typing import Final

from ocm.connectors.interface import Capability, CapabilityNotSupportedError, ProviderLimits

GIB: Final = 1024 * 1024 * 1024
RESUMABLE_THRESHOLD: Final = GIB
"""Files of this size or larger always use a resumable session (Req 2.10)."""


class UploadStrategy(StrEnum):
    SIMPLE = "simple"
    RESUMABLE = "resumable"


def requires_resumable(size: int, limits: ProviderLimits) -> bool:
    """True iff ``size >= 1 GiB`` or ``size`` is above the provider's simple-upload limit."""
    if size < 0:
        raise ValueError(f"file size must be non-negative: {size}")
    if size >= RESUMABLE_THRESHOLD:
        return True
    limit = limits.simple_upload_limit
    return limit is not None and size > limit


def select_upload_strategy(
    size: int,
    limits: ProviderLimits,
    capabilities: Collection[Capability] | None = None,
) -> UploadStrategy:
    """Pick the upload strategy for a file of ``size`` bytes on the destination.

    When ``capabilities`` is given and a resumable session is required but the destination
    lacks ``Capability.RESUMABLE_UPLOAD``, raise :class:`CapabilityNotSupportedError`
    instead of falling back to a simple upload the provider would reject.
    """
    if not requires_resumable(size, limits):
        return UploadStrategy.SIMPLE
    if capabilities is not None and Capability.RESUMABLE_UPLOAD not in capabilities:
        raise CapabilityNotSupportedError(Capability.RESUMABLE_UPLOAD)
    return UploadStrategy.RESUMABLE
