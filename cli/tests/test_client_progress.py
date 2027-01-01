"""`ApiClient`, `parse_sse` and `follow_progress` edge cases (task 7.3, Req 22.2).

Complements ``test_api_commands.py``: Server-Sent Events parsing, progress-stream reconnects
and their limits, and responses that do not carry the error envelope.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable

import httpx
import pytest

from ocm_cli.client import ApiClient, ApiError, ServerSentEvent, TransportError, parse_sse
from ocm_cli.config import Settings
from ocm_cli.jobs import MAX_STREAM_FAILURES, follow_progress

TOKEN = "ocm_pat_" + "t0k3n" * 8
JOB = uuid.UUID("11111111-2222-3333-4444-555555555555")
SETTINGS = Settings(api_url="https://ocm.example.com/api/v1", token=TOKEN)
Handler = Callable[[httpx.Request], httpx.Response]


def client_for(handler: Handler) -> tuple[ApiClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return ApiClient(SETTINGS, transport=httpx.MockTransport(record)), seen


def sse(*events: tuple[str, object]) -> httpx.Response:
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})


def progress(status: str, done: int = 0) -> tuple[str, object]:
    return (
        "progress",
        {
            "job_id": str(JOB),
            "status": status,
            "counts": {"done": done, "failed": 0},
            "total_items": 2,
            "bytes_total": 2000,
            "bytes_done": 1000 * done,
        },
    )


def responses(*items: httpx.Response | Exception) -> Handler:
    """Answer successive requests with ``items``; the last one repeats."""
    queue = list(items)

    def handler(request: httpx.Request) -> httpx.Response:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise httpx.ConnectError(str(item), request=request)
        return item

    return handler


# ----- parse_sse --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["event: progress", 'data: {"a":1}', ""], [ServerSentEvent("progress", '{"a":1}')]),
        (["data: x"], [ServerSentEvent("message", "x")]),  # no trailing blank line
        (["data: one", "data: two", ""], [ServerSentEvent("message", "one\ntwo")]),
        ([": keep-alive", "", "event: gone", "data: {}", ""], [ServerSentEvent("gone", "{}")]),
        (["data:no-space", ""], [ServerSentEvent("message", "no-space")]),
        (["data:  two spaces", ""], [ServerSentEvent("message", " two spaces")]),
        (["event: progress", "", "data: y", ""], [ServerSentEvent("message", "y")]),
        (["id: 7", "retry: 10", "data", ""], [ServerSentEvent("message", "")]),
        (["event: progress", ""], []),  # an event without data is not dispatched
        ([], []),
    ],
)
def test_parse_sse(lines: list[str], expected: list[ServerSentEvent]) -> None:
    assert list(parse_sse(lines)) == expected


# ----- follow_progress --------------------------------------------------------------------


def test_follow_reconnects_until_a_terminal_status(capsys: pytest.CaptureFixture[str]) -> None:
    client, seen = client_for(
        responses(
            sse(progress("running", 0), progress("running", 0)),
            sse(progress("running", 1)),
            sse(progress("completed", 2)),
        )
    )
    with client:
        final = follow_progress(client, JOB, reconnect_delay=0)
    assert final["status"] == "completed"
    assert len(seen) == 3
    assert {r.headers["Accept"] for r in seen} == {"text/event-stream"}
    assert len({r.headers["X-Request-ID"] for r in seen}) == 3  # a fresh id per connection
    lines = capsys.readouterr().out.splitlines()
    assert lines == [  # repeated snapshots are printed once
        "running: 0/2 items done, 0 failed, 0 B of 2.0 KB",
        "running: 1/2 items done, 0 failed, 1.0 KB of 2.0 KB",
        "completed: 2/2 items done, 0 failed, 2.0 KB of 2.0 KB",
    ]


def test_follow_gives_up_after_repeated_empty_streams() -> None:
    client, seen = client_for(responses(sse(("ping", {}))))
    with client, pytest.raises(TransportError, match="without events"):
        follow_progress(client, JOB, echo=False, reconnect_delay=0)
    assert len(seen) == MAX_STREAM_FAILURES


def test_follow_survives_transient_drops_but_not_persistent_ones() -> None:
    client, seen = client_for(
        responses(OSError("reset"), OSError("reset"), sse(progress("failed", 1)))
    )
    with client:
        assert follow_progress(client, JOB, echo=False, reconnect_delay=0)["status"] == "failed"
    assert len(seen) == 3

    down, attempts = client_for(responses(OSError("refused")))
    with down, pytest.raises(TransportError, match="cannot connect"):
        follow_progress(down, JOB, echo=False, reconnect_delay=0)
    assert len(attempts) == MAX_STREAM_FAILURES


def test_follow_reports_a_deleted_job() -> None:
    client, seen = client_for(responses(sse(progress("running"), ("gone", {"job_id": str(JOB)}))))
    with client, pytest.raises(ApiError) as info:
        follow_progress(client, JOB, echo=False, reconnect_delay=0)
    assert (info.value.status, info.value.code) == (404, "JOB_NOT_FOUND")
    assert len(seen) == 1


@pytest.mark.parametrize("data", ["[1, 2]", "not json", '"text"'])
def test_follow_rejects_a_progress_event_that_is_not_an_object(data: str) -> None:
    body = f"event: progress\ndata: {data}\n\n"
    client, _ = client_for(responses(httpx.Response(200, text=body)))
    with client, pytest.raises(ApiError) as info:
        follow_progress(client, JOB, echo=False, reconnect_delay=0)
    assert info.value.code == "INVALID_RESPONSE"


def test_stream_error_status_raises_the_envelope_without_retrying() -> None:
    envelope = {"code": "JOB_NOT_FOUND", "message": "m", "details": None, "request_id": "r-1"}
    client, seen = client_for(responses(httpx.Response(404, json=envelope)))
    with client, pytest.raises(ApiError) as info:
        follow_progress(client, JOB, echo=False, reconnect_delay=0)
    assert info.value.envelope() == {"status": 404, **envelope}
    assert len(seen) == 1


# ----- responses without the envelope -----------------------------------------------------


def test_error_without_envelope_keeps_status_and_request_id() -> None:
    client, seen = client_for(
        responses(httpx.Response(502, text="<html>bad gateway</html>", headers={}))
    )
    with client, pytest.raises(ApiError) as info:
        client.get(f"jobs/{JOB}/report")
    assert (info.value.status, info.value.code) == (502, "HTTP_502")
    assert info.value.request_id == seen[0].headers["X-Request-ID"]

    proxied, _ = client_for(
        responses(httpx.Response(503, json={"detail": "x"}, headers={"X-Request-ID": "edge-9"}))
    )
    with proxied, pytest.raises(ApiError) as info:
        proxied.get("jobs")
    assert (info.value.code, info.value.request_id) == ("HTTP_503", "edge-9")


def test_success_that_is_not_json_is_an_invalid_response() -> None:
    client, _ = client_for(responses(httpx.Response(200, text="<html>login</html>")))
    with client, pytest.raises(ApiError) as info:
        client.post(f"jobs/{JOB}/pause")
    assert (info.value.status, info.value.code) == (200, "INVALID_RESPONSE")


def test_redirects_are_not_followed_so_the_token_stays_put() -> None:
    redirect = httpx.Response(307, headers={"Location": "https://evil.example.net/steal"})
    client, seen = client_for(responses(redirect))
    with client, pytest.raises(ApiError) as info:
        client.post(f"jobs/{JOB}/cancel")
    assert info.value.code == "HTTP_307"
    assert [r.url.host for r in seen] == ["ocm.example.com"]


def test_token_is_hidden_from_reprs() -> None:
    client, _ = client_for(responses(httpx.Response(200, json={})))
    with client:
        assert TOKEN not in repr(SETTINGS)
        assert TOKEN not in repr(client._http.auth)
