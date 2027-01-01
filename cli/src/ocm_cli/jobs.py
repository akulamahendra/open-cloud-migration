"""``ocm job run|pause|resume|cancel|delta``: Migration_Job control commands (Req 22.2).

``job run --wait`` follows ``GET /jobs/{id}/progress`` (Server-Sent Events) until the job
reaches a terminal status and exits 0 only when it completed. The server closes the stream
after a bounded number of events, so the CLI reconnects until the job ends.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Annotated, Any, Final, Literal

import typer

from ocm_cli.client import ApiClient, ApiError, TransportError, new_request_id
from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json, format_bytes

__all__ = ["TERMINAL_STATUSES", "app", "follow_progress"]

TERMINAL_STATUSES: Final = frozenset({"completed", "failed", "cancelled"})
MAX_STREAM_FAILURES: Final = 5
RECONNECT_DELAY: Final = 2.0

app = typer.Typer(
    name="job", help="Run, pause, resume and cancel migration jobs, and start delta passes."
)

JobId = Annotated[uuid.UUID, typer.Argument(help="Job id.", metavar="JOB_ID")]
Command = Literal["run", "pause", "resume", "cancel", "delta"]


def _control(ctx: typer.Context, job_id: uuid.UUID, command: Command, as_json: bool) -> None:
    with api_session(ctx, as_json=as_json) as client:
        result = client.post(f"jobs/{job_id}/{command}")
    if as_json:
        echo_json(result)
    else:
        typer.echo(f"Job {job_id}: {command} accepted, status {result.get('status')}")


def _progress_line(p: dict[str, Any]) -> str:
    counts: dict[str, int] = p.get("counts") or {}
    done, failed = counts.get("done", 0), counts.get("failed", 0)
    return (
        f"{p.get('status')}: {done}/{p.get('total_items', 0)} items done, {failed} failed, "
        f"{format_bytes(int(p.get('bytes_done', 0)))} of "
        f"{format_bytes(int(p.get('bytes_total', 0)))}"
    )


def follow_progress(
    client: ApiClient,
    job_id: uuid.UUID,
    *,
    echo: bool = True,
    reconnect_delay: float = RECONNECT_DELAY,
) -> dict[str, Any]:
    """Return the first progress event with a terminal status, printing changes on the way."""
    failures = 0  # consecutive connections that failed or delivered no progress event
    last_line = ""
    while True:
        request_id = new_request_id()
        received = False
        error: TransportError | None = None
        try:
            for event in client.stream_events(f"jobs/{job_id}/progress", request_id=request_id):
                if event.event == "gone":
                    raise ApiError(404, "JOB_NOT_FOUND", "the job was deleted", None, request_id)
                if event.event != "progress":
                    continue
                received = True
                try:
                    progress = json.loads(event.data)
                except ValueError:
                    progress = None
                if not isinstance(progress, dict):
                    raise ApiError(
                        200,
                        "INVALID_RESPONSE",
                        "progress event is not a JSON object",
                        None,
                        request_id,
                    )
                line = _progress_line(progress)
                if echo and line != last_line:
                    typer.echo(line)
                    last_line = line
                if progress.get("status") in TERMINAL_STATUSES:
                    return progress
        except TransportError as exc:
            error = exc
        failures = 0 if received else failures + 1
        if failures >= MAX_STREAM_FAILURES:
            raise error or TransportError(
                "progress stream ended repeatedly without events", request_id
            )
        time.sleep(reconnect_delay)


@app.command("run")
def run_command(
    ctx: typer.Context,
    job_id: JobId,
    wait: Annotated[
        bool, typer.Option("--wait", help="Follow progress until the job ends.")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Start a pending job.

    With --wait, exit 0 when the job completes and 1 when it fails or is cancelled.
    """
    if not wait:
        _control(ctx, job_id, "run", as_json)
        return
    with api_session(ctx, as_json=as_json) as client:
        result = client.post(f"jobs/{job_id}/run")
        if not as_json:
            typer.echo(f"Job {job_id}: run accepted, status {result.get('status')}")
        final = follow_progress(client, job_id, echo=not as_json)
    status = final.get("status")
    if as_json:
        echo_json(final)
    if status != "completed":
        if not as_json:
            typer.echo(f"Error: job {job_id} ended with status {status}", err=True)
        raise typer.Exit(code=int(ExitCode.API_ERROR))
    if not as_json:
        typer.echo(f"Job {job_id} completed")


@app.command("pause")
def pause_command(ctx: typer.Context, job_id: JobId, as_json: JsonOption = False) -> None:
    """Stop starting new items; items in progress finish."""
    _control(ctx, job_id, "pause", as_json)


@app.command("resume")
def resume_command(ctx: typer.Context, job_id: JobId, as_json: JsonOption = False) -> None:
    """Resume a paused job."""
    _control(ctx, job_id, "resume", as_json)


@app.command("cancel")
def cancel_command(ctx: typer.Context, job_id: JobId, as_json: JsonOption = False) -> None:
    """Cancel a job; items in progress finish and no new item starts."""
    _control(ctx, job_id, "cancel", as_json)


@app.command("delta")
def delta_command(ctx: typer.Context, job_id: JobId, as_json: JsonOption = False) -> None:
    """Start a delta pass of a completed job: copy what changed since the last pass."""
    _control(ctx, job_id, "delta", as_json)
