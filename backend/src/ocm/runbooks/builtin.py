"""Built-in Runbooks shipped in ``runbooks/builtin/`` (Req 22.4).

The directory is ``OCM_RUNBOOKS_DIR`` when set (the container image sets it), else
``runbooks/builtin`` of the source checkout. Every ``*.yaml`` file there must parse.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final

from ocm.config import get_settings
from ocm.runbooks.format import RunbookDoc, RunbookProblem, parse

__all__ = ["BuiltinRunbook", "InvalidBuiltinRunbookError", "builtin_dir", "load_builtin"]

_CHECKOUT_DIR: Final = Path(__file__).resolve().parents[4] / "runbooks" / "builtin"


@dataclass(frozen=True, slots=True)
class BuiltinRunbook:
    name: str
    description: str | None
    yaml_text: str
    doc: RunbookDoc


class InvalidBuiltinRunbookError(ValueError):
    def __init__(self, path: Path, problems: list[RunbookProblem]) -> None:
        details = "; ".join(f"{p.path}: {p.message}" for p in problems)
        super().__init__(f"{path.name} is not a valid Runbook: {details}")
        self.problems = problems


def builtin_dir() -> Path:
    configured = get_settings().runbooks_dir
    return configured if configured is not None else _CHECKOUT_DIR


def _load(directory: Path) -> tuple[BuiltinRunbook, ...]:
    if not directory.is_dir():
        return ()
    found = []
    for path in sorted(directory.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        result = parse(text)
        if result.doc is None:
            raise InvalidBuiltinRunbookError(path, result.problems)
        meta = result.doc.metadata
        found.append(BuiltinRunbook(meta.name, meta.description, text, result.doc))
    return tuple(found)


@lru_cache(maxsize=4)
def _cached(directory: str) -> tuple[BuiltinRunbook, ...]:
    return _load(Path(directory))


def load_builtin(directory: Path | None = None) -> tuple[BuiltinRunbook, ...]:
    """The built-in Runbooks, sorted by file name."""
    return _cached(str(directory or builtin_dir()))
