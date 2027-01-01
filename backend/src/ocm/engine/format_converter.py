"""FormatConverter: Google Workspace native types to Office and back (Req 2.4, 2.5).

Google Docs, Sheets and Slides have no downloadable bytes of their own; the source exports
them (``Connector.export``) as DOCX, XLSX or PPTX (Req 2.4). With the job's
``convert_to_native`` option on and a destination that supports
``Capability.NATIVE_IMPORT``, Office files are uploaded with the Google native MIME type so
the destination converts them on import (Req 2.5).

Everything here is pure: :meth:`FormatConverter.plan` depends only on its arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

GOOGLE_APPS_PREFIX: Final = "application/vnd.google-apps."
GOOGLE_FOLDER: Final = "application/vnd.google-apps.folder"
GOOGLE_DOC: Final = "application/vnd.google-apps.document"
GOOGLE_SHEET: Final = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES: Final = "application/vnd.google-apps.presentation"

DOCX: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX: Final = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX: Final = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

UNSUPPORTED_FORMAT: Final = "UNSUPPORTED_FORMAT"


@dataclass(frozen=True, slots=True)
class OfficeFormat:
    mime_type: str
    extension: str  # with the leading dot


GOOGLE_TO_OFFICE: Final[dict[str, OfficeFormat]] = {
    GOOGLE_DOC: OfficeFormat(DOCX, ".docx"),
    GOOGLE_SHEET: OfficeFormat(XLSX, ".xlsx"),
    GOOGLE_SLIDES: OfficeFormat(PPTX, ".pptx"),
}
"""Export table for Req 2.4: Docs to DOCX, Sheets to XLSX, Slides to PPTX."""

OFFICE_TO_GOOGLE: Final[dict[str, str]] = {
    fmt.mime_type: google for google, fmt in GOOGLE_TO_OFFICE.items()
}
"""Import table for Req 2.5, the reverse of :data:`GOOGLE_TO_OFFICE`."""

_EXTENSION_TO_OFFICE: Final[dict[str, str]] = {
    fmt.extension: fmt.mime_type for fmt in GOOGLE_TO_OFFICE.values()
}


class ConversionKind(StrEnum):
    NONE = "none"  # copy the bytes unchanged
    EXPORT = "export"  # source exports a native document to an Office format
    IMPORT = "import"  # destination converts an Office upload to its native format
    UNSUPPORTED = "unsupported"  # a native type with no conversion; cannot be copied


@dataclass(frozen=True, slots=True)
class Conversion:
    kind: ConversionKind
    name: str  # destination name before sanitization
    mime_type: str | None  # MIME type to export as (EXPORT) or to write with

    @property
    def converted(self) -> bool:
        return self.kind in (ConversionKind.EXPORT, ConversionKind.IMPORT)


def is_google_native(mime_type: str | None) -> bool:
    return (
        mime_type is not None
        and mime_type.startswith(GOOGLE_APPS_PREFIX)
        and mime_type != GOOGLE_FOLDER
    )


def _split_extension(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return name, ""
    return stem, f".{ext}"


def _office_mime(name: str, mime_type: str | None) -> str | None:
    if mime_type in OFFICE_TO_GOOGLE:
        return mime_type
    if mime_type in (None, "", "application/octet-stream"):
        return _EXTENSION_TO_OFFICE.get(_split_extension(name)[1].lower())
    return None


class FormatConverter:
    """Chooses the conversion for one file from its name and MIME type."""

    def __init__(self, *, convert_to_native: bool = False) -> None:
        self.convert_to_native = convert_to_native

    def plan(self, name: str, mime_type: str | None, *, dest_native_import: bool) -> Conversion:
        """The conversion for a file called ``name`` with ``mime_type``.

        ``dest_native_import`` says whether the destination supports
        ``Capability.NATIVE_IMPORT``. Exported files get the Office extension appended
        unless the name already ends with it; imported files lose their Office extension.
        """
        if is_google_native(mime_type):
            office = GOOGLE_TO_OFFICE.get(mime_type or "")
            if office is None:
                return Conversion(ConversionKind.UNSUPPORTED, name, mime_type)
            dest_name = name if name.lower().endswith(office.extension) else name + office.extension
            return Conversion(ConversionKind.EXPORT, dest_name, office.mime_type)
        if self.convert_to_native and dest_native_import:
            office_mime = _office_mime(name, mime_type)
            if office_mime is not None:
                stem, ext = _split_extension(name)
                dest_name = stem if ext.lower() in _EXTENSION_TO_OFFICE else name
                return Conversion(ConversionKind.IMPORT, dest_name, OFFICE_TO_GOOGLE[office_mime])
        return Conversion(ConversionKind.NONE, name, mime_type)
