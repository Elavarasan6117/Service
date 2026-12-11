"""Reads uploaded spreadsheets safely into plain rows.

Accepted: .xlsx and .csv. Refused: .xls (legacy), .xlsm (macros), anything else.
Every upload is checked for type, size, and archive shape before it is parsed,
and cell values are read as data only (no formulas are evaluated).
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook

from app.core.config import settings
from app.core.errors import ValidationError

XLSX_MAGIC = b"PK\x03\x04"
MAX_CELL_CHARS = 1000
MAX_SHEETS = 20
# Guards against a zip bomb disguised as .xlsx.
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100


@dataclass(frozen=True)
class SheetData:
    name: str
    headers: list[str]
    # Each row maps every original header to its text value ("" when blank).
    rows: list[dict[str, str]]


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer():
        # Excel stores phone numbers as floats; show them without ".0".
        return str(int(value))
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).strip()[:MAX_CELL_CHARS]


def _unique_headers(raw: list[Any]) -> list[str]:
    headers: list[str] = []
    seen: dict[str, int] = {}
    for index, cell in enumerate(raw):
        base = _cell_text(cell) or f"Column {index + 1}"
        count = seen.get(base, 0)
        seen[base] = count + 1
        headers.append(base if count == 0 else f"{base} ({count + 1})")
    return headers


def _build_sheet(name: str, raw_rows: list[tuple[Any, ...]]) -> SheetData | None:
    # The header is the first non-empty row; anything before it is ignored.
    header_index = next(
        (i for i, row in enumerate(raw_rows) if any(_cell_text(c) for c in row)),
        None,
    )
    if header_index is None:
        return None
    headers = _unique_headers(list(raw_rows[header_index]))
    rows: list[dict[str, str]] = []
    for raw in raw_rows[header_index + 1 :]:
        values = [_cell_text(c) for c in raw]
        if not any(values):
            continue  # blank line in the middle of the data
        values += [""] * (len(headers) - len(values))
        rows.append(dict(zip(headers, values[: len(headers)])))
        if len(rows) > settings.CRM_IMPORT_MAX_ROWS:
            raise ValidationError(
                f"The sheet '{name}' has more than {settings.CRM_IMPORT_MAX_ROWS} rows. "
                "Split the file and upload the parts separately."
            )
    return SheetData(name=name, headers=headers, rows=rows)


def _check_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = 0
            for info in archive.infolist():
                total += info.file_size
                if info.compress_size and (
                    info.file_size / info.compress_size > MAX_COMPRESSION_RATIO
                ):
                    raise ValidationError("This Excel file looks malformed and was refused.")
            if total > MAX_UNCOMPRESSED_BYTES:
                raise ValidationError("This Excel file expands to an unreasonable size.")
    except zipfile.BadZipFile as exc:
        raise ValidationError("This does not look like a valid .xlsx file.") from exc


def _read_xlsx(data: bytes) -> list[SheetData]:
    if not data.startswith(XLSX_MAGIC):
        raise ValidationError("This does not look like a valid .xlsx file.")
    _check_archive(data)
    try:
        workbook = load_workbook(
            io.BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
    except Exception as exc:  # noqa: BLE001 - any parse failure is a bad file
        raise ValidationError("The Excel file could not be read.") from exc

    sheets: list[SheetData] = []
    try:
        if len(workbook.sheetnames) > MAX_SHEETS:
            raise ValidationError(f"The workbook has more than {MAX_SHEETS} sheets.")
        for ws in workbook.worksheets:
            raw_rows = [tuple(row) for row in ws.iter_rows(values_only=True)]
            sheet = _build_sheet(ws.title, raw_rows)
            if sheet is not None:
                sheets.append(sheet)
    finally:
        workbook.close()
    return sheets


def _read_csv(data: bytes) -> list[SheetData]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    raw_rows = [tuple(row) for row in csv.reader(io.StringIO(text), dialect)]
    sheet = _build_sheet("CSV", raw_rows)
    return [sheet] if sheet else []


def read_spreadsheet(filename: str, data: bytes) -> list[SheetData]:
    """Return every non-empty sheet in the upload, or raise ValidationError."""
    if len(data) > settings.CRM_IMPORT_MAX_BYTES:
        raise ValidationError(
            f"The file is larger than {settings.CRM_IMPORT_MAX_BYTES // (1024 * 1024)} MB."
        )
    if not data:
        raise ValidationError("The uploaded file is empty.")

    name = (filename or "").lower()
    if name.endswith(".xls") and not name.endswith(".xlsx"):
        raise ValidationError(
            "Old .xls files are not supported. Save the file as .xlsx or .csv and upload again."
        )
    if name.endswith(".xlsx"):
        sheets = _read_xlsx(data)
    elif name.endswith(".csv"):
        sheets = _read_csv(data)
    else:
        raise ValidationError("Only .xlsx and .csv files can be imported.")

    if not sheets:
        raise ValidationError("No data rows were found in this file.")
    return sheets
