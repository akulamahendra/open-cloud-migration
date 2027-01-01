"""Destination name sanitization and path length checks (Req 2.6, 2.7).

``transfer_item`` resolves every destination path through :class:`PathPolicy` before it
writes, and the AssessmentService uses the same rules to list projected path violations
(Req 11.4). Everything here is pure: no I/O and no database access.

Sanitization guarantees (design Property 6):

* the result contains no character from ``limits.invalid_chars``, no ``"/"`` (the path
  separator) and no NUL;
* the result is never empty and never a ``limits.reserved_names`` entry (compared
  case-insensitively, as connectors do);
* sanitizing a sanitized name returns it unchanged;
* ``original_name`` is set exactly when the name changed.

Path length is measured in Unicode code points (``len(str)``), the unit the
``ProviderLimits.max_path_length`` values are declared in.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from ocm.connectors.interface import ProviderLimits

PATH_TOO_LONG: Final = "PATH_TOO_LONG"
PathErrorCode = Literal["PATH_TOO_LONG"]

SEPARATOR: Final = "/"
ALWAYS_INVALID: Final = frozenset({SEPARATOR, "\x00"})
"""Characters no destination name may contain, whatever the provider declares."""

_FALLBACK_CANDIDATES: Final = "_-~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


@dataclass(frozen=True, slots=True)
class SubstitutionRule:
    """The configurable substitution rule (Req 2.6).

    ``overrides`` maps a single invalid character to its replacement; any other invalid
    character becomes ``replacement``. A reserved name gets ``reserved_suffix`` appended,
    and a name that sanitizes to nothing becomes ``empty_name``. Replacement text is itself
    stripped of characters invalid on the destination, so a rule can never reintroduce one.
    """

    replacement: str = "_"
    overrides: Mapping[str, str] = field(default_factory=dict, hash=False)
    reserved_suffix: str = "_"
    empty_name: str = "_"

    def __post_init__(self) -> None:
        for key in self.overrides:
            if len(key) != 1:
                raise ValueError(f"substitution override keys must be single characters: {key!r}")


DEFAULT_RULE: Final = SubstitutionRule()


@dataclass(frozen=True, slots=True)
class SanitizedName:
    name: str
    original_name: str | None = None  # the source name, set only when ``name`` differs

    @property
    def changed(self) -> bool:
        return self.original_name is not None


@dataclass(frozen=True, slots=True)
class ResolvedPath:
    """A destination path for one item, ready to record on its MigrationItem row."""

    dest_path: str
    name: str
    original_name: str | None = None
    error_code: PathErrorCode | None = None

    @property
    def ok(self) -> bool:
        return self.error_code is None


class PathPolicy:
    """Applies a :class:`SubstitutionRule` and the destination's :class:`ProviderLimits`."""

    def __init__(self, rule: SubstitutionRule = DEFAULT_RULE) -> None:
        self.rule = rule

    def sanitize(
        self, name: str, limits: ProviderLimits, rule: SubstitutionRule | None = None
    ) -> SanitizedName:
        """Replace characters invalid on the destination and record the original name."""
        rule = rule or self.rule
        invalid = limits.invalid_chars | ALWAYS_INVALID

        def clean(text: str) -> str:
            return "".join(ch for ch in text if ch not in invalid)

        replacement = clean(rule.replacement)
        overrides = {ch: clean(sub) for ch, sub in rule.overrides.items()}
        result = "".join(overrides.get(ch, replacement) if ch in invalid else ch for ch in name)

        if not result:
            result = clean(rule.empty_name) or _fallback_char(invalid)

        reserved = {r.upper() for r in limits.reserved_names}
        if result.upper() in reserved:
            suffix = clean(rule.reserved_suffix) or _fallback_char(invalid)
            # Terminates: the reserved set is finite and each pass makes the name longer.
            while result.upper() in reserved:
                result += suffix

        if result == name:
            return SanitizedName(name)
        return SanitizedName(result, original_name=name)

    def check_length(self, path: str, limits: ProviderLimits) -> PathErrorCode | None:
        """Return ``PATH_TOO_LONG`` iff the full destination path exceeds the limit (Req 2.7)."""
        if len(path) > limits.max_path_length:
            return PATH_TOO_LONG
        return None

    def resolve(
        self,
        parent_path: str,
        name: str,
        limits: ProviderLimits,
        rule: SubstitutionRule | None = None,
    ) -> ResolvedPath:
        """Sanitize ``name``, join it under ``parent_path`` and check the full length."""
        sanitized = self.sanitize(name, limits, rule)
        dest_path = join_path(parent_path, sanitized.name)
        return ResolvedPath(
            dest_path=dest_path,
            name=sanitized.name,
            original_name=sanitized.original_name,
            error_code=self.check_length(dest_path, limits),
        )


def join_path(parent_path: str, name: str) -> str:
    """Join a ``/``-separated parent path and a name; ``""`` and ``"/"`` mean the root."""
    return f"{parent_path.rstrip(SEPARATOR)}{SEPARATOR}{name}"


def _fallback_char(invalid: frozenset[str]) -> str:
    for ch in _FALLBACK_CANDIDATES:
        if ch not in invalid:
            return ch
    # Every candidate is invalid; pick the first code point above ASCII that is allowed.
    code = 0x80
    while chr(code) in invalid:
        code += 1
    return chr(code)
