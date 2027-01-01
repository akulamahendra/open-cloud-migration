"""Throughput_Controller step: AIMD concurrency per (job, provider account) (Req 10.1-10.3).

Every :data:`STEP_SECONDS` the controller looks at the provider's responses since its last
change, over at most ``window_seconds`` (default 60 s):

- when the share of rate-limited requests exceeds ``threshold`` (default 2 percent), the
  concurrency is halved (trigger ``rate_limit``);
- when no rate limit has been seen for ``quiet_interval`` (default 120 s) and the
  concurrency is below the maximum, it grows by ``step`` (default 1, trigger ``quiet``);

always within ``[min, max]``. Measuring only since the last change means one burst of rate
limits halves the concurrency once, not on every step while it stays in the window.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

__all__ = [
    "STEP_SECONDS",
    "ConcurrencyChange",
    "Metrics",
    "TCConfig",
    "TCState",
    "Trigger",
    "step",
]

STEP_SECONDS: Final = 10.0
Trigger = Literal["rate_limit", "quiet"]


@dataclass(frozen=True, slots=True)
class TCConfig:
    min: int = 1
    max: int = 8
    step: int = 1
    threshold: float = 0.02
    window_seconds: float = 60.0
    quiet_interval: float = 120.0

    def __post_init__(self) -> None:
        if not 1 <= self.min <= self.max:
            raise ValueError("concurrency bounds must satisfy 1 <= min <= max")
        if self.step < 1 or not 0 <= self.threshold < 1:
            raise ValueError("step must be >= 1 and threshold in [0, 1)")
        if self.window_seconds <= 0 or self.quiet_interval <= 0:
            raise ValueError("window_seconds and quiet_interval must be positive")

    @classmethod
    def for_job(cls, minimum: int, maximum: int, options: Mapping[str, Any] | None) -> TCConfig:
        """Bounds from the job, tuning from ``options_json.throughput`` (all optional)."""
        raw = (options or {}).get("throughput") or {}
        if not isinstance(raw, Mapping):
            raise ValueError("options_json.throughput must be an object")
        unknown = set(raw) - {"step", "threshold", "window_seconds", "quiet_interval"}
        if unknown:
            raise ValueError(f"unknown throughput keys: {sorted(unknown)}")
        return cls(min=minimum, max=maximum, **raw)


@dataclass(frozen=True, slots=True)
class Metrics:
    """Provider responses for one account since the last change (bounded by the window)."""

    requests: int = 0
    rate_limited: int = 0

    @property
    def ratio(self) -> float:
        return self.rate_limited / self.requests if self.requests else 0.0


@dataclass(frozen=True, slots=True)
class TCState:
    concurrency: int
    quiet_seconds: float = 0.0  # time without a rate-limit response

    def clamp(self, cfg: TCConfig) -> TCState:
        return replace(self, concurrency=min(max(self.concurrency, cfg.min), cfg.max))


@dataclass(frozen=True, slots=True)
class ConcurrencyChange:
    old: int
    new: int
    trigger: Trigger


def step(
    state: TCState, window: Metrics, cfg: TCConfig, elapsed: float = STEP_SECONDS
) -> tuple[TCState, ConcurrencyChange | None]:
    """One controller step; ``elapsed`` seconds passed since the previous one.

    Returns the next state and the change to record (Req 10.5), or None.
    """
    state = state.clamp(cfg)
    quiet = 0.0 if window.rate_limited else state.quiet_seconds + max(elapsed, 0.0)
    old = state.concurrency
    trigger: Trigger
    if window.requests and window.ratio > cfg.threshold:
        new, trigger = max(cfg.min, old // 2), "rate_limit"
        quiet = 0.0
    elif quiet >= cfg.quiet_interval and old < cfg.max:
        new, trigger = min(cfg.max, old + cfg.step), "quiet"
        quiet = 0.0
    else:
        return TCState(old, quiet), None
    if new == old:  # already at the minimum
        return TCState(old, quiet), None
    return TCState(new, quiet), ConcurrencyChange(old, new, trigger)
