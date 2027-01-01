"""Integration test: pause, resume and cancel apply within 30 seconds (task 17.7, Req 9.4).

A job runs through the real dispatcher and transfer tasks between two fake connectors. The
dispatcher checks the job status and flag before every claim, and is triggered at least
every ``DISPATCH_SWEEP_SECONDS`` by celery beat (and at once after resume and after every
finished transfer). So a command is applied at the latest one sweep after it was issued:
the test measures that bound and checks it is under 30 seconds, and checks that items in
flight finish while no new item starts.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

from sqlalchemy.orm import Session

from ocm.celery_app import BEAT_SCHEDULER, DISPATCH_SWEEP_SECONDS, celery_app
from ocm.connectors.fakes import FakeStorage
from ocm.db import ItemStatus, JobStatus
from ocm.engine import tasks
from ocm.engine.control import ControlCommand, apply_command
from ocm.engine.dispatch import dispatch_job
from ocm.scheduling.beat import EVALUATE_SECONDS
from tests.engine_harness import Pipeline, TickClock

REQUIREMENT_SECONDS = 30.0


def _dispatch(pipe: Pipeline) -> list[tuple[object, int]]:
    with pipe.session() as session:
        result = dispatch_job(
            session, pipe.job_id, pipe.store, pipe.runtime.enqueue_transfer, clock=pipe.clock
        )
    return list(result.claimed)


def _command(pipe: Pipeline, command: ControlCommand) -> JobStatus:
    with Session(pipe.engine) as session:
        return apply_command(session, pipe.store, pipe.job_id, command)


def _counts(pipe: Pipeline) -> dict[ItemStatus, int]:
    counts = dict.fromkeys(ItemStatus, 0)
    for item in pipe.items():
        counts[item.status] += 1
    return counts


def test_sweeps_are_frequent_enough() -> None:
    assert DISPATCH_SWEEP_SECONDS < REQUIREMENT_SECONDS
    assert EVALUATE_SECONDS < REQUIREMENT_SECONDS
    sweep = celery_app.conf.beat_schedule["dispatch-active-jobs"]
    assert sweep["task"] == "ocm.engine.dispatch_active_jobs"
    assert float(sweep["schedule"]) == DISPATCH_SWEEP_SECONDS
    assert celery_app.conf.beat_scheduler == BEAT_SCHEDULER
    assert "throughput-step" in celery_app.conf.beat_schedule


def test_pause_resume_cancel_apply_within_30_seconds() -> None:
    clock = TickClock()
    source = FakeStorage(clock=clock)
    for n in range(12):
        source.add_item(f"f{n}.txt", b"x" * n)
    pipe = Pipeline(source, FakeStorage(clock=clock), clock=clock, concurrency=2)
    asyncio.run(tasks.run_enumerate_job(pipe.job_id, pipe.session, pipe.resolve, clock))
    assert len(_dispatch(pipe)) == 2  # two items in flight

    for command, expected in (
        (ControlCommand.PAUSE, JobStatus.PAUSED),
        (ControlCommand.RESUME, JobStatus.RUNNING),
        (ControlCommand.CANCEL, JobStatus.CANCELLED),
    ):
        issued = clock.now
        started = time.monotonic()
        assert _command(pipe, command) is expected
        # The worst case: the next dispatch runs one full sweep after the command.
        clock.advance(DISPATCH_SWEEP_SECONDS)
        applied_after = clock.now - issued  # when that dispatch checks the job
        in_flight = len(pipe.queue)
        claimed = _dispatch(pipe)
        elapsed = time.monotonic() - started
        assert applied_after < timedelta(seconds=REQUIREMENT_SECONDS)
        assert elapsed < REQUIREMENT_SECONDS
        if command is ControlCommand.RESUME:
            assert len(claimed) == 2 - in_flight  # claiming resumed at once
        else:
            assert claimed == []  # no new item starts
            # Items already in flight finish.
            before = _counts(pipe)[ItemStatus.IN_PROGRESS]
            assert before == in_flight
            pipe.run_queue()
            after = _counts(pipe)
            assert after[ItemStatus.IN_PROGRESS] == 0
            assert after[ItemStatus.DONE] >= in_flight
            assert _dispatch(pipe) == []

    final = _counts(pipe)
    assert final[ItemStatus.PENDING] > 0  # cancelled before the job ran out of items
    assert pipe.job().status is JobStatus.CANCELLED
