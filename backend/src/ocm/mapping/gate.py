"""Mapping gate: which of a job's items may run, given its user mappings (Req 5.4).

A job needs user mappings when its options ask for permissions (``options_json.permissions``)
or ownership (``options_json.ownership``) to be carried over. For such a job, an item owned
by a source user (``owner_source_user``) runs only when that user's mapping is ``confirmed``
and ``valid``; items of users with an unconfirmed, invalid, not yet validated, or missing
mapping are held (design: "the dispatcher joins items to their owner's mapping and skips
items whose mapping is not confirmed and valid"). Items without an owner are not held.
Jobs that need no mappings are never gated.

:func:`evaluate_gate` is the pure decision (Property 18). Two callers use it:

* ``POST /jobs/{id}/run`` refuses to start (``409 MAPPINGS_NOT_READY``) unless
  :attr:`GateDecision.ready`: every mapping of the job is confirmed and valid, and every
  owner of an already enumerated item has a mapping.
* :func:`ocm.engine.dispatch.dispatch_job` claims no item for which
  :meth:`GateDecision.allows` is False (defense in depth: mappings can change, or a
  re-imported destination directory can invalidate them, after the job started).

:func:`job_mapping_states` and :func:`referenced_owners` read the decision's inputs.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db.mapping import UserMapping
from ocm.db.models import ItemStatus, MigrationItem, MigrationJob
from ocm.mapping.formats import identity_key

__all__ = [
    "MAPPING_OPTIONS",
    "GateDecision",
    "MappingState",
    "evaluate_gate",
    "job_gate",
    "job_mapping_states",
    "mappings_required",
    "referenced_owners",
]

MAPPING_OPTIONS: Final = ("permissions", "ownership")
"""``options_json`` flags that make a job depend on its user mappings."""


def mappings_required(options: Mapping[str, Any] | None) -> bool:
    """Whether a job with these options needs confirmed, valid user mappings."""
    opts = options or {}
    return any(opts.get(name) is True for name in MAPPING_OPTIONS)


@dataclass(frozen=True, slots=True)
class MappingState:
    """The gate-relevant part of one ``UserMapping``."""

    source_identity: str
    confirmed: bool
    valid: bool | None  # None: not validated yet

    @property
    def ready(self) -> bool:
        return self.confirmed and self.valid is True


@dataclass(frozen=True, slots=True)
class GateDecision:
    required: bool
    ready_keys: frozenset[str] = field(default_factory=frozenset)
    """Identity keys of source users whose mapping is confirmed and valid."""
    blocked_owners: frozenset[str] = field(default_factory=frozenset)
    """Identity keys of the given owners whose items are held."""
    unconfirmed: int = 0  # mappings not confirmed
    invalid: int = 0  # mappings flagged invalid
    unvalidated: int = 0  # mappings not validated yet
    unmapped: int = 0  # distinct owners without a mapping

    @property
    def ready(self) -> bool:
        """True when nothing in the job is held: the job may start."""
        if not self.required:
            return True
        return not (self.unconfirmed or self.invalid or self.unvalidated or self.unmapped)

    def allows(self, owner: str | None) -> bool:
        """Whether an item owned by ``owner`` may be dispatched."""
        if not self.required or not owner:
            return True
        return identity_key(owner) in self.ready_keys

    def details(self) -> dict[str, int]:
        """Counts for the ``MAPPINGS_NOT_READY`` error envelope and logs."""
        return {
            "unconfirmed": self.unconfirmed,
            "invalid": self.invalid,
            "unvalidated": self.unvalidated,
            "unmapped": self.unmapped,
            "blocked_owners": len(self.blocked_owners),
        }


def evaluate_gate(
    options: Mapping[str, Any] | None,
    mappings: Iterable[MappingState],
    owners: Iterable[str | None],
) -> GateDecision:
    """Decide which owners' items may run (module docstring).

    ``mappings`` are the job's mappings; ``owners`` the source users owning its items
    (None or empty for items without an owner). A source user listed more than once in
    ``mappings`` is ready only when every one of its mappings is ready.
    """
    if not mappings_required(options):
        return GateDecision(required=False)
    ready: dict[str, bool] = {}
    unconfirmed = invalid = unvalidated = 0
    for mapping in mappings:
        unconfirmed += not mapping.confirmed
        invalid += mapping.valid is False
        unvalidated += mapping.valid is None
        key = identity_key(mapping.source_identity)
        ready[key] = ready.get(key, True) and mapping.ready
    owner_keys = {identity_key(o) for o in owners if o}
    return GateDecision(
        required=True,
        ready_keys=frozenset(k for k, ok in ready.items() if ok),
        blocked_owners=frozenset(k for k in owner_keys if not ready.get(k, False)),
        unconfirmed=unconfirmed,
        invalid=invalid,
        unvalidated=unvalidated,
        unmapped=sum(1 for k in owner_keys if k not in ready),
    )


# ----- inputs from the database ---------------------------------------------------------


def job_mapping_states(
    session: Session, tenant_id: uuid.UUID, job_id: uuid.UUID
) -> list[MappingState]:
    rows = session.execute(
        select(UserMapping.source_identity, UserMapping.confirmed, UserMapping.valid).where(
            UserMapping.tenant_id == tenant_id, UserMapping.job_id == job_id
        )
    )
    return [MappingState(r.source_identity, bool(r.confirmed), r.valid) for r in rows]


def referenced_owners(
    session: Session, job_id: uuid.UUID, statuses: Iterable[ItemStatus] | None = None
) -> list[str]:
    """Distinct ``owner_source_user`` values of the job's items, as stored."""
    stmt = (
        select(MigrationItem.owner_source_user)
        .where(MigrationItem.job_id == job_id, MigrationItem.owner_source_user.is_not(None))
        .distinct()
    )
    if statuses is not None:
        stmt = stmt.where(MigrationItem.status.in_(list(statuses)))
    return [o for o in session.scalars(stmt) if o]


def job_gate(session: Session, job: MigrationJob) -> GateDecision:
    """The gate for ``job`` over all its mappings and the owners of all its items."""
    if not mappings_required(job.options_json):
        return GateDecision(required=False)
    return evaluate_gate(
        job.options_json,
        job_mapping_states(session, job.tenant_id, job.id),
        referenced_owners(session, job.id),
    )
