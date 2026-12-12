"""HTTP routes for the Customer Directory.

Every route checks its permission on the server.
  * Search and profiles: any role with CONTACTS_SEARCH_BASIC. A profile is one
    customer's record. Search returns only name, company and customer ID.
  * Connect, check, sync and interval: CONTACTS_MANAGE (Admin) only.
The spreadsheet link is never returned to any role.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, rate_limit, require
from app.core.config import settings
from app.core.enums import Permission
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.crm import service, source
from app.crm.db import get_contacts_db
from app.crm.links import candidate_urls, fetch_bytes
from app.crm.models import CustomerSource
from app.crm.parser import read_spreadsheet

logger = get_logger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])

ContactsDb = Annotated[AsyncSession, Depends(get_contacts_db)]
ManageUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_MANAGE))]
BasicUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_SEARCH_BASIC))]


class IntervalUpdate(BaseModel):
    sync_interval_minutes: int = Field(alias="syncIntervalMinutes")

    model_config = {"populate_by_name": True}


def _parse_mapping(text: str | None) -> dict[str, str] | None:
    if not text:
        return None
    try:
        requested = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError("The column mapping is not valid JSON.") from exc
    if not isinstance(requested, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in requested.items()
    ):
        raise ValidationError("The column mapping must map field names to column headers.")
    return requested


async def _input(file: UploadFile | None, url: str | None) -> tuple[str, str, bytes | None, str | None]:
    """Returns (kind, file name, bytes for uploads, cleaned link for links).

    A link is checked here (host, scheme) before anything is downloaded or saved.
    """
    # Browsers send an empty file part when no file was chosen. That is not a file.
    if file is not None and not file.filename:
        file = None
    has_url = bool(url and url.strip())
    if file is not None and has_url:
        raise ValidationError("Send either a file or a spreadsheet link, not both.")
    if file is not None:
        # One byte past the limit, so an oversize file is detected without loading it all.
        data = await file.read(settings.CRM_IMPORT_MAX_BYTES + 1)
        return source.KIND_UPLOAD, file.filename or "upload", data, None
    if has_url:
        cleaned = url.strip()  # type: ignore[union-attr]
        candidate_urls(cleaned)  # raises ValidationError for unsupported links
        return source.KIND_LINK, "", None, cleaned
    raise ValidationError("Choose an Excel or CSV file, or paste a spreadsheet link.")


# --- Regular users: search and profiles ------------------------------------


@router.get("/status")
async def directory_status(user: BasicUser, session: ContactsDb) -> dict[str, Any]:
    return source.public_status(await source.get_source(session))


@router.get("/search")
async def search(
    user: BasicUser,
    session: ContactsDb,
    _: Annotated[None, Depends(rate_limit(settings.RATE_LIMIT_AUTOCOMPLETE_PER_MINUTE, "contacts-search"))],
    q: Annotated[str, Query(max_length=100)],
    limit: Annotated[int, Query(ge=1, le=20)] = 8,
) -> dict[str, Any]:
    """Suggestions while typing. Name, company and customer ID only."""
    query = service.clean_query(q)
    return {"items": await service.search_suggestions(session, query, limit)}


# --- Admin: connection and sync --------------------------------------------


@router.get("/source")
async def source_status(user: ManageUser, session: ContactsDb) -> dict[str, Any]:
    return source.status_payload(await source.get_source(session))


@router.post("/source/check")
async def check_source(
    user: ManageUser,
    session: ContactsDb,
    file: Annotated[UploadFile | None, File()] = None,
    url: Annotated[str | None, Form()] = None,
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Read a file or link and show what would be connected. Saves nothing."""
    kind, name, data, link = await _input(file, url)
    if kind == source.KIND_LINK:
        data = await fetch_bytes(link)  # type: ignore[arg-type]
        name = source.guess_name(data)
    sheets = read_spreadsheet(name, data)  # type: ignore[arg-type]
    chosen = service.choose_sheet(sheets, sheet)
    resolved = service.resolve_mapping(chosen, _parse_mapping(mapping))
    return service.preview_payload(sheets, chosen, resolved)


@router.post("/source", status_code=201)
async def connect_source(
    user: ManageUser,
    session: ContactsDb,
    file: Annotated[UploadFile | None, File()] = None,
    url: Annotated[str | None, Form()] = None,
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
    sync_interval_minutes: Annotated[int, Form(alias="syncIntervalMinutes")] = 0,
) -> dict[str, Any]:
    """Connect the spreadsheet (replacing any previous one) and sync it now."""
    kind, name, data, link = await _input(file, url)
    requested = _parse_mapping(mapping)

    if kind == source.KIND_UPLOAD:
        upload_name = name[:255]
        upload_bytes = data or b""

        async def loader() -> tuple[str, bytes]:
            return upload_name, upload_bytes

        config: dict[str, Any] = {
            "kind": source.KIND_UPLOAD,
            "file_name": upload_name,
            "source_url": None,
            "sync_interval_minutes": 0,
        }
    else:
        interval = source.validate_interval(sync_interval_minutes)
        link_url = link or ""

        async def loader() -> tuple[str, bytes]:
            body = await fetch_bytes(link_url)
            return source.guess_name(body), body

        config = {
            "kind": source.KIND_LINK,
            "file_name": None,
            "source_url": link_url,
            "sync_interval_minutes": interval,
        }

    result = await source.sync(
        session,
        loader,
        sheet_name=sheet,
        requested_mapping=requested,
        username=user.username,
        config=config,
    )
    logger.info("customer_directory_connected", username=user.username, kind=kind)
    return {"sync": result, "status": source.status_payload(await source.get_source(session))}


@router.post("/source/sync")
async def sync_now(user: ManageUser, session: ContactsDb) -> dict[str, Any]:
    """Refresh a connected link now, with the saved sheet and column mapping."""
    result = await source.refresh_link(session, username=user.username)
    logger.info("customer_directory_manual_sync", username=user.username)
    return {"sync": result, "status": source.status_payload(await source.get_source(session))}


@router.patch("/source")
async def update_interval(
    body: IntervalUpdate,
    user: ManageUser,
    session: ContactsDb,
) -> dict[str, Any]:
    minutes = source.validate_interval(body.sync_interval_minutes)
    row: CustomerSource = await source.get_source(session)
    if row.kind != source.KIND_LINK:
        raise ValidationError("Automatic sync only applies to a connected spreadsheet link.")
    row.sync_interval_minutes = minutes
    await session.commit()
    return source.status_payload(await source.get_source(session))


# --- Regular users: one customer's profile (keep last: matches any id) -------


@router.get("/{record_id}")
async def profile(record_id: str, user: BasicUser, session: ContactsDb) -> dict[str, Any]:
    found = await service.get_profile(session, record_id)
    if found is None:
        raise NotFoundError("This customer is no longer in the directory. Search again.")
    return found
