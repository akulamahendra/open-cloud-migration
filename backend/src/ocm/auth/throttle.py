"""Brute-force protection for password sign-in (Req 26).

:class:`LoginThrottle` counts failed attempts in a sliding window per account (email) and
per client address. Once either key reaches its limit, further attempts are refused with
``429 TOO_MANY_ATTEMPTS`` and a ``Retry-After`` header, before any password hash is
computed, so a flood cannot burn API CPU on Argon2. A successful sign-in clears the
account key. State is per API process; the bundled nginx adds a per-IP request rate limit
in front of every replica.
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from typing import Final

__all__ = ["LoginThrottle"]

WINDOW_SECONDS: Final = 15 * 60
MAX_ACCOUNT_FAILURES: Final = 10
MAX_CLIENT_FAILURES: Final = 50
MAX_KEYS: Final = 50_000


class LoginThrottle:
    def __init__(
        self,
        *,
        window: float = WINDOW_SECONDS,
        account_limit: int = MAX_ACCOUNT_FAILURES,
        client_limit: int = MAX_CLIENT_FAILURES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._limits = {"account": account_limit, "client": client_limit}
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()

    @staticmethod
    def keys(email: str, client: str | None) -> list[str]:
        keys = [f"account:{email.strip().lower()}"]
        if client:
            keys.append(f"client:{client}")
        return keys

    def _prune(self, key: str, now: float) -> deque[float]:
        entries = self._failures.get(key)
        if entries is None:
            return deque()
        while entries and entries[0] <= now - self._window:
            entries.popleft()
        if not entries:
            del self._failures[key]
        return entries

    def retry_after(self, keys: Iterable[str]) -> int | None:
        """Seconds until an attempt is allowed again, or ``None`` when it is allowed now."""
        now = self._clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                entries = self._prune(key, now)
                if len(entries) >= self._limits[key.split(":", 1)[0]]:
                    wait = max(wait, entries[0] + self._window - now)
        return math.ceil(wait) if wait > 0 else None

    def failure(self, keys: Iterable[str]) -> None:
        now = self._clock()
        with self._lock:
            for key in keys:
                entries = self._failures.setdefault(key, deque())
                entries.append(now)
                self._failures.move_to_end(key)
                limit = self._limits[key.split(":", 1)[0]]
                while len(entries) > limit:
                    entries.popleft()
            while len(self._failures) > MAX_KEYS:
                self._failures.popitem(last=False)

    def success(self, email: str) -> None:
        with self._lock:
            self._failures.pop(self.keys(email, None)[0], None)
