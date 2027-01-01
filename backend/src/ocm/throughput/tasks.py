"""Celery task of the Throughput_Controller (Req 10)."""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.db.session import get_engine
from ocm.engine.control_store import RedisControlStore
from ocm.throughput.loop import run_controller
from ocm.throughput.store import RedisThroughputStore

__all__ = ["step_throughput"]


@lru_cache
def _stores() -> tuple[RedisControlStore, RedisThroughputStore]:
    url = get_settings().redis_url
    return RedisControlStore.from_url(url), RedisThroughputStore.from_url(url)


@celery_app.task(name="ocm.throughput.step")
def step_throughput() -> int:
    """One controller pass over running adaptive jobs; returns the number of changes."""
    control, metrics = _stores()
    with Session(get_engine(), expire_on_commit=False) as session:
        return len(run_controller(session, control, metrics))
