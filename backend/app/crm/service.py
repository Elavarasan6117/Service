"""Customer lookup in the connected Excel sheet. Nothing here is stored.

Rules
  * The sheet is read for every search and kept only for that request.
  * Names are compared after trimming, collapsing spaces and ignoring case.
  * An exact name or company match is listed before partial matches.
  * Several rows with the same name are all listed, so the user picks the right one.
  * A profile is shown only for the row that was selected, and only after the row
    is confirmed to still hold the same customer.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.errors import ValidationError
from app.crm.parser import SheetData

MAX_QUERY_CHARS = 100
MIN_QUERY_CHARS = 2
MAX_RESULTS = 25

FIELDS = ("name", "company", "customer_ref")

# Normalised header text -> field. Matched exactly, so "Company Name" can never be
# mistaken for the customer name.
SYNONYMS: dict[str, set[str]] = {
    "name": {"customer name", "client name", "name", "customer", "client", "full name", "party name"},
    "company": {"company", "company name", "firm", "firm name", "organisation", "organization", "business name"},
    "customer_ref": {"customer id", "customer code", "client id", "customer ref", "reference", "ref"},
}


def squash(text: str | None) -> str:
    """Collapse runs of whitespace and lower-case. Used for every comparison."""
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _norm_header(text: str) -> str:
    return re.sub(r"[\s_\-.()/]+", " ", text.strip().lower()).strip()


def detect_mapping(headers: list[str]) -> dict[str, str]:
    """Map field -> spreadsheet header, using exact synonym matches only."""
    found: dict[str, str] = {}
    used: set[str] = set()
    for header in headers:
        key = _norm_header(header)
        if header in used:
            continue
        for field_name in FIELDS:
            if field_name not in found and key in SYNONYMS[field_name]:
                found[field_name] = header
                used.add(header)
                break
    return found


def choose_sheet(sheets: list[SheetData], sheet_name: str | None) -> SheetData:
    """The named sheet, or the first sheet that has a customer name column."""
    if sheet_name:
        chosen = next((s for s in sheets if s.name == sheet_name), None)
        if chosen is None:
            raise ValidationError(f"Sheet '{sheet_name}' was not found in this file.")
        return chosen
    return next((s for s in sheets if "name" in detect_mapping(s.headers)), sheets[0])


def validate_mapping(headers: list[str], mapping: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for field_name, header in mapping.items():
        if field_name not in FIELDS:
            raise ValidationError(f"Unknown field '{field_name}' in the column mapping.")
        if header and header not in headers:
            raise ValidationError(
                f"Column '{header}' is not in the sheet any more. Update the connection in Directory settings."
            )
        if header:
            clean[field_name] = header
    if "name" not in clean:
        raise ValidationError("Map a column to Customer name. It is required.")
    return clean


def resolve_mapping(sheet: SheetData, overrides: dict[str, str] | None) -> dict[str, str]:
    """Detect every field, then let the Admin's overrides win. Name is required."""
    merged = detect_mapping(sheet.headers)
    merged.update({k: v for k, v in (overrides or {}).items() if v})
    if "name" not in merged:
        raise ValidationError(
            "No customer name column was found. Choose the column that holds the customer name."
        )
    return validate_mapping(sheet.headers, merged)


@dataclass(frozen=True)
class Row:
    line: int
    name: str
    company: str | None
    customer_ref: str | None
    fields: tuple[tuple[str, str], ...]


def rows_from_sheet(sheet: SheetData, mapping: dict[str, str]) -> list[Row]:
    """Every row that has a customer name, with all of its columns in sheet order."""
    rows: list[Row] = []
    for index, raw in enumerate(sheet.rows):
        name = raw.get(mapping["name"], "").strip()
        if not name:
            continue
        company = raw.get(mapping["company"], "").strip() if "company" in mapping else ""
        ref = raw.get(mapping["customer_ref"], "").strip() if "customer_ref" in mapping else ""
        rows.append(
            Row(
                line=index + 2,  # row 1 is the header
                name=name[:255],
                company=company[:255] or None,
                customer_ref=ref[:64] or None,
                fields=tuple((header, raw.get(header, "").strip()) for header in sheet.headers),
            )
        )
    return rows


