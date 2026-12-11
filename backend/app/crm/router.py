"""HTTP routes for the customer contacts feature.

Every route checks its permission on the server. The viewer search is the only
route a VIEW_ONLY user can reach, and it returns only the basic fields.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, rate_limit, require
from app.core.config import settings
from app.core.enums import Permission
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.crm import service
from app.crm.db import get_contacts_db
from app.crm.links import fetch_bytes
from app.crm.models import Contact, ContactImportBatch
from app.crm.parser import SheetData, read_spreadsheet

logger = get_logger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])

ContactsDb = Annotated[AsyncSession, Depends(get_contacts_db)]
ManageUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_MANAGE))]
BasicUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_SEARCH_BASIC))]


def _select_sheet(sheets: list[SheetData], sheet_name: str | None) -> tuple[SheetData, dict[str, str]]:
    """Pick the sheet and column mapping for an import."""
    if sheet_name:
        chosen = next((s for s in sheets if s.name == sheet_name), None)
        if chosen is None:
            raise ValidationError(f"Sheet '{sheet_name}' was not found in this file.")
    else:
        # Default: the first sheet whose headers include a customer name column.
        chosen = next(
            (s for s in sheets if "name" in service.detect_mapping(s.headers)),
            sheets[0],
        )
    return chosen, service.detect_mapping(chosen.headers)


def _resolve_mapping(
    sheet: SheetData, detected: dict[str, str], mapping_json: str | None
) -> dict[str, str]:
    if mapping_json:
        try:
            requested = json.loads(mapping_json)
        except json.JSONDecodeError as exc:
            raise ValidationError("The column mapping is not valid JSON.") from exc
        if not isinstance(requested, dict):
            raise ValidationError("The column mapping must be an object.")
        return service.validate_mapping(sheet.headers, requested)
    if "name" not in detected:
        raise ValidationError(
            "No customer name column was found. Send a 'mapping' that maps Customer name "
            "to one of the headers."
        )
    return service.validate_mapping(sheet.headers, detected)


async def _read_upload(file: UploadFile) -> bytes:
    # Read one byte past the limit so an oversize file is detected without
    # loading all of it into memory.
    data = await file.read(settings.CRM_IMPORT_MAX_BYTES + 1)
    return data


@router.post("/imports/preview")
async def preview_import(
    user: ManageUser,
    session: ContactsDb,
    file: Annotated[UploadFile, File()],
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Analyse a spreadsheet and show what an import would do. Writes nothing."""
    sheets = read_spreadsheet(file.filename or "", await _read_upload(file))
    chosen, detected = _select_sheet(sheets, sheet)
    resolved = _resolve_mapping(chosen, detected, mapping)
    analysis = await service.analyze(session, chosen, resolved)
    return service.preview_payload(sheets, analysis)


