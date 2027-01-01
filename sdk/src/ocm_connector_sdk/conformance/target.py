"""What a connector under test hands the conformance suite (no pytest import here)."""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import cast

from ..interface import Connector, DestRef, Permission

__all__ = ["ConformanceTarget", "ConnectorFactory", "load_factory"]


@dataclass
class ConformanceTarget:
    """A ready-to-use connector plus what the suite needs to know about its account.

    ``connector`` must already be authorized. The suite writes only inside a fresh folder it
    creates under ``root`` and deletes that folder afterwards.
    """

    connector: Connector
    root: DestRef
    # Make the connector's next ``enumerate`` fail with the provider's throttling response
    # (may return an awaitable). Without it the rate-limit check is skipped.
    trigger_rate_limit: Callable[[], object] | None = None
    # Principals that exist on the account, for the permissions round trip.
    sample_permissions: Sequence[Permission] = (Permission("conformance@example.com", "reader"),)
    # Hash functions for algorithms hashlib does not know (for example quickXorHash).
    hashers: Mapping[str, Callable[[bytes], str]] = field(default_factory=dict)
    # How far a preserved modified time may drift (providers round to seconds or more).
    timestamp_tolerance: timedelta = timedelta(seconds=1)
    # Called after each test, inside the test's event loop (for example to close a client).
    aclose: Callable[[], Awaitable[None]] | None = None


ConnectorFactory = Callable[[Path], ConformanceTarget | Awaitable[ConformanceTarget]]
"""Builds a fresh target for one test; the argument is an empty scratch directory."""


def load_factory(spec: str) -> ConnectorFactory:
    """Import ``"package.module:callable"``."""
    module_name, sep, attr = spec.partition(":")
    if not sep or not module_name or not attr:
        raise ValueError(f"expected 'module:callable', got {spec!r}")
    obj: object = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    if not callable(obj):
        raise TypeError(f"{spec} is not callable")
    return cast(ConnectorFactory, obj)
