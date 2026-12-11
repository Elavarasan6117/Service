"""Customer contacts: column detection, validation, duplicate planning, import, search.

Duplicate rules
  * Two rows are the same customer if they share an email OR a phone number
    (after normalisation).
  * Within one file, the first occurrence wins; later matches are skipped.
  * Against the database, a match updates or skips the existing record, per mode.
  * Existing information is never deleted. An update only fills or overwrites
    fields that the new row actually has a value for.

Import modes
  * ADD_NEW         insert new customers; leave existing matches untouched (skipped)
  * UPDATE_EXISTING update matched customers only; new rows are not imported
  * ADD_AND_UPDATE  insert new customers and update matched ones
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy import false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.crm.models import Contact, ContactImportBatch
from app.crm.parser import SheetData

CHUNK = 500
PREVIEW_SAMPLE = 20
PREVIEW_REJECTS = 50
MAX_QUERY_CHARS = 100

EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class ImportMode(StrEnum):
    ADD_NEW = "ADD_NEW"
    UPDATE_EXISTING = "UPDATE_EXISTING"
    ADD_AND_UPDATE = "ADD_AND_UPDATE"


FIELDS = ("name", "company", "contact_person", "phone", "email", "address", "gst", "customer_ref")

# Normalised header text -> field. Matched exactly, so "Company Name" can never be
# mistaken for the customer name.
SYNONYMS: dict[str, set[str]] = {
    "name": {"customer name", "client name", "name", "customer", "client", "full name", "party name"},
    "company": {"company", "company name", "firm", "firm name", "organisation", "organization", "business name"},
    "contact_person": {"contact person", "contact name", "contact", "representative", "poc", "point of contact"},
    "phone": {"phone", "phone number", "mobile", "mobile number", "mobile no", "contact no", "tel", "telephone", "cell"},
    "email": {"email", "email id", "email address", "e mail", "mail"},
    "address": {"address", "full address", "addr", "location"},
    "gst": {"gst", "gst no", "gstin", "gst number", "gst in"},
    "customer_ref": {"customer id", "customer code", "client id", "customer ref", "reference", "ref"},
}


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


def validate_mapping(headers: list[str], mapping: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for field_name, header in mapping.items():
        if field_name not in FIELDS:
            raise ValidationError(f"Unknown field '{field_name}' in the column mapping.")
        if header and header not in headers:
            raise ValidationError(f"Column '{header}' is not in the selected sheet.")
        if header:
            clean[field_name] = header
    if "name" not in clean:
        raise ValidationError("Map a column to Customer name. It is required.")
    return clean


def normalize_email(value: str) -> str | None:
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        return None
    return email


def normalize_phone(value: str) -> str | None:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]  # +91 country code
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]  # trunk prefix
    if not 8 <= len(digits) <= 10:
        return None
    return digits


@dataclass
class Candidate:
    line: int
    name: str
    company: str | None
    contact_person: str | None
    phone: str | None
    email: str | None
    address: str | None
    gst: str | None
    customer_ref: str | None
    extra: dict[str, str]
    warnings: list[str] = field(default_factory=list)

    @property
    def dedupe_key(self) -> str | None:
        if self.email:
            return f"e:{self.email}"
        if self.phone:
            return f"p:{self.phone}"
        return None

    def as_preview(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "name": self.name,
            "company": self.company,
            "contactPerson": self.contact_person,
            "phone": self.phone,
            "email": self.email,
            "address": self.address,
            "gst": self.gst,
            "customerRef": self.customer_ref,
            "warnings": self.warnings,
        }


@dataclass
class Rejection:
    line: int
    reason: str


@dataclass
class Analysis:
    sheet_name: str
    mapping: dict[str, str]
    total: int = 0
    new: list[Candidate] = field(default_factory=list)
    matched: list[tuple[Candidate, Any]] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    duplicates_in_file: list[Rejection] = field(default_factory=list)
    warnings_count: int = 0


def _value(row: dict[str, str], mapping: dict[str, str], field_name: str) -> str:
    header = mapping.get(field_name)
    return row.get(header, "").strip() if header else ""


async def analyze(
    session: AsyncSession, sheet: SheetData, mapping: dict[str, str]
) -> Analysis:
    result = Analysis(sheet_name=sheet.name, mapping=mapping, total=len(sheet.rows))
    seen: dict[str, int] = {}  # key -> first line number
    seen_refs: dict[str, int] = {}
    accepted: list[Candidate] = []

    for index, row in enumerate(sheet.rows):
        line = index + 2  # row 1 is the header
        name = _value(row, mapping, "name")
        if not name:
            result.rejected.append(Rejection(line, "Missing customer name"))
            continue

        raw_email = _value(row, mapping, "email")
        email = None
        if raw_email:
            email = normalize_email(raw_email)
            if email is None:
                result.rejected.append(Rejection(line, f"Invalid email address '{raw_email}'"))
                continue

        raw_phone = _value(row, mapping, "phone")
        phone = None
        if raw_phone:
            phone = normalize_phone(raw_phone)
            if phone is None:
                result.rejected.append(Rejection(line, f"Invalid phone number '{raw_phone}'"))
                continue

        keys = [k for k in (f"e:{email}" if email else None, f"p:{phone}" if phone else None) if k]
        duplicate_of = next((seen[k] for k in keys if k in seen), None)
        if duplicate_of is not None:
            result.duplicates_in_file.append(
                Rejection(line, f"Same email or phone as line {duplicate_of}")
            )
            continue

        ref = _value(row, mapping, "customer_ref") or None
        if ref and ref in seen_refs:
            result.rejected.append(Rejection(line, f"Customer ID '{ref}' appears twice in the file"))
            continue

        candidate = Candidate(
            line=line,
            name=name[:255],
            company=_value(row, mapping, "company")[:255] or None,
            contact_person=_value(row, mapping, "contact_person")[:255] or None,
            phone=phone,
            email=email,
            address=_value(row, mapping, "address") or None,
            gst=_value(row, mapping, "gst")[:32] or None,
            customer_ref=ref[:64] if ref else None,
            extra=dict(row),
        )
        if not email and not phone:
            candidate.warnings.append("No phone or email: cannot detect duplicates")
            result.warnings_count += 1

        for k in keys:
            seen[k] = line
        if ref:
            seen_refs[ref] = line
        accepted.append(candidate)

    await _match_existing(session, accepted, result)
    return result


async def _match_existing(
    session: AsyncSession, candidates: list[Candidate], result: Analysis
) -> None:
    """Classify accepted rows as new or matched to an existing contact."""
    for start in range(0, len(candidates), CHUNK):
        chunk = candidates[start : start + CHUNK]
        emails = {c.email for c in chunk if c.email}
        phones = {c.phone for c in chunk if c.phone}
        refs = {c.customer_ref for c in chunk if c.customer_ref}

        by_email: dict[str, Any] = {}
        by_phone: dict[str, Any] = {}
        if emails or phones:
            rows = await session.execute(
                select(Contact.id, Contact.email, Contact.phone).where(
                    or_(
                        Contact.email.in_(emails) if emails else false(),
                        Contact.phone.in_(phones) if phones else false(),
                    )
                )
            )
            for contact_id, email, phone in rows.all():
                if email:
                    by_email.setdefault(email, contact_id)
                if phone:
                    by_phone.setdefault(phone, contact_id)

        existing_refs: set[str] = set()
        if refs:
            ref_rows = await session.execute(
                select(Contact.customer_ref).where(Contact.customer_ref.in_(refs))
            )
            existing_refs = {r for (r,) in ref_rows.all()}

        for candidate in chunk:
            if candidate.customer_ref and candidate.customer_ref in existing_refs:
                # Only refuse when the ID belongs to a different person. A match by
                # email or phone is the same customer and is handled below.
                match = by_email.get(candidate.email) or by_phone.get(candidate.phone)
                if match is None:
                    result.rejected.append(
                        Rejection(
                            candidate.line,
                            f"Customer ID '{candidate.customer_ref}' already belongs to another contact",
                        )
                    )
                    continue
            contact_id = by_email.get(candidate.email) or by_phone.get(candidate.phone)
            if contact_id is not None:
                result.matched.append((candidate, contact_id))
            else:
                result.new.append(candidate)


def _changes(contact: Contact, c: Candidate) -> bool:
    """Apply the candidate to an existing contact. True when something changed."""
    changed = False
    simple = {
        "name": c.name,
        "company": c.company,
        "contact_person": c.contact_person,
        "email": c.email,
        "phone": c.phone,
        "address": c.address,
        "gst": c.gst,
    }
    for attr, value in simple.items():
        # Never blank out existing information with an empty cell.
        if value and getattr(contact, attr) != value:
            setattr(contact, attr, value)
            changed = True
    # Search copies follow their source fields.
    contact.name_search = contact.name.lower()
    contact.company_search = contact.company.lower() if contact.company else None
    merged = dict(contact.extra or {})
    for key, value in c.extra.items():
        if value and merged.get(key) != value:
            merged[key] = value
            changed = True
    if changed:
        contact.extra = merged
    return changed


def _new_contact(c: Candidate, batch_id: Any, ref: str) -> Contact:
    return Contact(
        customer_ref=ref,
        name=c.name,
        name_search=c.name.lower(),
        company=c.company,
        company_search=c.company.lower() if c.company else None,
        contact_person=c.contact_person,
        phone=c.phone,
        email=c.email,
        gst=c.gst,
        address=c.address,
        dedupe_key=c.dedupe_key,
        extra=dict(c.extra),
        source_batch_id=batch_id,
    )


async def commit(
    session: AsyncSession,
    sheet: SheetData,
    mapping: dict[str, str],
    mode: ImportMode,
    file_name: str,
    username: str,
    source_type: str = "UPLOAD",
    source_url: str | None = None,
) -> dict[str, Any]:
    analysis = await analyze(session, sheet, mapping)

    batch = ContactImportBatch(
        file_name=file_name[:255],
        sheet_name=sheet.name[:128],
        source_type=source_type,
        source_url=source_url[:1024] if source_url else None,
        mode=mode.value,
        total_records=analysis.total,
        created_by_username=username[:64],
    )
    session.add(batch)
    await session.flush()  # gives the batch an id for source_batch_id

    inserted = updated = skipped_duplicates = skipped_new = 0
    pending = 0
    if mode in (ImportMode.ADD_NEW, ImportMode.ADD_AND_UPDATE):
        for candidate in analysis.new:
            ref = candidate.customer_ref or f"CRM-{secrets.token_hex(5).upper()}"
            session.add(_new_contact(candidate, batch.id, ref))
            inserted += 1
            pending += 1
            if pending >= CHUNK:
                await session.flush()
                pending = 0
    else:
        skipped_new = len(analysis.new)

    if analysis.matched:
        ids = {contact_id for _, contact_id in analysis.matched}
        loaded: dict[Any, Contact] = {}
        ids_list = list(ids)
        for start in range(0, len(ids_list), CHUNK):
            res = await session.execute(
                select(Contact).where(Contact.id.in_(ids_list[start : start + CHUNK]))
            )
            for contact in res.scalars().all():
                loaded[contact.id] = contact
        for candidate, contact_id in analysis.matched:
            if mode == ImportMode.ADD_NEW:
                skipped_duplicates += 1
                continue
            contact = loaded.get(contact_id)
            if contact is None:
                skipped_duplicates += 1
                continue
            if _changes(contact, candidate):
                contact.source_batch_id = batch.id
                updated += 1
            else:
                skipped_duplicates += 1  # already up to date

    skipped_duplicates += len(analysis.duplicates_in_file)
    rejected = len(analysis.rejected)

    batch.inserted = inserted
    batch.updated = updated
    batch.skipped_duplicates = skipped_duplicates
    batch.skipped_new = skipped_new
    batch.rejected = rejected

    await session.commit()
    return {
        "batchId": str(batch.id),
        "fileName": batch.file_name,
        "sheetName": batch.sheet_name,
        "mode": mode.value,
        "totalRecords": analysis.total,
        "inserted": inserted,
        "updated": updated,
        "skippedDuplicates": skipped_duplicates,
        "skippedNew": skipped_new,
        "rejected": rejected,
    }


def preview_payload(sheets: list[SheetData], analysis: Analysis) -> dict[str, Any]:
    valid = analysis.new + [c for c, _ in analysis.matched]
    return {
        "sheets": [{"name": s.name, "headers": s.headers, "rows": len(s.rows)} for s in sheets],
        "sheetName": analysis.sheet_name,
        "headers": next(s.headers for s in sheets if s.name == analysis.sheet_name),
        "mapping": analysis.mapping,
        "totals": {
            "records": analysis.total,
            "valid": len(valid),
            "newRecords": len(analysis.new),
            "existingMatches": len(analysis.matched),
            "duplicatesInFile": len(analysis.duplicates_in_file),
            "rejected": len(analysis.rejected),
            "withWarnings": analysis.warnings_count,
        },
        "sampleValid": [c.as_preview() for c in valid[:PREVIEW_SAMPLE]],
        "sampleRejected": [
            {"line": r.line, "reason": r.reason} for r in analysis.rejected[:PREVIEW_REJECTS]
        ],
        "sampleDuplicates": [
            {"line": r.line, "reason": r.reason} for r in analysis.duplicates_in_file[:PREVIEW_REJECTS]
        ],
    }


# --- Search --------------------------------------------------------------


def clean_query(q: str | None, minimum: int) -> str:
    text = re.sub(r"\s+", " ", (q or "").strip())[:MAX_QUERY_CHARS]
    if len(text) < minimum:
        raise ValidationError(f"Type at least {minimum} characters to search.")
    return text


def _like(text: str) -> str:
    # "!" is the LIKE escape character. It is used instead of a backslash because
    # MySQL treats backslashes specially inside SQL string literals.
    escaped = text.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


async def basic_search(
    session: AsyncSession, q: str, limit: int, show_company: bool, show_reference: bool
) -> dict[str, Any]:
    """Viewer search. Returns only the fields the viewer is allowed to see."""
    pattern = _like(clean_query(q, minimum=2))
    stmt = (
        select(Contact)
        .where(
            or_(
                Contact.name_search.like(pattern, escape="!"),
                Contact.company_search.like(pattern, escape="!"),
            )
        )
        .order_by(Contact.name_search)
        .limit(limit)
    )
    contacts = (await session.execute(stmt)).scalars().all()
    matches = []
    for contact in contacts:
        item: dict[str, Any] = {"name": contact.name}
        if show_company:
            item["company"] = contact.company
        if show_reference:
            item["customerRef"] = contact.customer_ref
        matches.append(item)
    return {"found": bool(matches), "matches": matches}


async def admin_search(
    session: AsyncSession, q: str | None, page: int, size: int
) -> dict[str, Any]:
    """Admin search over all fields, with pagination."""
    text = re.sub(r"\s+", " ", (q or "").strip())[:MAX_QUERY_CHARS]
    stmt = select(Contact)
    if text:
        pattern = _like(text)
        digits = re.sub(r"\D", "", text)
        clauses = [
            Contact.name_search.like(pattern, escape="!"),
            Contact.company_search.like(pattern, escape="!"),
            Contact.email.like(pattern, escape="!"),
            func.lower(Contact.customer_ref).like(pattern, escape="!"),
        ]
        if len(digits) >= 3:
            clauses.append(Contact.phone.like(f"%{digits}%"))
        stmt = stmt.where(or_(*clauses))

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    page_stmt = (
        stmt.order_by(Contact.name_search, Contact.id)
        .offset((page - 1) * size)
        .limit(size)
    )
    contacts = (await session.execute(page_stmt)).scalars().all()
    return {
        "total": total,
        "page": page,
        "size": size,
        "items": [contact_to_admin(c) for c in contacts],
    }


def contact_to_admin(c: Contact) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "customerRef": c.customer_ref,
        "name": c.name,
        "company": c.company,
        "contactPerson": c.contact_person,
        "phone": c.phone,
        "email": c.email,
        "gst": c.gst,
        "address": c.address,
        "extra": c.extra or {},
        "updatedAt": c.updated_at.isoformat() if c.updated_at else None,
    }


async def list_batches(session: AsyncSession, limit: int = 50) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(ContactImportBatch)
            .order_by(ContactImportBatch.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        {
            "id": str(b.id),
            "fileName": b.file_name,
            "sheetName": b.sheet_name,
            "sourceType": b.source_type,
            # The link itself is not returned. Only whether a re-sync is possible.
            "canResync": b.source_type == "LINK" and bool(b.source_url),
            "mode": b.mode,
            "status": b.status,
            "createdAt": b.created_at.isoformat() if b.created_at else None,
            "createdBy": b.created_by_username,
            "totalRecords": b.total_records,
            "inserted": b.inserted,
            "updated": b.updated,
            "skippedDuplicates": b.skipped_duplicates,
            "skippedNew": b.skipped_new,
            "rejected": b.rejected,
        }
        for b in rows
    ]
