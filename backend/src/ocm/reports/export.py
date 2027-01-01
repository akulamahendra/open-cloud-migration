"""CSV and PDF rendering of reports (Req 11.7, 12.3).

CSV is the lossless format: :func:`to_csv` and :func:`parse_csv` round-trip any table of
strings. Cells that a spreadsheet would run as a formula (leading ``=``, ``+``, ``-``,
``@``, tab, or carriage return) get a leading apostrophe, and so does a cell that already
starts with one, so :func:`parse_csv` can strip exactly one apostrophe to recover the value.

PDF is for reading and archiving. It is rendered with fpdf2 (pure Python). Text uses the
TrueType font at ``OCM_PDF_FONT`` when set (any Unicode font such as DejaVu Sans or Noto
Sans); without one, the built-in Helvetica is used and characters outside Latin-1 print as
``?``. Arabic and other scripts that need shaping are not shaped.
"""

from __future__ import annotations

import csv
import io
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from fpdf import FPDF
from fpdf.enums import XPos, YPos

__all__ = [
    "CSV_MEDIA_TYPE",
    "PDF_MEDIA_TYPE",
    "PdfSection",
    "cell",
    "parse_csv",
    "render_pdf",
    "to_csv",
]

CSV_MEDIA_TYPE: Final = "text/csv; charset=utf-8"
PDF_MEDIA_TYPE: Final = "application/pdf"
PDF_FONT_ENV: Final = "OCM_PDF_FONT"
_FORMULA_START: Final = frozenset("=+-@\t\r'")
_MAX_PDF_ROWS: Final = 5000
_MAX_CELL_CHARS: Final = 120


def cell(value: object) -> str:
    """The CSV text of one value: ``None`` is empty, booleans are ``true``/``false``."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        return aware.astimezone(UTC).isoformat()
    return str(value)


def _escape(text: str) -> str:
    return "'" + text if text and text[0] in _FORMULA_START else text


def _unescape(text: str) -> str:
    return text[1:] if text.startswith("'") else text


def to_csv(columns: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    """RFC 4180 CSV with a header row and CRLF line ends."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([_escape(c) for c in columns])
    for row in rows:
        writer.writerow([_escape(cell(v)) for v in row])
    return buffer.getvalue()


def parse_csv(text: str) -> tuple[list[str], list[list[str]]]:
    """Inverse of :func:`to_csv`: the header and the rows as strings."""
    reader = csv.reader(io.StringIO(text, newline=""))
    parsed = [[_unescape(v) for v in row] for row in reader]
    if not parsed:
        return [], []
    return parsed[0], parsed[1:]


@dataclass(frozen=True, slots=True)
class PdfSection:
    """A titled block: key/value ``facts`` and an optional table."""

    title: str
    facts: Mapping[str, object] = field(default_factory=dict)
    columns: Sequence[str] = ()
    rows: Sequence[Sequence[object]] = ()


def _font_path() -> Path | None:
    configured = os.environ.get(PDF_FONT_ENV)
    if configured and Path(configured).is_file():
        return Path(configured)
    return None


class _Pdf(FPDF):
    def __init__(self, title: str) -> None:
        super().__init__(orientation="L", unit="mm", format="A4")
        self._title = title
        self.set_auto_page_break(auto=True, margin=12)
        self.set_title(title)
        self.set_creator("Open Cloud Migration")
        font = _font_path()
        self._unicode = font is not None
        if font is not None:
            self.add_font("body", "", str(font))
            self._family = "body"
        else:
            self._family = "helvetica"

    def text_of(self, value: object) -> str:
        text = cell(value)
        if len(text) > _MAX_CELL_CHARS:
            text = text[: _MAX_CELL_CHARS - 1] + "\u2026"
        if not self._unicode:
            text = text.encode("latin-1", "replace").decode("latin-1")
        return text

    def footer(self) -> None:
        self.set_y(-10)
        self.set_font(self._family, size=7)
        self.cell(0, 5, self.text_of(f"{self._title} - {self.page_no()}"), align="C")


def render_pdf(
    title: str, sections: Sequence[PdfSection], *, generated_at: datetime | None = None
) -> bytes:
    """A landscape A4 PDF with one block per section. Tables stop after 5000 rows."""
    pdf = _Pdf(title)
    pdf.add_page()
    pdf.set_font(pdf._family, size=14)
    pdf.cell(0, 8, pdf.text_of(title), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(pdf._family, size=8)
    stamp = (generated_at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    pdf.cell(0, 5, pdf.text_of(f"Generated {stamp}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    for section in sections:
        pdf.ln(3)
        pdf.set_font(pdf._family, size=11)
        pdf.cell(0, 6, pdf.text_of(section.title), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font(pdf._family, size=8)
        for key, value in section.facts.items():
            line = f"{key}: {pdf.text_of(value)}"
            pdf.cell(0, 4.5, pdf.text_of(line), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        if section.columns:
            rows = list(section.rows[:_MAX_PDF_ROWS])
            with pdf.table(text_align="LEFT", line_height=4, first_row_as_headings=True) as table:
                header = table.row()
                for column in section.columns:
                    header.cell(pdf.text_of(column))
                for values in rows:
                    row = table.row()
                    for value in values:
                        row.cell(pdf.text_of(value))
            if len(section.rows) > _MAX_PDF_ROWS:
                more = f"... {len(section.rows) - _MAX_PDF_ROWS} more rows in the CSV export"
                pdf.cell(0, 4.5, pdf.text_of(more), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    return bytes(pdf.output())