@router.post("/imports", status_code=201)
async def commit_import(
    user: ManageUser,
    session: ContactsDb,
    file: Annotated[UploadFile, File()],
    mode: Annotated[str, Form()],
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Import a spreadsheet using the chosen duplicate mode."""
    try:
        import_mode = service.ImportMode(mode)
    except ValueError as exc:
        allowed = ", ".join(m.value for m in service.ImportMode)
        raise ValidationError(f"Unknown import mode. Use one of: {allowed}.") from exc

    sheets = read_spreadsheet(file.filename or "", await _read_upload(file))
    chosen, detected = _select_sheet(sheets, sheet)
    resolved = _resolve_mapping(chosen, detected, mapping)
    result = await service.commit(
        session,
        chosen,
        resolved,
        import_mode,
        file_name=file.filename or "upload",
        username=user.username,
    )
    logger.info(
        "contacts_import_committed",
        username=user.username,
        mode=import_mode.value,
        inserted=result["inserted"],
        updated=result["updated"],
        rejected=result["rejected"],
    )
    return result


def _guess_name(data: bytes) -> str:
    # A link has no reliable file name. Choose by content: .xlsx files are zip archives.
    return "linked.xlsx" if data.startswith(b"PK\x03\x04") else "linked.csv"


@router.post("/imports/link/preview")
async def preview_link(
    user: ManageUser,
    session: ContactsDb,
    url: Annotated[str, Form()],
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Download a shared spreadsheet link and analyse it. Writes nothing."""
    data = await fetch_bytes(url)
    sheets = read_spreadsheet(_guess_name(data), data)
    chosen, detected = _select_sheet(sheets, sheet)
    resolved = _resolve_mapping(chosen, detected, mapping)
    analysis = await service.analyze(session, chosen, resolved)
    return service.preview_payload(sheets, analysis)


@router.post("/imports/link", status_code=201)
async def commit_link(
    user: ManageUser,
    session: ContactsDb,
    url: Annotated[str, Form()],
    mode: Annotated[str, Form()],
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Import from a shared spreadsheet link. The link is kept for re-sync."""
    import_mode = _parse_mode(mode)
    data = await fetch_bytes(url)
    sheets = read_spreadsheet(_guess_name(data), data)
    chosen, detected = _select_sheet(sheets, sheet)
    resolved = _resolve_mapping(chosen, detected, mapping)
    result = await service.commit(
        session,
        chosen,
        resolved,
        import_mode,
        file_name=_link_label(url),
        username=user.username,
        source_type="LINK",
        source_url=url.strip(),
    )
    logger.info("contacts_link_import_committed", username=user.username, mode=import_mode.value)
    return result


@router.post("/imports/{batch_id}/resync", status_code=201)
async def resync_link(
    batch_id: str,
    user: ManageUser,
    session: ContactsDb,
) -> dict[str, Any]:
    """Re-read a linked spreadsheet and apply it with the batch's original mode."""
    try:
        parsed = uuid.UUID(batch_id)
    except ValueError as exc:
        raise NotFoundError("Import not found.") from exc
    batch = (
        await session.execute(select(ContactImportBatch).where(ContactImportBatch.id == parsed))
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import not found.")
    if batch.source_type != "LINK" or not batch.source_url:
        raise ValidationError("Only imports made from a link can be re-synced.")

    data = await fetch_bytes(batch.source_url)
    sheets = read_spreadsheet(_guess_name(data), data)
    chosen, detected = _select_sheet(sheets, batch.sheet_name)
    resolved = _resolve_mapping(chosen, detected, None)
    result = await service.commit(
        session,
        chosen,
        resolved,
        service.ImportMode(batch.mode),
        file_name=batch.file_name,
        username=user.username,
        source_type="LINK",
        source_url=batch.source_url,
    )
    logger.info("contacts_link_resynced", username=user.username, batch=batch_id)
    return result


def _parse_mode(mode: str) -> service.ImportMode:
    try:
        return service.ImportMode(mode)
    except ValueError as exc:
        allowed = ", ".join(m.value for m in service.ImportMode)
        raise ValidationError(f"Unknown import mode. Use one of: {allowed}.") from exc


def _link_label(url: str) -> str:
    host = urlparse(url.strip()).hostname or "link"
    return f"Linked file ({host})"


@router.get("/imports")
async def import_history(
    user: ManageUser,
    session: ContactsDb,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[dict[str, Any]]:
    return await service.list_batches(session, limit)


@router.get("")
async def admin_search(
    user: ManageUser,
    session: ContactsDb,
    q: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict[str, Any]:
    """Full customer records for Admins. Viewers never reach this route."""
    return await service.admin_search(session, q, page, size)


@router.get("/search")
async def basic_search(
    user: BasicUser,
    session: ContactsDb,
    _: Annotated[None, Depends(rate_limit(settings.RATE_LIMIT_AUTOCOMPLETE_PER_MINUTE, "contacts-search"))],
    q: Annotated[str, Query(max_length=100)],
    limit: Annotated[int, Query(ge=1, le=25)] = 8,
) -> dict[str, Any]:
    """Basic search for every signed-in role with CONTACTS_SEARCH_BASIC.

    Returns names and found / not-found only. Company and reference appear only
    when the settings allow them for viewers.
    """
    return await service.basic_search(
        session,
        q,
        limit,
        show_company=settings.CRM_VIEWER_SHOW_COMPANY,
        show_reference=settings.CRM_VIEWER_SHOW_REFERENCE,
    )


@router.get("/{contact_id}")
async def get_contact(
    contact_id: str,
    user: ManageUser,
    session: ContactsDb,
) -> dict[str, Any]:
    try:
        parsed = uuid.UUID(contact_id)
    except ValueError as exc:
        raise NotFoundError("Contact not found.") from exc
    contact = (
        await session.execute(select(Contact).where(Contact.id == parsed))
    ).scalar_one_or_none()
    if contact is None:
        raise NotFoundError("Contact not found.")
    return service.contact_to_admin(contact)
