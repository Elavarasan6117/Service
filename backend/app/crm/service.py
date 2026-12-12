"""Customer Directory: column detection, row building, search and profiles.

Rules
  * The connected spreadsheet is the source of truth. Rows are copied in full
    (every column, in sheet order), so nothing is lost and new columns appear
    automatically at the next sync.
  * A row is rejected only when it has no customer name. Bad emails, phones or
    dates are kept exactly as typed, because a customer with a messy cell is still
    a customer someone may need to find.
  * Rows that are identical in every column are collapsed into one. Rows that only
    share a name are kept, so a search can offer all of them and the user picks.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.crm.models import CustomerRecord
from app.crm.parser import SheetData

CHUNK = 1000
PREVIEW_SAMPLE = 10
PREVIEW_REJECTS = 50
MAX_QUERY_CHARS = 100
MIN_QUERY_CHARS = 2

FIELDS = ("name", "company", "customer_ref")

# Normalised header text -> field. Matched exactly, so "Company Name" can never be
# mistaken for the customer name.
SYNONYMS: dict[str, set[str]] = {
    "name": {"customer name", "client name", "name", "customer", "client", "full name", "party name"},
    "company": {"company", "company name", "firm", "firm name", "organisation", "organization", "business name"},
    "customer_ref": {"customer id", "customer code", "client id", "customer ref", "reference", "ref"},
}


def squash(text: str | None) -> str:
    """Collapse runs of whitespace and lower-case. Used for every search comparison."""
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
                f"Column '{header}' is not in the sheet any more. Update the connection in admin settings."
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


@dataclass
class Rejection:
    line: int
    reason: str


@dataclass
class BuiltRecord:
    source_line: int
    name: str
    company: str | None
    customer_ref: str | None
    fields: list[list[str]]


@dataclass
class BuildResult:
    total: int
    records: list[BuiltRecord] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    duplicates_collapsed: int = 0


def build_records(sheet: SheetData, mapping: dict[str, str]) -> BuildResult:
    result = BuildResult(total=len(sheet.rows))
    seen: set[tuple[str, ...]] = set()
    for index, row in enumerate(sheet.rows):
        line = index + 2  # row 1 is the header
        values = tuple(row.get(h, "").strip() for h in sheet.headers)

        name = row.get(mapping["name"], "").strip() if "name" in mapping else ""
        if not name:
            result.rejected.append(Rejection(line, "Missing customer name"))
            continue

        if values in seen:
            result.duplicates_collapsed += 1
            continue
        seen.add(values)

        company = row.get(mapping["company"], "").strip() if "company" in mapping else ""
        ref = row.get(mapping["customer_ref"], "").strip() if "customer_ref" in mapping else ""
        result.records.append(
            BuiltRecord(
                source_line=line,
                name=name[:255],
                company=company[:255] or None,
                customer_ref=ref[:64] or None,
                fields=[[header, value] for header, value in zip(sheet.headers, values)],
            )
        )
    return result


async def replace_records(session: AsyncSession, built: list[BuiltRecord], synced_at: datetime) -> None:
    """Swap the whole directory for the new snapshot. Does not commit.

    The caller commits, so readers see either the old set or the new set, never a
    mix, and a failure part-way leaves the old data in place after rollback.
    """
    await session.execute(delete(CustomerRecord))
    pending = 0
    for record in built:
        session.add(
            CustomerRecord(
                source_line=record.source_line,
                name=record.name,
                name_search=squash(record.name),
                company=record.company,
                company_search=squash(record.company) if record.company else None,
                customer_ref=record.customer_ref,
                fields=record.fields,
                synced_at=synced_at,
            )
        )
        pending += 1
        if pending >= CHUNK:
            await session.flush()
            pending = 0
    await session.flush()


def preview_payload(sheets: list[SheetData], sheet: SheetData, mapping: dict[str, str]) -> dict[str, Any]:
    built = build_records(sheet, mapping)
    return {
        "sheets": [{"name": s.name, "headers": s.headers, "rows": len(s.rows)} for s in sheets],
        "sheetName": sheet.name,
        "headers": sheet.headers,
        "mapping": mapping,
        "totals": {
            "records": built.total,
            "valid": len(built.records),
            "rejected": len(built.rejected),
            "duplicatesCollapsed": built.duplicates_collapsed,
        },
        "sampleValid": [
            {"line": r.source_line, "name": r.name, "company": r.company, "customerRef": r.customer_ref}
            for r in built.records[:PREVIEW_SAMPLE]
        ],
        "sampleRejected": [
            {"line": r.line, "reason": r.reason} for r in built.rejected[:PREVIEW_REJECTS]
        ],
    }


# --- Search --------------------------------------------------------------


def clean_query(q: str | None) -> str:
    text = squash(q)[:MAX_QUERY_CHARS]
    if len(text) < MIN_QUERY_CHARS:
        raise ValidationError(f"Type at least {MIN_QUERY_CHARS} characters to search.")
    return text


def _escape_like(text: str) -> str:
    # "!" is the LIKE escape character. A backslash would need doubling inside
    # MySQL string literals, which is easy to get wrong.
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


async def search_suggestions(session: AsyncSession, q: str, limit: int) -> list[dict[str, Any]]:
    """Match every word of the query against the name or company, in any order.

    Names that start with the whole query are listed first. Only name, company and
    customer ID leave the server here. Other columns are never sent by search.
    """
    tokens = q.split(" ")
    conditions = []
    for token in tokens:
        pattern = f"%{_escape_like(token)}%"
        conditions.append(
            (CustomerRecord.name_search.like(pattern, escape="!"))
            | (CustomerRecord.company_search.like(pattern, escape="!"))
        )
    prefix = f"{_escape_like(q)}%"
    stmt = (
        select(CustomerRecord)
        .where(*conditions)
        .order_by(
            case((CustomerRecord.name_search.like(prefix, escape="!"), 0), else_=1),
            CustomerRecord.name_search,
            CustomerRecord.id,
        )
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id),
            "name": r.name,
            "company": r.company,
            "customerRef": r.customer_ref,
        }
        for r in rows
    ]


async def get_profile(session: AsyncSession, record_id: str) -> dict[str, Any] | None:
    """The full record for one customer, and nothing else."""
    try:
        parsed = uuid.UUID(record_id)
    except ValueError:
        return None
    record = (
        await session.execute(select(CustomerRecord).where(CustomerRecord.id == parsed))
    ).scalar_one_or_none()
    if record is None:
        return None
    return {
        "id": str(record.id),
        "name": record.name,
        "company": record.company,
        "customerRef": record.customer_ref,
        "fields": [{"label": label, "value": value} for label, value in record.fields],
        "syncedAt": iso_utc(record.synced_at),
    }


async def record_count(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(CustomerRecord))).scalar_one()


def utc_now() -> datetime:
    """Naive UTC. Every timestamp in these tables uses this, so MySQL, PostgreSQL and SQLite agree."""
    return datetime.now(UTC).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    # Stored as naive UTC. The "Z" tells the browser to convert to local time.
    return f"{value.isoformat()}Z" if value else None
