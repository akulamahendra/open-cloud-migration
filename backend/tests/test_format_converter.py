"""Unit tests for the FormatConverter conversion table (Req 2.4, 2.5)."""

from __future__ import annotations

import pytest

from ocm.engine.format_converter import (
    DOCX,
    GOOGLE_DOC,
    GOOGLE_FOLDER,
    GOOGLE_SHEET,
    GOOGLE_SLIDES,
    GOOGLE_TO_OFFICE,
    OFFICE_TO_GOOGLE,
    PPTX,
    XLSX,
    Conversion,
    ConversionKind,
    FormatConverter,
    is_google_native,
)

TABLE = [
    (GOOGLE_DOC, DOCX, ".docx"),
    (GOOGLE_SHEET, XLSX, ".xlsx"),
    (GOOGLE_SLIDES, PPTX, ".pptx"),
]


# --- Table contents ---------------------------------------------------------------------


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
def test_google_to_office_table_entry(google: str, office_mime: str, ext: str) -> None:
    fmt = GOOGLE_TO_OFFICE[google]
    assert fmt.mime_type == office_mime
    assert fmt.extension == ext


def test_table_has_exactly_three_entries() -> None:
    assert set(GOOGLE_TO_OFFICE) == {GOOGLE_DOC, GOOGLE_SHEET, GOOGLE_SLIDES}


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
def test_office_to_google_is_reverse(google: str, office_mime: str, ext: str) -> None:
    assert OFFICE_TO_GOOGLE[office_mime] == google


def test_office_mime_literals() -> None:
    assert DOCX == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert XLSX == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert PPTX == "application/vnd.openxmlformats-officedocument.presentationml.presentation"


# --- Export (Req 2.4) -------------------------------------------------------------------


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
@pytest.mark.parametrize("convert_to_native", [False, True])
@pytest.mark.parametrize("dest_native_import", [False, True])
def test_export_appends_extension(
    google: str, office_mime: str, ext: str, convert_to_native: bool, dest_native_import: bool
) -> None:
    conv = FormatConverter(convert_to_native=convert_to_native).plan(
        "Q3 plan", google, dest_native_import=dest_native_import
    )
    assert conv == Conversion(ConversionKind.EXPORT, f"Q3 plan{ext}", office_mime)
    assert conv.converted


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
def test_export_does_not_double_extension(google: str, office_mime: str, ext: str) -> None:
    conv = FormatConverter().plan(f"Report{ext.upper()}", google, dest_native_import=False)
    assert conv.name == f"Report{ext.upper()}"
    assert conv.mime_type == office_mime


def test_export_keeps_other_dots_in_name() -> None:
    conv = FormatConverter().plan("v1.2 notes", GOOGLE_DOC, dest_native_import=False)
    assert conv.name == "v1.2 notes.docx"


# --- Unsupported natives ----------------------------------------------------------------


@pytest.mark.parametrize(
    "mime",
    [
        "application/vnd.google-apps.drawing",
        "application/vnd.google-apps.form",
        "application/vnd.google-apps.site",
        "application/vnd.google-apps.jam",
    ],
)
def test_other_google_natives_are_unsupported(mime: str) -> None:
    conv = FormatConverter(convert_to_native=True).plan("thing", mime, dest_native_import=True)
    assert conv == Conversion(ConversionKind.UNSUPPORTED, "thing", mime)
    assert not conv.converted


def test_folder_is_not_native() -> None:
    assert not is_google_native(GOOGLE_FOLDER)
    assert not is_google_native(None)
    assert is_google_native(GOOGLE_DOC)
    conv = FormatConverter().plan("Projects", GOOGLE_FOLDER, dest_native_import=False)
    assert conv.kind is ConversionKind.NONE


# --- Import (Req 2.5) -------------------------------------------------------------------


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
def test_import_with_option_and_capability(google: str, office_mime: str, ext: str) -> None:
    conv = FormatConverter(convert_to_native=True).plan(
        f"Budget{ext}", office_mime, dest_native_import=True
    )
    assert conv == Conversion(ConversionKind.IMPORT, "Budget", google)
    assert conv.converted


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
@pytest.mark.parametrize(
    ("convert_to_native", "dest_native_import"), [(False, False), (False, True), (True, False)]
)
def test_import_gated_on_option_and_capability(
    google: str, office_mime: str, ext: str, convert_to_native: bool, dest_native_import: bool
) -> None:
    conv = FormatConverter(convert_to_native=convert_to_native).plan(
        f"Budget{ext}", office_mime, dest_native_import=dest_native_import
    )
    assert conv == Conversion(ConversionKind.NONE, f"Budget{ext}", office_mime)
    assert not conv.converted


def test_default_converter_does_not_import() -> None:
    assert FormatConverter().convert_to_native is False


@pytest.mark.parametrize(("google", "office_mime", "ext"), TABLE)
@pytest.mark.parametrize("mime", [None, "", "application/octet-stream"])
def test_import_infers_office_type_from_extension(
    google: str, office_mime: str, ext: str, mime: str | None
) -> None:
    conv = FormatConverter(convert_to_native=True).plan(
        f"Deck{ext.upper()}", mime, dest_native_import=True
    )
    assert conv == Conversion(ConversionKind.IMPORT, "Deck", google)


def test_import_keeps_name_without_office_extension() -> None:
    conv = FormatConverter(convert_to_native=True).plan("memo", DOCX, dest_native_import=True)
    assert conv == Conversion(ConversionKind.IMPORT, "memo", GOOGLE_DOC)


def test_import_ignores_extension_when_mime_is_specific() -> None:
    conv = FormatConverter(convert_to_native=True).plan(
        "fake.docx", "text/plain", dest_native_import=True
    )
    assert conv == Conversion(ConversionKind.NONE, "fake.docx", "text/plain")


# --- Pass-through -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("photo.jpg", "image/jpeg"),
        ("paper.pdf", "application/pdf"),
        ("old.doc", "application/msword"),
        ("archive.zip", None),
        (".bashrc", None),
        ("README", "application/octet-stream"),
    ],
)
@pytest.mark.parametrize("convert_to_native", [False, True])
def test_ordinary_files_pass_through(name: str, mime: str | None, convert_to_native: bool) -> None:
    conv = FormatConverter(convert_to_native=convert_to_native).plan(
        name, mime, dest_native_import=True
    )
    assert conv == Conversion(ConversionKind.NONE, name, mime)
    assert not conv.converted
