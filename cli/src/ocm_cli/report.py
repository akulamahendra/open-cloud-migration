"""``ocm report``: job summary, item report, assessment, validation, and cost estimate.

- ``report get JOB`` prints the summary (Req 12.1); with ``--format csv|pdf`` and
  ``--output`` it downloads the summary or the item report (``--kind items``, Req 12.3).
- ``report assessment JOB`` prints or downloads the latest Assessment_Report; ``--request``
  asks the Platform to build a new one first (Req 11).
- ``report validation JOB`` does the same for the post-migration validation report
  (Req 13.5).
- ``report estimate JOB`` runs the Cost_Estimator with optional unit prices (Req 25.2-25.4).
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer

from ocm_cli.client import ApiClient
from ocm_cli.common import ExitCode, JsonOption, api_session, echo_json, fail, format_bytes

__all__ = [
    "app",
    "format_assessment",
    "format_estimate",
    "format_report",
    "format_validation",
]

app = typer.Typer(name="report", help="Get migration reports.")

JobId = Annotated[uuid.UUID, typer.Argument(help="Job id.", metavar="JOB_ID")]
OutputOption = Annotated[
    Path | None,
    typer.Option("--output", "-o", help="File to write a CSV or PDF download to."),
]


class FileFormat(StrEnum):
    CSV = "csv"
    PDF = "pdf"


class ItemKind(StrEnum):
    SUMMARY = "summary"
    ITEMS = "items"


FormatOption = Annotated[
    FileFormat | None,
    typer.Option("--format", help="Download as csv or pdf instead of printing (needs --output)."),
]


@app.callback()
def report() -> None:
    """Get migration reports."""


def format_report(r: dict[str, Any]) -> str:
    counts: dict[str, int] = r.get("counts") or {}
    lines = [
        f"Job:       {r.get('job_id')}",
        f"Status:    {r.get('status')}",
        f"Generated: {r.get('generated_at')}",
        f"Items:     {r.get('total_items', 0)}",
    ]
    lines += [f"  {status:<12} {count}" for status, count in counts.items()]
    lines.append(
        f"Bytes:     {format_bytes(int(r.get('bytes_done', 0)))} of "
        f"{format_bytes(int(r.get('bytes_total', 0)))} done"
    )
    if r.get("duration_s") is not None:
        lines.append(f"Duration:  {float(r['duration_s']):.0f} s")
    if r.get("throughput_bytes_per_s") is not None:
        lines.append(f"Speed:     {format_bytes(int(r['throughput_bytes_per_s']))}/s")
    errors: dict[str, int] = r.get("errors_by_code") or {}
    if errors:
        lines.append("Errors by code:")
        lines += [
            f"  {code:<24} {count}"
            for code, count in sorted(errors.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
    else:
        lines.append("Errors:    none")
    return "\n".join(lines)


def format_assessment(r: dict[str, Any]) -> str:
    lines = [f"Assessment: {r.get('id')}  status {r.get('status')}"]
    data: dict[str, Any] = r.get("data") or {}
    if not data:
        return "\n".join(lines)
    lines += [
        f"Items:      {data.get('total_items', 0)}",
        f"Size:       {format_bytes(int(data.get('total_bytes', 0)))}",
        f"Versions:   {data.get('total_versions', 0)}",
        f"Unsupported items:  {len(data.get('unsupported') or [])}",
        f"Path violations:    {len(data.get('path_violations') or [])}",
        f"Shares:             {len(data.get('shares') or [])}",
        f"Risks:              {len(data.get('risks') or [])}",
    ]
    for risk in (data.get("risks") or [])[:20]:
        where = risk.get("path") or risk.get("principal") or ""
        lines.append(f"  {risk.get('kind'):<20} {where}")
    return "\n".join(lines)


def format_validation(r: dict[str, Any]) -> str:
    lines = [
        f"Validation: {r.get('id')}  status {r.get('status')}",
        f"Matched:    {r.get('matched', 0)}",
        f"Mismatched: {r.get('mismatched', 0)}",
        f"Missing:    {r.get('missing', 0)}",
        f"Re-queued:  {r.get('requeued', 0)}",
    ]
    for item in [i for i in r.get("items") or [] if i.get("outcome") != "matched"][:20]:
        lines.append(f"  {item.get('outcome'):<10} {item.get('source_path')}  {item.get('reason')}")
    return "\n".join(lines)


def _money(value: Any, currency: Any) -> str:
    return "-" if value is None else f"{float(value):.2f} {currency or ''}".rstrip()


def format_estimate(e: dict[str, Any]) -> str:
    lines = [
        f"Estimate:      {e.get('id')}",
        f"Duration:      {float(e.get('duration_s', 0)) / 3600:.2f} h",
        f"Compute hours: {float(e.get('compute_hours', 0)):.2f}",
        f"Egress:        {format_bytes(int(e.get('egress_bytes', 0)))}",
        f"Cost:          {_money(e.get('cost'), e.get('currency'))}",
    ]
    if e.get("actual_duration_s") is not None:
        lines += [
            f"Actual duration:      {float(e['actual_duration_s']) / 3600:.2f} h",
            f"Actual compute hours: {float(e.get('actual_compute_hours') or 0):.2f}",
            f"Actual egress:        {format_bytes(int(e.get('actual_egress_bytes') or 0))}",
            f"Actual cost:          {_money(e.get('actual_cost'), e.get('currency'))}",
        ]
    return "\n".join(lines)


def _download(
    client: ApiClient, path: str, params: dict[str, str], output: Path, *, as_json: bool
) -> None:
    content, _headers = client.download(path, params=params)
    output.write_bytes(content)
    if as_json:
        echo_json({"output": str(output), "bytes": len(content)})
    else:
        typer.echo(f"Wrote {len(content)} bytes to {output}")


def _need_output(fmt: FileFormat | None, output: Path | None, *, as_json: bool) -> None:
    if fmt is not None and output is None:
        fail("--format needs --output FILE", ExitCode.USAGE, as_json=as_json)


@app.command("get")
def get_command(
    ctx: typer.Context,
    job_id: JobId,
    fmt: FormatOption = None,
    kind: Annotated[
        ItemKind, typer.Option("--kind", help="With --format: the summary or the item report.")
    ] = ItemKind.SUMMARY,
    output: OutputOption = None,
    as_json: JsonOption = False,
) -> None:
    """Print the summary report of job JOB_ID: item counts, bytes and failures by code."""
    _need_output(fmt, output, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        if fmt is not None and output is not None:
            params = {"kind": kind.value, "format": fmt.value}
            _download(client, f"jobs/{job_id}/report/export", params, output, as_json=as_json)
            return
        result = client.get(f"jobs/{job_id}/report")
    if as_json:
        echo_json(result)
    else:
        typer.echo(format_report(result))


def _report_command(
    ctx: typer.Context,
    path: str,
    *,
    request: bool,
    body: dict[str, Any] | None,
    fmt: FileFormat | None,
    output: Path | None,
    as_json: bool,
    formatter: Any,
) -> None:
    _need_output(fmt, output, as_json=as_json)
    with api_session(ctx, as_json=as_json) as client:
        if request:
            result = client.post(path, json=body)
        if fmt is not None and output is not None:
            _download(client, path, {"format": fmt.value}, output, as_json=as_json)
            return
        if not request:
            result = client.get(path)
    if as_json:
        echo_json(result)
    else:
        typer.echo(formatter(result))


RequestOption = Annotated[
    bool, typer.Option("--request", help="Ask the Platform to build a new report first.")
]


@app.command("assessment")
def assessment_command(
    ctx: typer.Context,
    job_id: JobId,
    request: RequestOption = False,
    fmt: FormatOption = None,
    output: OutputOption = None,
    as_json: JsonOption = False,
) -> None:
    """Pre-migration Assessment_Report of job JOB_ID (counts, sizes, risks)."""
    _report_command(
        ctx,
        f"jobs/{job_id}/assessment",
        request=request,
        body=None,
        fmt=fmt,
        output=output,
        as_json=as_json,
        formatter=format_assessment,
    )


@app.command("validation")
def validation_command(
    ctx: typer.Context,
    job_id: JobId,
    request: RequestOption = False,
    fmt: FormatOption = None,
    output: OutputOption = None,
    as_json: JsonOption = False,
) -> None:
    """Post-migration validation report of job JOB_ID (matched, mismatched, missing)."""
    _report_command(
        ctx,
        f"jobs/{job_id}/validation",
        request=request,
        body={},
        fmt=fmt,
        output=output,
        as_json=as_json,
        formatter=format_validation,
    )


@app.command("estimate")
def estimate_command(
    ctx: typer.Context,
    job_id: JobId,
    compute_price: Annotated[
        float | None, typer.Option("--compute-price", min=0, help="Price per worker hour.")
    ] = None,
    egress_price: Annotated[
        float | None, typer.Option("--egress-price", min=0, help="Price per GB of egress.")
    ] = None,
    currency: Annotated[
        str | None, typer.Option("--currency", help="ISO 4217 code, e.g. USD.")
    ] = None,
    show: Annotated[
        bool, typer.Option("--show", help="Print the latest estimate instead of a new one.")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Estimate duration, worker hours, egress, and cost of job JOB_ID."""
    with api_session(ctx, as_json=as_json) as client:
        if show:
            result = client.get(f"jobs/{job_id}/estimate")
        else:
            body: dict[str, Any] = {}
            if compute_price is not None:
                body["compute_price"] = compute_price
            if egress_price is not None:
                body["egress_price"] = egress_price
            if currency is not None:
                body["currency"] = currency.upper()
            result = client.post(f"jobs/{job_id}/estimate", json=body)
    if as_json:
        echo_json(result)
    else:
        typer.echo(format_estimate(result))