def clean_query(q: str | None) -> str:
    text = squash(q)[:MAX_QUERY_CHARS]
    if len(text) < MIN_QUERY_CHARS:
        raise ValidationError(f"Type at least {MIN_QUERY_CHARS} characters to search.")
    return text


def match_rows(rows: list[Row], query: str) -> tuple[list[Row], int]:
    """Exact name or company matches first, then partial matches.

    Partial: every word of the query appears in the name or the company, in any order.
    Returns at most MAX_RESULTS rows and the full number of matches.
    """
    tokens = query.split(" ")
    exact: list[Row] = []
    partial: list[Row] = []
    for row in rows:
        name_text = squash(row.name)
        company_text = squash(row.company)
        if name_text == query or company_text == query:
            exact.append(row)
        elif all(t in name_text or t in company_text for t in tokens):
            partial.append(row)
    key = lambda r: (squash(r.name), r.line)  # noqa: E731 - small sort key
    matches = sorted(exact, key=key) + sorted(partial, key=key)
    return matches[:MAX_RESULTS], len(matches)


def find_row(rows: list[Row], line: int) -> Row | None:
    return next((r for r in rows if r.line == line), None)


def same_customer(row: Row, name: str, company: str | None, customer_ref: str | None = None) -> bool:
    """True when the row still holds the selected customer: name, company and, when given, Customer ID."""
    if customer_ref is not None and squash(row.customer_ref) != squash(customer_ref):
        return False
    return squash(row.name) == squash(name) and squash(row.company) == squash(company)


def public_row(row: Row) -> dict[str, Any]:
    """What a search result shows: enough to tell customers apart, nothing more."""
    return {"line": row.line, "name": row.name, "company": row.company, "customerRef": row.customer_ref}


LATITUDE_HEADERS = {"latitude", "lat"}
LONGITUDE_HEADERS = {"longitude", "lng", "long", "lon"}


def coordinates(fields: tuple[tuple[str, str], ...]) -> dict[str, float] | None:
    """Latitude and longitude from the sheet row, or None when they are missing or invalid.

    Only the column headers are matched (Latitude / Longitude, Lat / Long, and so on).
    Values must be real numbers inside the WGS84 range. 0,0 is treated as a placeholder.
    """
    lat_text = lng_text = None
    for header, value in fields:
        key = _norm_header(header)
        if lat_text is None and key in LATITUDE_HEADERS:
            lat_text = value
        elif lng_text is None and key in LONGITUDE_HEADERS:
            lng_text = value
    try:
        latitude = float(str(lat_text).strip())
        longitude = float(str(lng_text).strip())
    except ValueError:
        return None
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180) or (latitude == 0 and longitude == 0):
        return None
    return {"latitude": latitude, "longitude": longitude}


def profile(row: Row) -> dict[str, Any]:
    return {
        "name": row.name,
        "company": row.company,
        "customerRef": row.customer_ref,
        "fields": [{"label": label, "value": value} for label, value in row.fields],
        "coordinates": coordinates(row.fields),
    }


def preview_payload(sheets: list[SheetData], sheet: SheetData, mapping: dict[str, str]) -> dict[str, Any]:
    customers = len(rows_from_sheet(sheet, mapping))
    return {
        "sheets": [{"name": s.name, "headers": s.headers, "rows": len(s.rows)} for s in sheets],
        "sheetName": sheet.name,
        "headers": sheet.headers,
        "mapping": mapping,
        "totals": {
            "rows": len(sheet.rows),
            "customers": customers,
            "skipped": len(sheet.rows) - customers,
        },
    }


def utc_now() -> datetime:
    """Naive UTC, so MySQL, PostgreSQL and SQLite agree."""
    return datetime.now(UTC).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    # Stored as naive UTC. The "Z" tells the browser to convert to local time.
    return f"{value.isoformat()}Z" if value else None
